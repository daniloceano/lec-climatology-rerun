"""CM-06 mandate 02: level sets, route ownership and the CDS queue test."""

import pandas as pd
import pytest

from scripts.lec_climatology_rerun import common, levels_queue_test, monitor, pipeline
from scripts.lec_climatology_rerun.common import LEVEL_SETS, RunConfig


def make_config(root, **extra):
    config = RunConfig(run_root=str(root), paper_repo=".", toolkit_source=".", toolkit_worktree=".",
                       **{"mode": "catalogue", **extra})
    config.save()
    return config


def write_era5(path, times, levels):
    import numpy as np
    import xarray as xr

    shape = (len(times), len(levels), 3, 3)
    xr.Dataset(
        {name: (("valid_time", "pressure_level", "latitude", "longitude"), np.ones(shape, "f4"))
         for name in "uvtwz"},
        coords={"valid_time": pd.DatetimeIndex(times), "pressure_level": [float(v) for v in levels],
                "latitude": [0., -1., -2.], "longitude": [0., 1., 2.]},
    ).to_netcdf(path)


def test_level_sets_are_opt_in(tmp_path):
    times = ["2000-01-01 00:00", "2000-01-01 03:00"]
    for name, levels in LEVEL_SETS.items():
        write_era5(tmp_path / f"{name}.nc", times, levels)
    assert common.validate_netcdf(tmp_path / "37.nc", times)["levels"] == "37"
    with pytest.raises(ValueError, match="pressure-level"):
        common.validate_netcdf(tmp_path / "13.nc", times)
    assert common.validate_netcdf(tmp_path / "13.nc", times, ("37", "13"))["levels"] == "13"
    with pytest.raises(ValueError, match="pressure-level"):
        common.validate_netcdf(tmp_path / "37.nc", times, ("13",))
    with pytest.raises(ValueError, match="article"):
        make_config(tmp_path, mode="article", cds_levels="13")
    assert set(LEVEL_SETS["13"]) < set(LEVEL_SETS["37"]) and len(LEVEL_SETS["13"]) == 13


def test_claim_is_exclusive(tmp_path):
    config = make_config(tmp_path)
    assert common.try_claim(config, "1", "arco")
    assert common.try_claim(config, "1", "arco")  # idempotent for its owner
    assert not common.try_claim(config, "1", "cds")
    assert common.claim_owner(config, "1") == "arco"
    common.release_claim(config, "1")
    assert common.try_claim(config, "1", "cds")
    assert [p.name for p in config.claims_dir.iterdir()] == ["1"]


def test_download_area_matches_the_historical_rule():
    lat, lon = pd.Series([-30.2, -80.4]), pd.Series([-50.1, 170.0])
    assert common.download_area(lat, lon) == (-15, -66, -90, 180)


def test_choose_pairs_uses_newest_comparable_pending():
    n = 40
    frame = pd.DataFrame({
        "track_id": [str(i) for i in range(n)],
        "start": pd.date_range("2020-01-01 03:00", periods=n, freq="D").astype(str),
        "end": pd.date_range("2020-01-02 00:00", periods=n, freq="D").astype(str),
        "download_envelope_degrees2": 1000,
    })
    pairs = levels_queue_test.choose_pairs(frame, set(frame.track_id) - {"39"}, 3)
    used = {i for pair in pairs for i in pair}
    assert used == {"38", "37", "36", "35", "34", "33"}


def test_queue_rule(tmp_path):
    rows = [{"status": "ok", "levels": k, "seconds": s} for k, s in (("13", 100), ("37", 199))]
    assert levels_queue_test.summarise(tmp_path, rows)["switch_to_13"] is False
    rows[1]["seconds"] = 200
    assert levels_queue_test.summarise(tmp_path, rows)["switch_to_13"] is True


def make_run(root, tracks):
    """Run root with one 2-step cyclone per (track_id, start)."""
    config = make_config(root)
    rows = []
    for track_id, start in tracks:
        times = pd.date_range(start, periods=2, freq="3h")
        pd.DataFrame({"time": times.strftime("%Y-%m-%d-%H%M"), "Lat": -40.0, "Lon": -50.0}).to_csv(
            config.tracks_dir / f"track_{track_id}.txt", sep=";", index=False)
        rows.append({"track_id": track_id, "n_timesteps": 2, "lifecycle_hours": 3, "start": str(start)})
    pd.DataFrame(rows).to_csv(config.manifest, index=False)
    db = common.StateDB(config.db)
    db.add_cyclones(rows, set())
    return config, db


