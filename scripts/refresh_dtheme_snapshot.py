#!/usr/bin/env python3
"""Refresh dtheme_metrics_daily, dtheme_dim, dsub_metrics_daily and dsub_dim inside the dashboard snapshot from the production-theme file (data/post_theme_prod_v1.parquet).

Uses build_dashboard.load_dtheme_tables (which now prefers the production file) and replaces only those two tables in UI/data/metrics.json and
.gz, atomically, with build_dashboard's own `frame_to_columnar`. Reads local files only; production is not touched.

    .venv/bin/python scripts/refresh_dtheme_snapshot.py --dry-run   # report only
    .venv/bin/python scripts/refresh_dtheme_snapshot.py
"""
from __future__ import annotations

import gzip
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "UI"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
from build_dashboard import frame_to_columnar, load_dtheme_tables  # noqa: E402


def refresh(json_path: Path, gz_path: Path, dry_run: bool = False) -> dict:
    frames = load_dtheme_tables(lambda *_: None)
    if not frames:
        raise SystemExit("no dtheme tables built; snapshot left untouched")
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    for gone in ("dtheme_burst_episodes", "dtheme_persistence"):      # tried and dropped (Trend Lifecycle is not an Explore tile)
        payload["tables"].pop(gone, None)
    report = {}
    for name, df in frames.items():
        t = frame_to_columnar(df, name)
        old = payload["tables"].get(name)
        report[name] = {"old_rows": old["n"] if old else None, "new_rows": t["n"], "changed": old != t}
        payload["tables"][name] = t
    if dry_run:
        return report
    raw = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    for path, data in ((json_path, raw.encode("utf-8")), (gz_path, gzip.compress(raw.encode("utf-8"), compresslevel=6))):
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    return report


if __name__ == "__main__":
    for k, r in refresh(ROOT / "UI" / "data" / "metrics.json", ROOT / "UI" / "data" / "metrics.json.gz", "--dry-run" in sys.argv).items():
        print(f"  {k:22s} {r['old_rows']} -> {r['new_rows']} rows" + ("  (changed)" if r["changed"] else "  (identical)"))
