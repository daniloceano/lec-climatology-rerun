#!/usr/bin/env python3
"""Compare recomputed reuse-check pilots with the reused (copied) results.

Catalogue mode, criterion L2. For every row of ``<run root>/reuse_checks.csv``
the cyclone recomputed from scratch as ``reusecheck-<id>`` is compared with the
result copied from the validated corrected run for ``<id>``: every column of
the integrated results and every pressure-level CSV. Reports, per term, the
maximum absolute difference, the maximum element-wise relative difference
(where the reused value is non-zero) and the difference relative to the
term's largest magnitude. Writes ``reuse_check_comparison.csv`` and ``.json``
in the run root. The check passes when every scale-relative difference is
at most ``--tolerance`` (default 1e-9).

Run::

    python -m scripts.lec_climatology_rerun.compare_reuse_checks --run-root "$RUN"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.append(str(Path(__file__).resolve().parents[2]))

from scripts.lec_climatology_rerun.common import RunConfig  # noqa: E402


def compare_frames(reused: pd.DataFrame, recomputed: pd.DataFrame, label: str) -> list[dict]:
    if list(reused.columns) != list(recomputed.columns) or not reused.index.equals(recomputed.index):
        raise ValueError(f"{label}: columns or timestamps differ")
    rows = []
    for column in reused.columns:
        a = pd.to_numeric(reused[column], errors="coerce").to_numpy(dtype=float)
        b = pd.to_numeric(recomputed[column], errors="coerce").to_numpy(dtype=float)
        diff = np.abs(a - b)
        nonzero = np.abs(a) > 0
        scale = float(np.nanmax(np.abs(a))) if np.isfinite(a).any() else 0.0
        max_abs = float(np.nanmax(diff)) if diff.size else 0.0
        rows.append({
            "file": label, "term": str(column),
            "max_abs_diff": max_abs,
            "max_rel_diff": float(np.nanmax(diff[nonzero] / np.abs(a[nonzero]))) if nonzero.any() else 0.0,
            "scale_rel_diff": max_abs / scale if scale > 0 else max_abs,
        })
    return rows


def compare_pair(results_dir: Path, track_id: str, check_id: str) -> list[dict]:
    reused_dir = results_dir / f"{track_id}_ERA5_track"
    check_dir = results_dir / f"{check_id}_ERA5_track"
    rows = []
    main_a = pd.read_csv(reused_dir / f"{track_id}_ERA5_track_results.csv", index_col=0)
    main_b = pd.read_csv(check_dir / f"{check_id}_ERA5_track_results.csv", index_col=0)
    rows += compare_frames(main_a, main_b, "integrated")
    vertical_a = reused_dir / "results_vertical_levels"
    vertical_b = check_dir / "results_vertical_levels"
    names_a = sorted(path.name for path in vertical_a.glob("*.csv"))
    names_b = sorted(path.name for path in vertical_b.glob("*.csv"))
    if names_a != names_b:
        raise ValueError(f"{track_id}: pressure-level file sets differ")
    for name in names_a:
        frame_a = pd.read_csv(vertical_a / name, index_col=0)
        frame_b = pd.read_csv(vertical_b / name, index_col=0)
        for item in compare_frames(frame_a, frame_b, name):
            rows.append(item)
    for item in rows:
        item.update({"track_id": track_id, "check_id": check_id})
    return rows


def summarise(rows: list[dict], tolerance: float) -> dict:
    frame = pd.DataFrame(rows)
    integrated = frame[frame["file"] == "integrated"]
    vertical = frame[frame["file"] != "integrated"].copy()
    vertical["term"] = vertical["file"].str.replace("_pressure_level.csv", "", regex=False)
    per_term = {
        "integrated": integrated.groupby("term")[["max_abs_diff", "max_rel_diff", "scale_rel_diff"]].max().to_dict("index"),
        "pressure_level": vertical.groupby("term")[["max_abs_diff", "max_rel_diff", "scale_rel_diff"]].max().to_dict("index"),
    }
    return {
        "pairs": sorted(set(zip(frame["track_id"], frame["check_id"]))),
        "tolerance_scale_relative": tolerance,
        "max_abs_diff": float(frame["max_abs_diff"].max()),
        "max_rel_diff": float(frame["max_rel_diff"].max()),
        "max_scale_rel_diff": float(frame["scale_rel_diff"].max()),
        "passed": bool(frame["scale_rel_diff"].max() <= tolerance),
        "per_term": per_term,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--tolerance", type=float, default=1e-9)
    args = parser.parse_args()
    config = RunConfig.load(args.run_root)
    checks = pd.read_csv(config.root / "reuse_checks.csv", dtype=str)
    rows: list[dict] = []
    for record in checks.itertuples(index=False):
        rows += compare_pair(config.results_dir, record.checks, record.track_id)
    pd.DataFrame(rows).to_csv(config.root / "reuse_check_comparison.csv", index=False)
    summary = summarise(rows, args.tolerance)
    (config.root / "reuse_check_comparison.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    print(json.dumps({key: summary[key] for key in summary if key != "per_term"}, indent=2, default=str))
    return 0 if summary["passed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
