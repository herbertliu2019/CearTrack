"""One-off: import uploaded MemTest86 reports that were stored but never
imported (e.g. parser missed "DIMMA1"-style slot labels on X12SPA boards).

Usage (on server, as www-data, from /opt/monitorcenter):
    sudo -u www-data venv/bin/python3 mem_backfill.py 2026-11-18 [more dates...]
    sudo -u www-data venv/bin/python3 mem_backfill.py --dry-run 2026-11-18
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from modules.mem import db  # noqa: E402
from modules.mem.parser import parse_file  # noqa: E402
from modules.mem.scanner import MemScanner  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))


def main(argv):
    dry = "--dry-run" in argv
    dates = [a for a in argv if not a.startswith("--")]
    if not dates:
        print(__doc__)
        return 1

    cfg = json.load(open(os.path.join(BASE, "config", "mem_paths.json")))
    db_path = cfg["mem_db_path"]
    upload_root = cfg.get("upload_root") or os.path.join(os.path.dirname(db_path), "uploads")
    scanner = MemScanner({**cfg, "scan_root": upload_root}, db_path)

    conn = db.get_conn(db_path)
    known = {r[0] for r in conn.execute("SELECT source_full_path FROM mem_reports")}
    conn.close()

    for d in dates:
        files = sorted(glob.glob(os.path.join(upload_root, d, "*.htm*")))
        print(f"== {d}: {len(files)} html files")
        for path in files:
            if path in known:
                continue
            rec = parse_file(path)
            if not rec["modules"]:
                print(f"  SKIP (0 DIMMs, {rec['parse_note']}): {os.path.basename(path)}")
                continue
            if dry:
                print(f"  WOULD IMPORT {[m['module_sn'] for m in rec['modules']]}: {os.path.basename(path)}")
                continue
            outcome, affected = scanner.process_file(path)
            print(f"  {outcome} {affected}: {os.path.basename(path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
