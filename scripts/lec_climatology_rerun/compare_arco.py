#!/usr/bin/env python3
"""Equivalence of the ARCO-ERA5 route with the CDS route (CM-06 mandate 02).

    fields   read from ARCO the times, levels and box of existing CDS files and
             compare every value, per variable and level
    terms    run the pinned toolkit on ARCO files written by ``arco_extract
             extract`` and compare the LEC with the results already in the run

Both write CSV and JSON files under ``<run root>/arco/equivalence``. Results of
the run are only read.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.append(str(Path(__file__).resolve().parents[2]))

from scripts.lec_climatology_rerun.arco_extract import VARIABLES, Store, submit_time
from scripts.lec_climatology_rerun.common import RunConfig
from scripts.lec_climatology_rerun.worker import compute_one

GATED = ["Az", "Ae", "Kz", "Ke", "Cz", "Ca", "Ck", "Ce"]
TERM_LIMIT = 1e-3


def compare_fields(files: list[Path], folder: Path, connections: int, max_times: int) -> pd.DataFrame:
    import xarray as xr

    store, rows = Store(), []
    with ThreadPoolExecutor(10) as headers, ThreadPoolExecutor(connections) as ranges:
        for path in files:
            with xr.open_dataset(path) as cds:
                when = pd.DatetimeIndex(cds["valid_time"].values)[:max_times]
                row = np.round((90 - cds["latitude"].values) * 4).astype(int)
                column = np.round((cds["longitude"].values % 360) * 4).astype(int) % 1440
                level = cds["pressure_level"].values
                order = np.argsort(level)  # ARCO goes from 1 to 1000 hPa
                reads = [submit_time(store, headers, ranges, t, row.min(), row.max() + 1) for t in when]
                worst = {name: np.zeros((4, len(level))) for name in VARIABLES}
                for step, read in enumerate(reads):
                    read.wait()
                    for name in VARIABLES:
                        a = read.data[name][:, row - row.min()][:, :, column].astype("f8")
                        b = cds[name].values[step][order].astype("f8")
                        diff = np.abs(a - b)
                        w = worst[name]
                        w[0] = np.maximum(w[0], diff.max(axis=(1, 2)))
                        w[1] = np.maximum(w[1], np.abs(b).max(axis=(1, 2)))
                        w[2] = np.maximum(w[2], (b.max(axis=(1, 2)) - b.min(axis=(1, 2))))
                        w[3] += (diff > 0).mean(axis=(1, 2)) / len(when)
                    read.data.clear()
            for name, w in worst.items():
                rows += [{"file": path.name, "folder": path.parent.name, "variable": name, "level_hPa": level[order][k],
                          "max_abs_diff": w[0, k], "max_rel_diff": w[0, k] / w[1, k],
                          "max_diff_over_range": w[0, k] / w[2, k], "share_different": w[3, k],
                          "n_times": len(when)} for k in range(len(level))]
            print(path, "compared", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(folder / "fields.csv", index=False)
    return frame


def compare_one(config: RunConfig, check: RunConfig, folder: Path, track_id: str) -> pd.DataFrame:
    name = f"arcocheck-{track_id}"
    shutil.copyfile(config.tracks_dir / f"track_{track_id}.txt", check.tracks_dir / f"track_{name}.txt")
    target = check.downloads_dir / f"{name}_ERA5.nc"
    if not target.exists():
        target.hardlink_to(folder / "era5" / f"{track_id}_ERA5.nc")
    if compute_one(check, name) != 0:
        raise RuntimeError(f"toolkit failed for {name}; see {check.logs_dir}")
    old = pd.read_csv(config.results_dir / f"{track_id}_ERA5_track" / f"{track_id}_ERA5_track_results.csv", index_col=0)
    new = pd.read_csv(check.results_dir / f"{name}_ERA5_track" / f"{name}_ERA5_track_results.csv", index_col=0)
    if not old.index.equals(new.index) or list(old.columns) != list(new.columns):
        raise RuntimeError(f"different times or terms for {track_id}")
    rows = []
    for term in old.columns:
        a, b = new[term].astype(float), old[term].astype(float)
        scale = max(abs(b.mean()), b.std(ddof=0))
        rows.append({"track_id": track_id, "n_times": len(b), "term": term, "cds_mean": b.mean(), "arco_mean": a.mean(),
                     "scaled_diff_of_means": abs(a.mean() - b.mean()) / scale if scale else 0.0,
                     "max_scaled_diff_per_time": (a - b).abs().max() / scale if scale else 0.0,
                     "max_abs_diff": (a - b).abs().max()})
    return pd.DataFrame(rows)


def compare_terms(config: RunConfig, ids: list[str], folder: Path) -> pd.DataFrame:
    check = dataclasses.replace(config, run_root=str(folder / "run"))
    check.save()

    # Processes, not threads: HDF5 is not thread-safe.
    with ProcessPoolExecutor(3) as pool:
        frame = pd.concat(list(pool.map(partial(compare_one, config, check, folder), ids)))
    frame.to_csv(folder / "terms.csv", index=False)
    worst = frame[frame["term"].isin(GATED)]["scaled_diff_of_means"].max()
    (folder / "terms.json").write_text(json.dumps(
        {"ids": ids, "limit": TERM_LIMIT, "worst_gated": worst, "passed": bool(worst <= TERM_LIMIT)}, indent=1) + "\n")
    return frame


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["fields", "terms"])
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--files", type=Path, nargs="+", default=[])
    parser.add_argument("--ids", nargs="+", default=[])
    parser.add_argument("--connections", type=int, default=64)
    parser.add_argument("--max-times", type=int, default=4)
    args = parser.parse_args()
    config = RunConfig.load(args.run_root)
    folder = config.root / "arco" / "equivalence"
    folder.mkdir(parents=True, exist_ok=True)
    pd.set_option("display.width", 200, "display.max_rows", 200)
    if args.command == "fields":
        frame = compare_fields(args.files, folder, args.connections, args.max_times)
        print(frame.groupby(["folder", "file", "variable"])[
            ["max_abs_diff", "max_rel_diff", "max_diff_over_range", "share_different"]].max())
        return 0
    frame = compare_terms(config, args.ids, folder)
    print(frame.pivot(index="term", columns="track_id", values="scaled_diff_of_means").map("{:.1e}".format))
    return 0 if json.loads((folder / "terms.json").read_text())["passed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
