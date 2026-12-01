"""One-off: re-apply the rig-clock sanity rule (scanner.effective_test_start)
to reports already in the DB that came in via POST /mem/api/upload.

Reports dated within 7 days of their BIOS release date (CMOS reset) or
>14h after their upload time get test_start/test_date rewritten to upload time minus elapsed, the original
kept in test_start_raw, clock_suspect=1; mem_module_tests + mem_modules
are updated to match.

Usage (on server, from /opt/monitorcenter):
    sudo -u www-data venv/bin/python3 mem_fix_clock.py --dry-run
    sudo -u www-data venv/bin/python3 mem_fix_clock.py
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from modules.mem import db  # noqa: E402
from modules.mem.parser import parse_file  # noqa: E402
from modules.mem.scanner import effective_test_start  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))


def main(argv):
    dry = "--dry-run" in argv
    cfg = json.load(open(os.path.join(BASE, "config", "mem_paths.json")))
    db_path = cfg["mem_db_path"]
    upload_root = cfg.get("upload_root") or os.path.join(os.path.dirname(db_path), "uploads")

    db.init_db(db_path)  # adds test_start_raw / clock_suspect columns if missing
    conn = db.get_conn(db_path)
    try:
        rows = conn.execute(
            """SELECT r.report_uid, r.test_start, r.test_start_raw, r.elapsed_sec,
                      r.file_mtime, r.source_full_path, u.uploaded_at
                 FROM mem_reports r
                 LEFT JOIN mem_uploads u ON u.saved_as = r.source_full_path
                WHERE r.source_full_path LIKE ?""",
            (upload_root.rstrip("/") + "/%",),
        ).fetchall()

        fixed, affected = 0, set()
        for r in rows:
            raw = r["test_start_raw"] or r["test_start"]
            ref = r["uploaded_at"] or r["file_mtime"]
            if not ref:
                continue
            ref_dt = datetime.fromisoformat(ref)
            try:
                bios_date = parse_file(r["source_full_path"]).get("bios_date")
            except (OSError, UnicodeDecodeError):
                bios_date = None
            new_start, suspect = effective_test_start(raw, r["elapsed_sec"], ref_dt, bios_date)
            if not suspect:
                if not dry and r["test_start_raw"] is None:
                    conn.execute("UPDATE mem_reports SET test_start_raw = ? WHERE report_uid = ?",
                                 (raw, r["report_uid"]))
                continue
            fixed += 1
            print(f"  {raw} -> {new_start}  {os.path.basename(r['source_full_path'])}")
            if dry:
                continue
            new_date = new_start[:10]
            conn.execute(
                """UPDATE mem_reports SET test_start = ?, test_date = ?, test_start_raw = ?,
                          clock_suspect = 1 WHERE report_uid = ?""",
                (new_start, new_date, raw, r["report_uid"]))
            conn.execute(
                "UPDATE mem_module_tests SET test_start = ?, test_date = ? WHERE report_uid = ?",
                (new_start, new_date, r["report_uid"]))
            affected.update(x[0] for x in conn.execute(
                "SELECT module_sn FROM mem_module_tests WHERE report_uid = ?", (r["report_uid"],)))
        conn.commit()

        for sn in affected:
            db.recompute_module(conn, sn)
        print(f"{'[dry-run] ' if dry else ''}checked={len(rows)} clock_suspect={fixed} "
              f"modules_recomputed={len(affected)}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
