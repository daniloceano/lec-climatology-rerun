#!/usr/bin/env python3
"""Freeze the south-atlantic-cyclone-catalogue population into a new run root.

Catalogue mode of the corrected LEC workflow (front CM-06 of the cyclone
monitor). It adds to the article mode and changes none of it:

* Population: every ``track_id`` of ``catalogue_cyclones.parquet`` (the count is
  read from the data).
* Track files exactly like the article mode: only points at exact 3-hour UTC
  times (hour divisible by 3, no rounding), sorted, duplicates dropped,
  ``time;Lat;Lon``, ``%Y-%m-%d-%H%M``, 6 decimals, longitude -180..180 as stored
  in the catalogue ``lon`` column. Fewer than 2 points -> ``FAILED_FINAL`` with
  reason ``TOO_SHORT``.
* Priority tiers (SQLite/manifest column ``priority``): 1 = genesis in ARG,
  LA-PLATA or SE-BR; 2 = any other genesis region; 3 = no genesis region;
  9 = deferred (``DEFERRED`` state, never scheduled). A track is deferred when
  its 15 x 15 degree moving box crosses the +/-180 degree seam at any time
  step (this includes every track that crosses the antimeridian): the pinned
  toolkit selects the moving box with a plain longitude slice and does not
  support wrapped domains, so such boxes would be silently truncated.
* Lifecycle windows: none. The LEC is computed per time step for the whole
  track; phase aggregation is a later, separate step.
* Reuse (criterion L2): a catalogue track linked as ``matched`` in
  ``old_to_new_ids.csv`` whose old id is ``COMPLETE`` in the validated corrected
  run is reused only if its new track file is byte-identical to the old run's
  track file and the run configurations are identical except for paths,
  population and worker counts. Outputs are copied (never moved or linked),
  renamed to the new id with contents unchanged, validated, and recorded in
  ``reuse.csv`` and ``reuse_files.csv`` with the old files' sha256.

The old run root is opened read-only (SQLite ``immutable=1``); nothing is
written there.

Run (on Swell, from the repository root)::

    python -m scripts.lec_climatology_rerun.prepare_catalogue \\
        --run-root /p1-swell/danilocs/lec_catalogue_v1 \\
        --catalogue-repo /home/danilocs/south-atlantic-cyclone-catalogue \\
        --old-run-root /p1-swell/danilocs/lec_climatology_corrected_v2
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pandas as pd

# Allow running this file directly, not only as `python -m`.
sys.path.append(str(Path(__file__).resolve().parents[2]))

from scripts.lec_climatology_rerun.common import (  # noqa: E402
    ANALYSIS_LEVELS,
    PRESSURE_LEVELS,
    PROJECT_ROOT,
    RunConfig,
    StateDB,
    git_output,
    sha256_file,
    utc_now,
    validate_run_output,
)

TIER1_REGIONS = {"ARG", "LA-PLATA", "SE-BR"}
DEFERRED_TIER = 9
MOVING_BOX_DEGREES = 15.0
DOWNLOAD_BUFFER_DEGREES = 15
ERA5_PRODUCT = "reanalysis-era5-pressure-levels"
# The flags the worker passes to the toolkit (worker.compute_one). Recorded so
# that two run roots can be compared; changing them requires a decision.
TOOLKIT_FLAGS = ["-t", "-r", "-v", "--cdsapi", "--time-resolution", "3", "--trackfile"]
REUSE_CHECK_PREFIX = "reusecheck-"

# config.json keys allowed to differ between the old run and a catalogue run
# for reuse: paths, population (mode) and worker counts. Everything else must
# be identical.
CONFIG_KEYS_ALLOWED_TO_DIFFER = {
    "run_root", "paper_repo", "toolkit_source", "toolkit_worktree", "keys_file",
    "initial_download_workers", "max_download_workers", "max_compute_workers",
    "backpressure_downloaded", "mode", "status_interval_seconds",
}


def era5_settings() -> dict[str, Any]:
    """The ERA5/box settings in the same shape as the article provenance."""
    return {
        "moving_domain_degrees": [int(MOVING_BOX_DEGREES), int(MOVING_BOX_DEGREES)],
        "download_buffer_degrees": DOWNLOAD_BUFFER_DEGREES,
        "requested_pressure_hpa": [int(level) for level in PRESSURE_LEVELS],
        "analysis_pressure_hpa": [int(level) for level in ANALYSIS_LEVELS],
        "variables": ["u", "v", "t", "w", "z"],
    }


# ---------------------------------------------------------------- tracks ---

def three_hourly(points: pd.DataFrame) -> pd.DataFrame:
    """Exact 3-hour UTC points (no rounding), sorted, duplicate times dropped."""
    times = points["time"]
    exact = times.dt.hour.mod(3).eq(0) & times.dt.minute.eq(0) & times.dt.second.eq(0)
    exact &= times.dt.microsecond.eq(0) & times.dt.nanosecond.eq(0)
    selected = points.loc[exact].sort_values(["track_id", "time"], kind="mergesort")
    return selected.drop_duplicates(["track_id", "time"], keep="first")


def track_text(cyclone: pd.DataFrame) -> str:
    """Toolkit track file, byte-for-byte like the article mode."""
    lines = ["time;Lat;Lon"]
    for when, lat, lon in zip(cyclone["time"], cyclone["lat"], cyclone["lon"]):
        lines.append(f"{when.strftime('%Y-%m-%d-%H%M')};{lat:.6f};{lon:.6f}")
    return "\n".join(lines) + "\n"


def crosses_antimeridian(lons: pd.Series) -> bool:
    return bool(lons.diff().abs().gt(180).any())


def box_crosses_seam(lons: pd.Series) -> bool:
    half = MOVING_BOX_DEGREES / 2
    return bool(((lons - half) < -180).any() or ((lons + half) > 180).any())


def box_beyond_pole(lats: pd.Series) -> bool:
    return bool(((lats - MOVING_BOX_DEGREES / 2) < -90).any())


def envelope(cyclone: pd.DataFrame) -> dict[str, float]:
    """Same CDS envelope rule as the article mode (worker.download_one)."""
    north = min(90, math.ceil(float(cyclone["lat"].max()) + DOWNLOAD_BUFFER_DEGREES))
    south = max(-90, math.floor(float(cyclone["lat"].min()) - DOWNLOAD_BUFFER_DEGREES))
    west = max(-180, math.floor(float(cyclone["lon"].min()) - DOWNLOAD_BUFFER_DEGREES))
    east = min(180, math.ceil(float(cyclone["lon"].max()) + DOWNLOAD_BUFFER_DEGREES))
    return {"north": north, "south": south, "west": west, "east": east,
            "download_envelope_degrees2": (north - south) * (east - west)}


def priority_for(region: Any, deferred: bool) -> int:
    if deferred:
        return DEFERRED_TIER
    if region is None or (isinstance(region, float) and math.isnan(region)) or pd.isna(region):
        return 3
    return 1 if str(region) in TIER1_REGIONS else 2


# ----------------------------------------------------------------- reuse ---

def compare_configs(old_root: Path, new_config: RunConfig) -> list[str]:
    """Differences that forbid reuse (everything but paths/population/workers)."""
    differences: list[str] = []
    old = json.loads((old_root / "config.json").read_text())
    new = asdict(new_config)
    for key in sorted(set(old) | set(new)):
        if key in CONFIG_KEYS_ALLOWED_TO_DIFFER:
            continue
        if key not in old:
            differences.append(f"config.{key}: absent in old run, {new[key]!r} in new run")
        elif key not in new:
            differences.append(f"config.{key}: {old[key]!r} in old run, absent in new run")
        elif old[key] != new[key]:
            differences.append(f"config.{key}: {old[key]!r} != {new[key]!r}")
    old_provenance = json.loads((old_root / "provenance.json").read_text())
    old_era5 = old_provenance.get("era5", {})
    for key, value in era5_settings().items():
        if old_era5.get(key) != value:
            differences.append(f"era5.{key}: {old_era5.get(key)!r} != {value!r}")
    if old_provenance.get("toolkit_commit") != new_config.toolkit_commit:
        differences.append("provenance.toolkit_commit differs")
    if old_provenance.get("tracks", {}).get("time_resolution_hours") != new_config.time_resolution_hours:
        differences.append("tracks.time_resolution_hours differs")
    return differences


def old_complete_ids(old_root: Path) -> set[str]:
    """COMPLETE ids of the old run, opened strictly read-only."""
    uri = f"file:{old_root / 'state.sqlite3'}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    try:
        return {str(row[0]) for row in connection.execute(
            "SELECT track_id FROM cyclones WHERE state='COMPLETE'"
        )}
    finally:
        connection.close()


def track_difference(old_text: str, new_text: str) -> str:
    """Reason why two track files differ (for the reuse report)."""
    old_rows = [line.split(";") for line in old_text.strip().splitlines()[1:]]
    new_rows = [line.split(";") for line in new_text.strip().splitlines()[1:]]
    if len(old_rows) != len(new_rows):
        return "number_of_points_differs"
    if [row[0] for row in old_rows] != [row[0] for row in new_rows]:
        return "time_differs"
    if [row[1:] for row in old_rows] != [row[1:] for row in new_rows]:
        return "position_differs"
    return "format_differs"


def copy_old_result(old_dir: Path, old_id: str, new_dir: Path, new_id: str) -> list[dict[str, str]]:
    """Copy old validated outputs under the new id: names adapted, contents unchanged.

    ``periods.csv`` holds the article's frozen windows and is not part of the
    catalogue product, so it is not copied. Empty directories (Figures) are
    not needed either. Returns one record per copied file with sha256.
    """
    records = []
    for source in sorted(old_dir.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(old_dir)
        if relative.as_posix() == "periods.csv":
            continue
        name = relative.name.replace(old_id, new_id)
        target = new_dir / relative.parent / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        digest = sha256_file(source)
        if sha256_file(target) != digest:
            raise RuntimeError(f"copy of {source} changed its contents")
        records.append({
            "track_id": new_id, "old_track_id": old_id, "old_file": str(source),
            "new_file": f"lec_results/{new_id}_ERA5_track/{(relative.parent / name).as_posix()}",
            "sha256": digest,
        })
    return records


# ---------------------------------------------------------------- pilots ---

def choose_catalogue_pilots(manifest: pd.DataFrame) -> dict[str, str]:
    """Pilots among the cyclones that will actually be computed.

    shortest, median and a long track with the smallest envelope among the
    longest 5% (as the article mode chooses them), the tier-3 track reaching
    the highest latitude (most poleward point), and the largest envelope below
    the 99th percentile.
    """
    runnable = manifest[(manifest["priority"] != DEFERRED_TIER) & manifest["reused_from"].isna()]
    runnable = runnable.set_index("track_id")
    durations = runnable["lifecycle_hours"]
    pilots: dict[str, str] = {}

    def add(track_id: Any, why: str) -> None:
        pilots.setdefault(str(track_id), why)

    add(durations.idxmin(), "shortest")
    add((durations - durations.median()).abs().idxmin(), "median")
    long_candidates = runnable.loc[durations.ge(durations.quantile(0.95))]
    add(long_candidates["download_envelope_degrees2"].idxmin(), "long_small_envelope")
    tier3 = runnable[runnable["priority"] == 3]
    if not tier3.empty:
        add(tier3["min_lat"].idxmin(), "tier3_highest_latitude")
    env = runnable["download_envelope_degrees2"]
    below = runnable[env <= env.quantile(0.99)]
    add(below["download_envelope_degrees2"].idxmax(), "largest_envelope_below_p99")
    return pilots


def choose_reuse_checks(reuse: pd.DataFrame, count: int = 2) -> list[str]:
    """Two reused cyclones to recompute: the shortest and the median length."""
    reused = reuse[reuse["reused"]].sort_values(["lifecycle_hours", "track_id"])
    if reused.empty:
        return []
    picks = [reused.iloc[0]["track_id"], reused.iloc[len(reused) // 2]["track_id"]]
    return list(dict.fromkeys(str(value) for value in picks))[:count]


# --------------------------------------------------------------- prepare ---

def load_catalogue(catalogue_repo: Path, old_to_new: Path | None) -> dict[str, Any]:
    processed = catalogue_repo / "data" / "processed"
    inputs = {
        "catalogue_cyclones": processed / "catalogue_cyclones.parquet",
        "catalogue_points": processed / "catalogue_points.parquet",
        "old_to_new_ids": old_to_new or processed / "old_to_new_ids.csv",
        "catalogue_phases": processed / "catalogue_phases.parquet",
    }
    for name, path in inputs.items():
        if not path.is_file():
            raise FileNotFoundError(f"{name} not found: {path}")
    return inputs


def prepare_catalogue(
    config: RunConfig,
    catalogue_repo: Path,
    old_run_root: Path | None,
    old_to_new: Path | None = None,
    reuse_enabled: bool = True,
) -> dict[str, Any]:
    if not config.is_catalogue:
        raise ValueError("prepare_catalogue requires a catalogue-mode RunConfig")
    if config.db.exists():
        raise RuntimeError(f"run root already prepared: {config.db}")
    inputs = load_catalogue(catalogue_repo, old_to_new)
    config.create_directories()
    config.save()

    cyclones = pd.read_parquet(inputs["catalogue_cyclones"], columns=["track_id", "genesis_region"])
    cyclones["track_id"] = cyclones["track_id"].astype(str)
    if cyclones["track_id"].duplicated().any():
        raise RuntimeError("catalogue_cyclones.parquet has duplicate track_id")
    points = pd.read_parquet(inputs["catalogue_points"], columns=["track_id", "time", "lat", "lon"])
    points["track_id"] = points["track_id"].astype(str)
    points = three_hourly(points)
    grouped = {track_id: frame for track_id, frame in points.groupby("track_id", sort=False)}
    missing = sorted(set(cyclones["track_id"]) - set(grouped))

    pairs = pd.read_csv(inputs["old_to_new_ids"])
    matched = pairs[pairs["status"] == "matched"].copy()
    matched["new_track_id"] = matched["new_track_id"].astype("int64").astype(str)
    matched["old_track_id"] = matched["old_track_id"].astype("int64").astype(str)
    if matched["new_track_id"].duplicated().any():
        raise RuntimeError("old_to_new_ids.csv links one new track to several old tracks")
    new_to_old = dict(zip(matched["new_track_id"], matched["old_track_id"]))

    config_differences: list[str] = []
    old_complete: set[str] = set()
    if old_run_root is not None:
        config_differences = compare_configs(old_run_root, config)
        old_complete = old_complete_ids(old_run_root)

    rows: list[dict[str, Any]] = []
    reuse_rows: list[dict[str, Any]] = []
    for record in cyclones.sort_values("track_id").itertuples(index=False):
        track_id = record.track_id
        cyclone = grouped.get(track_id)
        n = 0 if cyclone is None else len(cyclone)
        row: dict[str, Any] = {
            "track_id": track_id, "genesis_region": record.genesis_region,
            "n_timesteps": n, "reused_from": None, "status_reason": None,
        }
        if n < 2:
            row.update({"priority": priority_for(record.genesis_region, False),
                        "start": None, "end": None, "lifecycle_hours": 0.0,
                        "track_sha256": None, "crosses_antimeridian": False,
                        "box_crosses_seam": False, "box_beyond_pole": False,
                        "min_lat": float("nan"), "download_envelope_degrees2": float("nan"),
                        "status_reason": "TOO_SHORT"})
            rows.append(row)
            continue
        text = track_text(cyclone)
        track_path = config.tracks_dir / f"track_{track_id}.txt"
        temp = track_path.with_suffix(".txt.part")
        temp.write_text(text)
        temp.replace(track_path)
        seam = box_crosses_seam(cyclone["lon"])
        start, end = cyclone["time"].iloc[0], cyclone["time"].iloc[-1]
        row.update({
            "priority": priority_for(record.genesis_region, seam),
            "start": start.isoformat(), "end": end.isoformat(),
            "lifecycle_hours": (end - start).total_seconds() / 3600,
            "track_sha256": sha256_file(track_path),
            "crosses_antimeridian": crosses_antimeridian(cyclone["lon"]),
            "box_crosses_seam": seam,
            "box_beyond_pole": box_beyond_pole(cyclone["lat"]),
            "min_lat": float(cyclone["lat"].min()),
            "download_envelope_degrees2": envelope(cyclone)["download_envelope_degrees2"],
        })
        if seam:
            row["status_reason"] = "DEFERRED_ANTIMERIDIAN"
        rows.append(row)

        old_id = new_to_old.get(track_id)
        if old_id is None or old_run_root is None:
            continue
        info = {"track_id": track_id, "old_track_id": old_id,
                "lifecycle_hours": row["lifecycle_hours"], "old_complete": old_id in old_complete,
                "identical_track": False, "reused": False, "reason": None}
        if not info["old_complete"]:
            info["reason"] = "old_not_complete"
        else:
            old_track = old_run_root / "tracks" / f"track_{old_id}.txt"
            old_text = old_track.read_text() if old_track.is_file() else None
            if old_text is None:
                info["reason"] = "old_track_missing"
            elif old_text.encode() != text.encode():
                info["reason"] = track_difference(old_text, text)
            else:
                info["identical_track"] = True
                if config_differences:
                    info["reason"] = "configuration_differs"
                elif not reuse_enabled:
                    info["reason"] = "reuse_disabled"
                elif seam:
                    info["reason"] = "deferred_tier"
                else:
                    info["reused"] = True
        reuse_rows.append(info)

    # Copy, validate and record reused outputs.
    file_records: list[dict[str, str]] = []
    reused_ok: dict[str, str] = {}
    by_id = {row["track_id"]: row for row in rows}
    for info in reuse_rows:
        if not info["reused"]:
            continue
        track_id, old_id = info["track_id"], info["old_track_id"]
        old_dir = old_run_root / "lec_results" / f"{old_id}_ERA5_track"
        part = config.results_dir / f".{track_id}_ERA5_track.reuse.part"
        if part.exists():
            shutil.rmtree(part)
        try:
            records = copy_old_result(old_dir, old_id, part, track_id)
            validate_run_output(config, track_id, part)
        except Exception as exc:
            shutil.rmtree(part, ignore_errors=True)
            info["reused"] = False
            info["reason"] = f"validation_failed: {str(exc)[:200]}"
            continue
        part.replace(config.results_dir / f"{track_id}_ERA5_track")
        file_records.extend(records)
        reused_ok[track_id] = old_id
        by_id[track_id]["reused_from"] = old_id

    manifest = pd.DataFrame(rows)
    reuse = pd.DataFrame(reuse_rows, columns=[
        "track_id", "old_track_id", "lifecycle_hours", "old_complete",
        "identical_track", "reused", "reason",
    ])
    pilots = choose_catalogue_pilots(manifest)
    manifest["is_pilot"] = manifest["track_id"].isin(pilots)
    manifest["pilot_reason"] = manifest["track_id"].map(pilots)
    write_csv(manifest, config.manifest)
    write_csv(reuse, config.root / "reuse.csv")
    write_csv(pd.DataFrame(file_records, columns=["track_id", "old_track_id", "old_file", "new_file", "sha256"]),
              config.root / "reuse_files.csv")

    # Reuse checks: two reused cyclones recomputed from scratch under separate
    # pilot ids; their results never replace the reused ones.
    checks = choose_reuse_checks(reuse)
    check_rows = []
    for track_id in checks:
        check_id = f"{REUSE_CHECK_PREFIX}{track_id}"
        shutil.copyfile(config.tracks_dir / f"track_{track_id}.txt", config.tracks_dir / f"track_{check_id}.txt")
        source = by_id[track_id]
        check_rows.append({"track_id": check_id, "checks": track_id, "old_track_id": reused_ok[track_id],
                           "n_timesteps": source["n_timesteps"], "lifecycle_hours": source["lifecycle_hours"],
                           "priority": 0, "role": "reuse_check"})
    write_csv(pd.DataFrame(check_rows, columns=["track_id", "checks", "old_track_id", "n_timesteps",
                                                "lifecycle_hours", "priority", "role"]),
              config.root / "reuse_checks.csv")

    db = StateDB(config.db)
    db.add_cyclones(manifest.to_dict("records"), set(pilots))
    db.add_cyclones(check_rows, {row["track_id"] for row in check_rows})
    now = utc_now()
    for row in rows:
        if row["status_reason"] == "TOO_SHORT":
            db.transition(row["track_id"], "FAILED_FINAL", error="TOO_SHORT")
        elif row["status_reason"] == "DEFERRED_ANTIMERIDIAN":
            db.transition(row["track_id"], "DEFERRED", error="DEFERRED_ANTIMERIDIAN")
    for track_id, old_id in reused_ok.items():
        db.conn.execute("UPDATE cyclones SET reused_from=? WHERE track_id=?", (old_id, track_id))
        db.transition(track_id, "COMPLETE", completed_at=now, last_error=None)
    db.conn.commit()

    repository_commit = git_output(Path(config.paper_repo), "rev-parse", "HEAD")
    catalogue_commit = git_output(catalogue_repo, "rev-parse", "HEAD")
    catalogue_dirty = bool(git_output(catalogue_repo, "status", "--porcelain", "--untracked-files=no"))
    tiers = manifest["priority"].value_counts().sort_index()
    summary = {
        "matched": int(len(matched)),
        "matched_in_catalogue": int(len(reuse)),
        "old_complete": int(reuse["old_complete"].sum()) if len(reuse) else 0,
        "identical_track": int(reuse["identical_track"].sum()) if len(reuse) else 0,
        "reused": len(reused_ok),
        "not_reused_reasons": reuse.loc[~reuse["reused"], "reason"].value_counts().to_dict() if len(reuse) else {},
        "config_differences": config_differences,
        "reuse_checks": checks,
    }
    meta = {
        "initialized_at": utc_now(),
        "run_mode": "catalogue",
        "repository_commit": repository_commit,
        "toolkit_commit": config.toolkit_commit,
        "correction_commit": config.correction_commit,
        "population_count": len(manifest),
        "population_source": str(inputs["catalogue_cyclones"]),
        "catalogue_commit": catalogue_commit,
        "pilot_ids": ",".join(list(pilots) + [row["track_id"] for row in check_rows]),
        "cumulative_active_runtime": 0,
    }
    for key, value in meta.items():
        db.set_meta(key, value)
    db.event("prepare", "POPULATION_FROZEN",
             f"{len(manifest)} cyclones; tiers={tiers.to_dict()}; reused={len(reused_ok)}; pilots={list(pilots)}")
    db.close()

    provenance = {
        "created_at": utc_now(),
        "mode": "catalogue",
        "repository_commit": repository_commit,
        "toolkit_commit": config.toolkit_commit,
        "correction_commit": config.correction_commit,
        "catalogue": {
            "repository": str(catalogue_repo),
            "commit": catalogue_commit,
            "tracked_files_modified": catalogue_dirty,
            "inputs": {name: {"path": str(path), "sha256": sha256_file(path)} for name, path in inputs.items()},
            "phases_note": "catalogue_phases.parquet recorded for provenance only; not used by the run",
        },
        "population": {
            "source": str(inputs["catalogue_cyclones"]),
            "sha256": sha256_file(inputs["catalogue_cyclones"]),
            "selected_cyclones": int(len(manifest)),
            "criteria": "every track_id of catalogue_cyclones.parquet",
            "missing_points": len(missing),
            "too_short": int((manifest["status_reason"] == "TOO_SHORT").sum()),
            "tiers": {str(key): int(value) for key, value in tiers.items()},
            "tier_rule": "1 = genesis_region in ARG, LA-PLATA, SE-BR; 2 = other genesis_region; "
                         "3 = genesis_region null; 9 = deferred (moving box crosses the +/-180 seam)",
        },
        "tracks": {
            "source": str(inputs["catalogue_points"]),
            "time_resolution_hours": config.time_resolution_hours,
            "selection": "exact UTC hours divisible by 3 (no rounding); duplicates dropped; lon as stored (-180..180)",
        },
        "antimeridian": {
            "crossing_tracks": int(manifest["crosses_antimeridian"].sum()),
            "box_crossing_seam_tracks": int(manifest["box_crosses_seam"].sum()),
            "box_beyond_pole_tracks": int(manifest["box_beyond_pole"].sum()),
            "policy": "tracks whose 15x15 moving box crosses +/-180 are DEFERRED (tier 9), not run",
        },
        "phase_windows": {"policy": "none; per-timestep LEC only, phase aggregation is a later step"},
        "era5": {**era5_settings(), "product": ERA5_PRODUCT},
        "toolkit_flags": TOOLKIT_FLAGS,
        "reuse": summary,
        "workers": {
            "download_initial": config.initial_download_workers,
            "download_max": config.max_download_workers,
            "compute": config.max_compute_workers,
            "backpressure_downloaded": config.backpressure_downloaded,
        },
        "pilots": pilots,
        "pilot_selection": "shortest, median, smallest envelope among the longest 5%, tier-3 most poleward, "
                           "largest envelope below p99; plus two reused cyclones recomputed as reusecheck-<id>",
        "old_run_root": str(old_run_root) if old_run_root else None,
    }
    (config.root / "provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True, default=str) + "\n")
    return provenance


def write_csv(frame: pd.DataFrame, path: Path) -> None:
    temp = path.with_suffix(path.suffix + ".part")
    frame.to_csv(temp, index=False, quoting=csv.QUOTE_MINIMAL)
    temp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--catalogue-repo", type=Path, required=True)
    parser.add_argument("--old-run-root", type=Path, help="validated corrected run used for reuse (read only)")
    parser.add_argument("--old-to-new", type=Path, help="defaults to <catalogue>/data/processed/old_to_new_ids.csv")
    parser.add_argument("--no-reuse", action="store_true")
    parser.add_argument("--paper-repo", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--toolkit-source", type=Path, default=Path("/p1-swell/danilocs/LorenzCycleToolkit"))
    parser.add_argument("--toolkit-worktree", type=Path)
    parser.add_argument("--keys-file", type=Path, default=Path("/p1-swell/danilocs/cds-keys"))
    parser.add_argument("--conda-env", default="lorenz")
    parser.add_argument("--download-workers", type=int, default=16)
    parser.add_argument("--max-download-workers", type=int, default=22)
    parser.add_argument("--compute-workers", type=int, default=8)
    parser.add_argument("--backpressure", type=int, default=44)
    args = parser.parse_args()
    if args.run_root.exists():
        raise SystemExit(f"run root already exists: {args.run_root}")
    worktree = args.toolkit_worktree or args.run_root / "LorenzCycleToolkit-pinned"
    config = RunConfig(
        run_root=str(args.run_root.resolve()),
        paper_repo=str(args.paper_repo.resolve()),
        toolkit_source=str(args.toolkit_source.resolve()),
        toolkit_worktree=str(worktree.resolve()),
        keys_file=str(args.keys_file.resolve()),
        conda_env=args.conda_env,
        initial_download_workers=args.download_workers,
        max_download_workers=args.max_download_workers,
        max_compute_workers=args.compute_workers,
        backpressure_downloaded=args.backpressure,
        mode="catalogue",
    )
    result = prepare_catalogue(config, args.catalogue_repo.resolve(),
                               args.old_run_root.resolve() if args.old_run_root else None,
                               args.old_to_new, reuse_enabled=not args.no_reuse)
    print(json.dumps({key: result[key] for key in ("population", "antimeridian", "reuse", "pilots")},
                     indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
