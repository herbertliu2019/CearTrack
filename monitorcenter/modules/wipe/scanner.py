import argparse
import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

from modules.wipe.parser import parse_log
from modules.wipe.parser_makor import parse_makor_xml
from modules.wipe.db import (
    init_db, get_conn, insert_record, upsert_record,
    upsert_scan_status, purge_missing_logs,
)

MONTH_DIRS = {
    1: "01 January",  2: "02 February", 3: "03 March",
    4: "04 April",    5: "05 May",      6: "06 June",
    7: "07 July",     8: "08 August",   9: "09 September",
    10: "10 October", 11: "11 November", 12: "12 December",
}

# Month names without numeric prefix (as found in actual log dirs).
# Includes both full names ("June") and 3-letter abbreviations ("Jun")
# because real CIFS dirs use either style.
_MONTH_NAMES = {
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun",
    "jul", "aug", "sep", "sept", "oct", "nov", "dec",
}

def _is_month_dir(name: str) -> bool:
    """Accept 'January', '01 January', '05 May', 'may', 'Jun', etc."""
    return name.lower().split()[-1] in _MONTH_NAMES


class WipeScanner:
    def __init__(self, log_roots: list[dict], db_path: str):
        """
        log_roots: list of {"path": str, "win_share_root": str}
        Backward compat: also accepts (log_root: str, db_path, win_share_root) positional args.
        """
        self.log_roots = [
            {"path": Path(r["path"]), "win_share_root": r["win_share_root"].rstrip("\\")}
            for r in log_roots
        ]
        self.db_path = db_path
        init_db(db_path)
        # set when any root/subtree can't be read; run_force must not purge then
        self._walk_failed = False

    def offline_roots(self) -> list[str]:
        """Roots that can't be listed or are empty (unmounted mount point)."""
        offline = []
        for r in self.log_roots:
            try:
                if not any(r["path"].iterdir()):
                    offline.append(str(r["path"]))
            except OSError:
                offline.append(str(r["path"]))
        return offline

    def make_win_path(self, log_path: Path) -> str:
        """Find which root this log belongs to and build the Windows UNC path."""
        for r in self.log_roots:
            try:
                rel = log_path.relative_to(r["path"])
                return r["win_share_root"] + "\\" + str(rel).replace("/", "\\")
            except ValueError:
                continue
        return str(log_path)  # fallback: return as-is

    def get_source(self, log_path: Path) -> str:
        """Classify record source from path components."""
        parts = log_path.parts
        has_eps   = any(p.lower() == "eps"   for p in parts)
        has_pxe   = any(p.lower() == "pxe"   for p in parts)
        has_makor = any(p.lower() == "makor"  for p in parts)
        if has_eps  and has_makor: return "makor_eps"
        if has_pxe  and has_makor: return "makor_pxe"
        if has_eps:                return "eps"
        if has_pxe:                return "pxe"
        return "unknown"

    def should_skip(self, f: Path) -> bool:
        """Return True for files that should not be parsed."""
        suffix = f.suffix.lower()
        if suffix == ".txt":
            return True
        if suffix == ".xml":
            return True   # All XML files are companion metadata; wipe data is in .log only
        parts_lower = [p.lower() for p in f.parts]
        if "verify" in parts_lower:
            return True
        return False

    def parse_file(self, f: Path) -> dict | None:
        """Dispatch to correct parser based on file extension."""
        suffix = f.suffix.lower()
        if suffix == ".log":
            return parse_log(f)
        if suffix == ".xml":
            return parse_makor_xml(f)
        return None

    def _find_year_dirs(self, root: Path) -> list[Path]:
        """Return all year directories under root, including inside sub-source dirs.

        Handles structures like:
          root/2026/May/          → direct year dir
          root/Makor/2026/May/    → one-level sub-source (Makor, Verify, logs_previous…)

        Returns [] for a root that is unreachable (e.g. stale CIFS mount), so a
        single dead share never aborts the whole scan.
        """
        year_dirs: list[Path] = []
        try:
            if not root.exists():
                logger.warning(f"[WipeScanner] root does not exist, skipping: {root}")
                self._walk_failed = True
                return year_dirs
            items = list(root.iterdir())
        except OSError as e:
            logger.error(f"[WipeScanner] cannot read root {root}: {e}")
            self._walk_failed = True
            return year_dirs
        for item in items:
            try:
                if not item.is_dir():
                    continue
                if item.name.isdigit() and len(item.name) == 4:
                    year_dirs.append(item)          # direct: root/YYYY/
                else:
                    # sub-source dir: root/Makor/, root/Verify/, root/logs_previous/ …
                    for sub in item.iterdir():
                        if sub.is_dir() and sub.name.isdigit() and len(sub.name) == 4:
                            year_dirs.append(sub)   # root/Makor/YYYY/
            except OSError as e:
                logger.warning(f"[WipeScanner] skip subtree {item}: {e}")
                self._walk_failed = True
                continue
        return year_dirs

    def _collect_from_root(self, root: Path) -> list[Path]:
        files = []
        for year_dir in sorted(self._find_year_dirs(root)):
            try:
                month_iter = sorted(year_dir.iterdir())
            except OSError as e:
                logger.warning(f"[WipeScanner] cannot list {year_dir}: {e}")
                self._walk_failed = True
                continue
            for month_dir in month_iter:
                if not month_dir.is_dir() or not _is_month_dir(month_dir.name):
                    continue
                try:
                    # rglob("*") catches .log and .xml; should_skip filters unwanted files
                    for f in sorted(month_dir.rglob("*")):
                        if f.is_file() and not self.should_skip(f):
                            files.append(f)
                except OSError as e:
                    logger.warning(f"[WipeScanner] cannot walk {month_dir}: {e}")
                    self._walk_failed = True
                    continue
        return files

    def collect_all(self) -> list[Path]:
        self._walk_failed = False
        files = []
        for r in self.log_roots:
            found = self._collect_from_root(r["path"])
            if not found:
                self._walk_failed = True
            files.extend(found)
        return files

    def collect_incremental(self) -> list[Path]:
        """Return only files not yet in the database (no mtime dependency)."""
        conn = get_conn(self.db_path)
        indexed = {row[0] for row in conn.execute("SELECT log_path FROM wipe_records").fetchall()}
        conn.close()
        return [f for f in self.collect_all() if str(f) not in indexed]

    def collect_current_month(self) -> list[Path]:
        now = datetime.now()
        cur_year = str(now.year)
        # Match both full ("June") and abbreviated ("Jun") dir names
        cur_full  = now.strftime("%B").lower()   # "june"
        cur_abbr  = now.strftime("%b").lower()   # "jun"
        files = []
        for r in self.log_roots:
            for year_dir in self._find_year_dirs(r["path"]):
                if year_dir.name != cur_year:
                    continue
                for month_dir in year_dir.iterdir():
                    if not (month_dir.is_dir() and _is_month_dir(month_dir.name)):
                        continue
                    last = month_dir.name.lower().split()[-1]
                    if last == cur_full or last == cur_abbr:
                        files.extend(sorted(month_dir.rglob("*.log")))
        return files

    def _process_files(self, files: list[Path], scan_type: str,
                       force: bool = False,
                       progress_every: int = 0) -> dict:
        conn = get_conn(self.db_path)
        total = len(files)
        inserted = skipped = errors = 0
        started_at = datetime.now().isoformat()

        upsert_scan_status(
            conn, running=1, total=total, done=0, errors=0,
            scan_type=scan_type, started_at=started_at,
        )

        # Commit in batches instead of once per file — with 30k+ files a
        # commit-per-record pattern means tens of thousands of fsyncs in a
        # tight loop, which was enough to surface as spurious "disk I/O
        # error" on unrelated read-only requests hitting the same db under load.
        COMMIT_BATCH = 200

        for i, f in enumerate(files, 1):
            now_str = datetime.now().isoformat()
            due_commit = (i % COMMIT_BATCH == 0) or (i == total)
            try:
                record = self.parse_file(f)
            except OSError as e:
                # Mid-scan mount drop (stale CIFS share, etc.) must not kill the
                # whole thread — that leaves scan_status.running=1 stuck forever
                # with no thread left alive to self-heal it.
                logger.error(f"[WipeScanner] read failed, skipping {f}: {e}")
                conn.execute(
                    "INSERT INTO scan_errors (log_path, error_msg, attempted_at) VALUES (?,?,?)",
                    (str(f), f"OSError: {e}", now_str),
                )
                if due_commit:
                    conn.commit()
                errors += 1
                continue

            try:
                if record is None:
                    conn.execute(
                        "INSERT INTO scan_errors (log_path, error_msg, attempted_at) VALUES (?,?,?)",
                        (str(f), "parse returned None", now_str),
                    )
                    errors += 1
                else:
                    record["log_path"]   = str(f)
                    record["win_path"]   = self.make_win_path(f)
                    record["source"]     = self.get_source(f)
                    record["indexed_at"] = now_str
                    if force:
                        upsert_record(conn, record, commit=False)
                        inserted += 1
                    else:
                        if insert_record(conn, record, commit=False):
                            inserted += 1
                        else:
                            skipped += 1
                if due_commit:
                    conn.commit()
            except sqlite3.OperationalError as e:
                # Transient disk-level failure (I/O error, busy timeout, ...):
                # drop this batch rather than crash the whole scan thread.
                logger.error(f"[WipeScanner] db write failed near {f}: {e}")
                conn.rollback()
                errors += 1

            if i % 500 == 0:
                # upsert_scan_status does INSERT OR REPLACE — any column not
                # passed here reverts to its default, so inserted/skipped must
                # be included on every checkpoint, not just the final call.
                upsert_scan_status(conn, running=1, total=total, done=i,
                                   errors=errors, scan_type=scan_type,
                                   inserted=inserted, skipped=skipped,
                                   started_at=started_at)
            if progress_every and i % progress_every == 0:
                print(f"  [{scan_type}] {i}/{total} files... "
                      f"inserted={inserted} skipped={skipped} errors={errors}")

        upsert_scan_status(conn, running=0, total=total, done=total,
                           errors=errors, scan_type=scan_type,
                           inserted=inserted, skipped=skipped,
                           started_at=started_at)
        conn.close()
        return {"total": total, "inserted": inserted, "skipped": skipped, "errors": errors}

    def run_full(self) -> dict:
        return self._process_files(self.collect_all(), "full")

    def run_poll(self) -> dict:
        return self._process_files(self.collect_incremental(), "poll")

    def run_force(self) -> dict:
        """Re-parse every log file and remove DB records for deleted files."""
        files = self.collect_all()
        existing_paths = {str(f) for f in files}
        # purge records whose source file is gone -- only if every root was fully
        # readable, otherwise an offline share would wipe all of its records
        purged = 0
        if self._walk_failed:
            logger.warning("[WipeScanner] a log root is unreadable or empty, purge skipped")
        else:
            conn = get_conn(self.db_path)
            purged = purge_missing_logs(conn, existing_paths)
            conn.close()
        result = self._process_files(files, "force", force=True)
        result["purged"] = purged
        return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="WipeScanner CLI")
    ap.add_argument("--config", default="/opt/monitorcenter/config/wipe_paths.json")
    ap.add_argument("--full", action="store_true")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as fh:
        cfg = json.load(fh)

    # Support both new list format and legacy single-root format
    if "log_roots" in cfg:
        log_roots = cfg["log_roots"]
    else:
        log_roots = [{"path": cfg["log_root"], "win_share_root": cfg.get("win_share_root", "")}]

    scanner = WipeScanner(log_roots=log_roots, db_path=cfg["db_path"])

    if args.full:
        files = scanner.collect_all()
        print(f"Full scan: {len(files)} files found")
        result = scanner._process_files(files, "full", progress_every=500)
    else:
        result = scanner.run_poll()

    print(f"Done: total={result['total']} inserted={result['inserted']} "
          f"skipped={result['skipped']} errors={result['errors']}")