def test_ready_files_are_taken_once_or_returned_to_the_cds(tmp_path):
    config, db = make_run(tmp_path, [("1", "2000-01-01"), ("2", "2000-01-02"), ("3", "2000-01-03")])
    for track_id, start in (("1", "2000-01-01"), ("2", "2000-01-09")):  # "2" has wrong times
        common.try_claim(config, track_id, "arco")
        write_era5(config.downloads_dir / f"{track_id}_ERA5.nc", pd.date_range(start, periods=2, freq="3h"),
                   LEVEL_SETS["37"])
        common.write_ready(config, track_id, {"source": "arco", "levels": "37"})
    assert pipeline.collect_ready(config, db) == 1
    states = {r["track_id"]: (r["state"], r["source"], r["levels"]) for r in db.rows()}
    assert states == {"1": ("DOWNLOADED", "arco", "37"), "2": ("PENDING", None, None), "3": ("PENDING", None, None)}
    assert common.claim_owner(config, "2") is None  # the CDS may take it now
    assert not (config.downloads_dir / "2_ERA5.nc").exists()
    assert pipeline.collect_ready(config, db) == 0
    # a late note for a cyclone that already moved on changes nothing
    db.transition("1", "COMPLETE")
    common.write_ready(config, "1", {"source": "cds", "levels": "13"})
    assert pipeline.collect_ready(config, db) == 0
    assert db.rows("track_id='1'")[0]["source"] == "arco"
    db.close()


def test_cds_takes_newest_first_and_skips_other_routes(tmp_path, monkeypatch):
    names = [("a", "1979-01-01"), ("b", "2000-01-01"), ("c", "2010-01-01"), ("d", "2020-01-01")]
    config, db = make_run(tmp_path, names)
    db.close()
    common.try_claim(config, "c", "arco")
    started = []

    def fake_download(cfg, track_id, key_value, key_id):
        started.append((track_id, key_id))
        (cfg.root / "STOP").write_text("x") if len(started) == 2 else None
        return 65

    import dataclasses
    config = dataclasses.replace(config, max_download_workers=1, initial_download_workers=1, poll_seconds=0)
    config.reserved_keys_file.write_text('["key-001"]')
    monkeypatch.setattr(pipeline, "provision_toolkit", lambda c: None)
    monkeypatch.setattr(pipeline, "load_keys", lambda p: ["x" * 40, "y" * 40])
    monkeypatch.setattr(pipeline, "_run_download", fake_download)
    monkeypatch.setattr(pipeline, "write_status", lambda c: None)
    config.production_gate.write_text("{}")
    assert pipeline.run(config, "production") == 0
    assert started == [("d", "key-002"), ("b", "key-002")]
    assert common.claim_owner(config, "d") == "cds"


def test_lost_arco_file_goes_to_the_cds(tmp_path):
    config, db = make_run(tmp_path, [("1", "2000-01-01")])
    common.try_claim(config, "1", "arco")
    db.transition("1", "COMPUTING")
    pipeline.recover(config, db)
    assert db.rows()[0]["state"] == "PENDING" and common.claim_owner(config, "1") is None
    db.close()


def test_retry_failures_keeps_a_valid_file_reachable(tmp_path, monkeypatch):
    config, db = make_run(tmp_path, [("1", "2000-01-01")])
    common.try_claim(config, "1", "cds-test")
    db.transition("1", "FAILED_FINAL", compute_attempts=3)
    monkeypatch.setattr("sys.argv", ["pipeline", "retry-failures", "--run-root", str(tmp_path)])
    assert pipeline.main() == 0
    row = db.rows()[0]
    assert (row["state"], row["compute_attempts"]) == ("FAILED_RETRYABLE", 0)  # not a PENDING row nobody may take
    pipeline.back_to_pending(config, db, "1")
    assert common.claim_owner(config, "1") is None
    db.close()


def test_projected_end_when_routes_meet():
    from datetime import datetime

    rows = [{"state": "PENDING", "genesis": str(t)} for t in pd.date_range("2000-01-01", periods=11, freq="D")]
    start = datetime(2000, 1, 1)
    # 8 times per day, 450 s per time: one hour of reading per day of record.
    assert monitor.routes_end(rows, start, 450, 0) == 10 * 3600
    assert monitor.routes_end(rows, start, 450, 1) == 5 * 3600


def test_monitor_shows_both_routes(tmp_path):
    config, db = make_run(tmp_path, [("1", "2000-01-01"), ("2", "2000-02-01")])
    db.init_keys(1)
    pipeline.prepare_routes(config, db)
    db.transition("1", "COMPLETE", completed_at=common.utc_now(), source="arco", compute_seconds=60.0)
    db.close()
    (config.root / "arco").mkdir()
    (config.root / "arco" / "progress.json").write_text(
        '{"last_time":"2000-01-01 03:00:00","times_done":2,"times_left":2,"seconds_per_time":5.5,'
        '"MB_s":50,"buffer_GB":1,"updated_at":"now"}')
    text = monitor.snapshot(config)
    assert "PROJECTED END, both routes" in text and "ARCO walk at 2000-01-01" in text
