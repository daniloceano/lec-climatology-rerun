"""CM-06 mandate 02: level sets, route ownership and the CDS queue test."""

import pandas as pd
import pytest

from scripts.lec_climatology_rerun import common, levels_queue_test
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
