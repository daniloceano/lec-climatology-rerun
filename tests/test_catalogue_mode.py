"""Catalogue mode (CM-06): preparation, tiers, reuse identity, antimeridian, order."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts.lec_climatology_rerun.common import (
    ANALYSIS_LEVELS,
    PROJECT_ROOT,
    REQUIRED_RESULT_COLUMNS,
    REQUIRED_VERTICAL_TERMS,
    RunConfig,
    StateDB,
    validate_lec_output,
)
from scripts.lec_climatology_rerun.compare_reuse_checks import compare_pair, summarise
from scripts.lec_climatology_rerun.pipeline import SCHEDULE_ORDER
from scripts.lec_climatology_rerun.preflight_keys import worker_counts
from scripts.lec_climatology_rerun.prepare_catalogue import (
    box_crosses_seam,
    crosses_antimeridian,
    era5_settings,
    prepare_catalogue,
    priority_for,
    three_hourly,
    track_text,
)


def write_result(directory: Path, track_id: str, times: pd.DatetimeIndex, value: float = 1.0,
                 periods: bool = True) -> None:
    """A minimal toolkit result directory that passes validation."""
    vertical = directory / "results_vertical_levels"
    vertical.mkdir(parents=True)
    frame = pd.DataFrame({"time": times, **{term: np.full(len(times), value) for term in sorted(REQUIRED_RESULT_COLUMNS)}})
    frame.to_csv(directory / f"{track_id}_ERA5_track_results.csv", index=False)
    if periods:
        pd.DataFrame({
            "phase": ["incipient", "intensification", "mature", "decay"],
            "start": [times[0]] * 4, "end": [times[-1]] * 4,
        }).to_csv(directory / "periods.csv", index=False)
    pd.DataFrame({"time": [f"{t:%Y-%m-%d-%H%M}" for t in times]}).to_csv(
        directory / f"{track_id}_ERA5_track_trackfile", sep=";", index=False
    )
    levels = [int(level) * 100 for level in ANALYSIS_LEVELS]
    for term in REQUIRED_VERTICAL_TERMS:
        pd.DataFrame(np.full((len(times), len(levels)), value), index=times, columns=levels).to_csv(
            vertical / f"{term}_pressure_level.csv"
        )
    (directory / f"log.{track_id}_ERA5").write_text("Analysis complete\n")


def test_three_hourly_selection_is_exact_without_rounding():
    times = pd.to_datetime([
        "2000-01-01 00:00", "2000-01-01 01:00", "2000-01-01 03:00", "2000-01-01 03:00",
        "2000-01-01 05:59", "2000-01-01 06:30", "2000-01-01 09:00",
    ])
    points = pd.DataFrame({"track_id": "1", "time": times, "lat": range(7), "lon": range(7)})
    selected = three_hourly(points.sample(frac=1, random_state=0))
    assert [f"{t:%H%M}" for t in selected["time"]] == ["0000", "0300", "0900"]
    assert track_text(selected).splitlines()[1] == "2000-01-01-0000;0.000000;0.000000"


def test_priority_tiers():
    assert priority_for("ARG", False) == 1
    assert priority_for("LA-PLATA", False) == 1
    assert priority_for("SE-BR", False) == 1
    assert priority_for("SE-SAO", False) == 2
    assert priority_for(None, False) == 3
    assert priority_for(float("nan"), False) == 3
    assert priority_for("ARG", True) == 9


def test_antimeridian_and_seam_detection():
    assert crosses_antimeridian(pd.Series([178.0, 179.5, -179.5]))
    assert not crosses_antimeridian(pd.Series([-50.0, -40.0]))
    assert box_crosses_seam(pd.Series([-175.0, -170.0]))  # box reaches -182.5
    assert not box_crosses_seam(pd.Series([-172.0, -40.0]))


def test_scheduler_order_tier_then_length_and_article_unchanged(tmp_path: Path):
    db = StateDB(tmp_path / "state.sqlite3")
    db.add_cyclones([
        {"track_id": "a", "n_timesteps": 2, "lifecycle_hours": 3, "priority": 2},
        {"track_id": "b", "n_timesteps": 2, "lifecycle_hours": 90, "priority": 1},
        {"track_id": "c", "n_timesteps": 2, "lifecycle_hours": 6, "priority": 1},
        {"track_id": "d", "n_timesteps": 2, "lifecycle_hours": 1, "priority": 3},
    ], set())
    order = [row["track_id"] for row in db.rows(f"state='PENDING' {SCHEDULE_ORDER}")]
    assert order == ["c", "b", "a", "d"]
    db.close()
    article = StateDB(tmp_path / "article.sqlite3")
    article.add_cyclones([
        {"track_id": "x", "n_timesteps": 2, "lifecycle_hours": 30},
        {"track_id": "y", "n_timesteps": 2, "lifecycle_hours": 3},
    ], set())
    assert [row["track_id"] for row in article.rows(f"1=1 {SCHEDULE_ORDER}")] == ["y", "x"]
    assert {row["priority"] for row in article.rows()} == {0}
    article.close()


def test_schema_migration_adds_columns_to_existing_database(tmp_path: Path):
    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE cyclones (track_id TEXT PRIMARY KEY, state TEXT NOT NULL, is_pilot INTEGER NOT NULL DEFAULT 0, "
        "n_timesteps INTEGER NOT NULL, lifecycle_hours REAL NOT NULL, download_attempts INTEGER NOT NULL DEFAULT 0, "
        "compute_attempts INTEGER NOT NULL DEFAULT 0, bytes_downloaded INTEGER NOT NULL DEFAULT 0, key_id TEXT, "
        "next_retry_at REAL NOT NULL DEFAULT 0, last_error TEXT, started_download_at TEXT, downloaded_at TEXT, "
        "started_compute_at TEXT, completed_at TEXT, download_seconds REAL, compute_seconds REAL, updated_at TEXT NOT NULL)"
    )
    connection.execute("INSERT INTO cyclones(track_id,state,n_timesteps,lifecycle_hours,updated_at) VALUES('1','COMPLETE',2,3,'t')")
    connection.commit()
    connection.close()
    db = StateDB(path)
    row = db.rows()[0]
    assert row["priority"] == 0 and row["role"] == "population" and row["reused_from"] is None
    db.close()


def test_worker_rule_from_authorised_accounts():
    assert worker_counts(39) == {
        "max_download_workers": 36, "initial_download_workers": 16,
        "max_compute_workers": 8, "backpressure_downloaded": 72,
    }
    assert worker_counts(10)["initial_download_workers"] == 7


def test_catalogue_validation_skips_only_periods(tmp_path: Path):
    times = pd.date_range("2000-01-01", periods=3, freq="3h")
    directory = tmp_path / "1_ERA5_track"
    write_result(directory, "1", times, periods=False)
    expected = [str(value) for value in times]
    with pytest.raises(ValueError, match="periods.csv"):
        validate_lec_output(directory, "1", expected)
    assert validate_lec_output(directory, "1", expected, require_periods=False)["rows"] == 3
    (directory / "log.1_ERA5").write_text("no marker\n")
    with pytest.raises(ValueError, match="completion marker"):
        validate_lec_output(directory, "1", expected, require_periods=False)


# --------------------------------------------------- full synthetic prepare ---

def make_catalogue(root: Path) -> Path:
    processed = root / "data" / "processed"
    processed.mkdir(parents=True)
    hourly = pd.date_range("2000-01-01", periods=13, freq="1h")  # 00..12 -> 5 points at 3 h
    tracks = {
        # new id: (genesis_region, lats, lons)
        "101": ("ARG", -40.0, -50.0),          # identical to old 9001 -> reused
        "102": ("SE-SAO", -45.0, -30.0),       # old 9002 differs in position
        "103": (None, -60.0, -20.0),           # tier 3, not matched
        "104": ("SE-BR", -50.0, 178.0),        # crosses the antimeridian -> tier 9
    }
    point_rows = []
    for track_id, (_, lat, lon) in tracks.items():
        for step, when in enumerate(hourly):
            value = lon + 0.5 * step
            if value > 180:
                value -= 360
            point_rows.append({"track_id": int(track_id), "time": when, "lat": lat - 0.1 * step, "lon": value})
    point_rows.append({"track_id": 105, "time": pd.Timestamp("2000-01-01 03:00"), "lat": -40.0, "lon": -40.0})
    pd.DataFrame(point_rows).to_parquet(processed / "catalogue_points.parquet")
    pd.DataFrame({
        "track_id": [101, 102, 103, 104, 105],
        "genesis_region": ["ARG", "SE-SAO", None, "SE-BR", "ARG"],
    }).to_parquet(processed / "catalogue_cyclones.parquet")
    pd.DataFrame({"track_id": [101], "phase": ["incipient"]}).to_parquet(processed / "catalogue_phases.parquet")
    pd.DataFrame({
        "old_track_id": [9001, 9002, 9003],
        "new_track_id": [101.0, 102.0, np.nan],
        "status": ["matched", "matched", "unmatched"],
    }).to_csv(processed / "old_to_new_ids.csv", index=False)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "-m", "init"], check=True)
    return root


def make_old_run(root: Path, catalogue: Path, template: RunConfig) -> Path:
    (root / "tracks").mkdir(parents=True)
    old_config = {**asdict(template), "run_root": str(root), "max_download_workers": 22}
    old_config.pop("mode")
    old_config.pop("status_interval_seconds")
    (root / "config.json").write_text(json.dumps(old_config))
    (root / "provenance.json").write_text(json.dumps({
        "toolkit_commit": template.toolkit_commit,
        "era5": era5_settings(),
        "tracks": {"time_resolution_hours": 3},
    }))
    points = pd.read_parquet(catalogue / "data" / "processed" / "catalogue_points.parquet")
    points["track_id"] = points["track_id"].astype(str)
    selected = three_hourly(points)
    first = selected[selected["track_id"] == "101"]
    (root / "tracks" / "track_9001.txt").write_text(track_text(first))
    second = selected[selected["track_id"] == "102"].copy()
    second["lat"] += 0.01
    (root / "tracks" / "track_9002.txt").write_text(track_text(second))
    write_result(root / "lec_results" / "9001_ERA5_track", "9001", pd.DatetimeIndex(first["time"]), value=2.5)
    connection = sqlite3.connect(root / "state.sqlite3")
    connection.execute("CREATE TABLE cyclones (track_id TEXT PRIMARY KEY, state TEXT)")
    connection.executemany("INSERT INTO cyclones VALUES(?,?)", [("9001", "COMPLETE"), ("9002", "COMPLETE")])
    connection.commit()
    connection.close()
    return root


def catalogue_config(run_root: Path) -> RunConfig:
    return RunConfig(
        run_root=str(run_root), paper_repo=str(PROJECT_ROOT),
        toolkit_source=str(run_root / "src"), toolkit_worktree=str(run_root / "wt"),
        keys_file=str(run_root / "keys"), mode="catalogue",
    )


def test_prepare_catalogue_tiers_reuse_and_antimeridian(tmp_path: Path):
    catalogue = make_catalogue(tmp_path / "catalogue")
    config = catalogue_config(tmp_path / "run")
    old = make_old_run(tmp_path / "old", catalogue, config)
    old_files_before = {p: p.read_bytes() for p in old.rglob("*") if p.is_file()}

    provenance = prepare_catalogue(config, catalogue, old)

    assert provenance["population"]["selected_cyclones"] == 5
    assert provenance["population"]["too_short"] == 1
    assert provenance["population"]["tiers"] == {"1": 2, "2": 1, "3": 1, "9": 1}
    assert provenance["antimeridian"]["crossing_tracks"] == 1
    reuse = provenance["reuse"]
    assert reuse["reused"] == 1 and reuse["identical_track"] == 1
    assert reuse["not_reused_reasons"] == {"position_differs": 1}
    assert reuse["config_differences"] == []

    db = StateDB(config.db)
    states = {row["track_id"]: (row["state"], row["priority"], row["reused_from"], row["role"]) for row in db.rows()}
    db.close()
    assert states["101"] == ("COMPLETE", 1, "9001", "population")
    assert states["102"][0] == "PENDING" and states["102"][1] == 2
    assert states["103"][:2] == ("PENDING", 3)
    assert states["104"][:2] == ("DEFERRED", 9)
    assert states["105"][0] == "FAILED_FINAL"
    assert states["reusecheck-101"] == ("PENDING", 0, None, "reuse_check")

    copied = config.results_dir / "101_ERA5_track"
    assert (copied / "101_ERA5_track_results.csv").read_bytes() == (
        old / "lec_results" / "9001_ERA5_track" / "9001_ERA5_track_results.csv"
    ).read_bytes()
    assert not (copied / "periods.csv").exists()
    files = pd.read_csv(config.root / "reuse_files.csv", dtype=str)
    assert set(files["track_id"]) == {"101"} and files["sha256"].str.len().eq(64).all()
    # The old run root is never written.
    assert {p: p.read_bytes() for p in old.rglob("*") if p.is_file()} == old_files_before
    assert (config.tracks_dir / "track_reusecheck-101.txt").read_bytes() == (
        config.tracks_dir / "track_101.txt"
    ).read_bytes()


def test_reuse_refused_when_configuration_differs(tmp_path: Path):
    catalogue = make_catalogue(tmp_path / "catalogue")
    config = catalogue_config(tmp_path / "run")
    old = make_old_run(tmp_path / "old", catalogue, config)
    data = json.loads((old / "config.json").read_text())
    data["time_resolution_hours"] = 1
    (old / "config.json").write_text(json.dumps(data))
    provenance = prepare_catalogue(config, catalogue, old)
    assert provenance["reuse"]["reused"] == 0
    assert provenance["reuse"]["not_reused_reasons"]["configuration_differs"] == 1


def test_reuse_check_comparison(tmp_path: Path):
    times = pd.date_range("2000-01-01", periods=3, freq="3h")
    write_result(tmp_path / "1_ERA5_track", "1", times, value=2.0)
    write_result(tmp_path / "reusecheck-1_ERA5_track", "reusecheck-1", times, value=2.0)
    summary = summarise(compare_pair(tmp_path, "1", "reusecheck-1"), 1e-9)
    assert summary["passed"] and summary["max_abs_diff"] == 0
    other = tmp_path / "other"
    write_result(other / "1_ERA5_track", "1", times, value=2.0)
    write_result(other / "reusecheck-1_ERA5_track", "reusecheck-1", times, value=2.1)
    assert not summarise(compare_pair(other, "1", "reusecheck-1"), 1e-9)["passed"]
