"""CM-06 mandate 02: ARCO-ERA5 extractor, on a small fake store (no network)."""

import hashlib
import json

import numpy as np
import pandas as pd
import pytest
import xarray as xr

blosc = pytest.importorskip("numcodecs").blosc

from scripts.lec_climatology_rerun import arco_extract as arco
from scripts.lec_climatology_rerun import common
from scripts.lec_climatology_rerun.common import RunConfig, StateDB

T0 = pd.Timestamp("1979-01-01")


def field(name, when):
    """Smooth and different for every variable, time, level, row and column."""
    seed = list(arco.VARIABLES).index(name) + 10 * arco.time_index(when)
    lev, lat, lon = np.ogrid[:arco.NLEV, :arco.NLAT, :arco.NLON]
    return (seed % 9973 + lev * 3.0 + lat * 0.01 + lon * 1e-4).astype("<f4")


class FakeStore(arco.Store):
    cache: dict = {}

    def get(self, name, first=None, last=None):
        if name not in self.cache:
            store_name, chunk = name.split("/")
            key = next(k for k, v in arco.VARIABLES.items() if v[0] == store_name)
            when = arco.EPOCH + pd.Timedelta(hours=int(chunk.split(".")[0]))
            self.cache[name] = blosc.compress(field(key, when).tobytes(), b"lz4", 5, 1, 524288)
        body = self.cache[name]
        etag = hashlib.md5(body).hexdigest()
        if first is not None:
            body = body[first:last + 1]
        self.bytes_read += len(body)
        return body, etag


# numcodecs infers the item size from the buffer; compress float32, not bytes.
_compress = blosc.compress
blosc_compress = lambda raw, *a: _compress(np.frombuffer(raw, "<f4"), *a)


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    monkeypatch.setattr(blosc, "compress", blosc_compress)
    monkeypatch.setattr(blosc, "use_threads", False)  # blocks in order, as in the store
    monkeypatch.setattr(arco, "Store", FakeStore)
    monkeypatch.setattr(arco, "check_layout", lambda store, when: {"store": "fake"})


@pytest.fixture
def config(tmp_path):
    config = RunConfig(run_root=str(tmp_path), paper_repo=".", toolkit_source=".", toolkit_worktree=".",
                       mode="catalogue")
    config.save()
    tracks = {  # id: (first step, n steps, lat, lon)
        "19790001": (0, 3, -40.2, -50.3),
        "19790002": (1, 2, -80.0, 160.4),   # box reaches the pole and 180 E
        "19790003": (2, 3, -35.0, -5.0),    # crosses the Greenwich meridian
    }
    for track_id, (first, n, lat, lon) in tracks.items():
        times = pd.date_range(T0 + pd.Timedelta(hours=3 * first), periods=n, freq="3h")
        pd.DataFrame({"time": times.strftime("%Y-%m-%d-%H%M"), "Lat": lat, "Lon": lon}).to_csv(
            config.tracks_dir / f"track_{track_id}.txt", sep=";", index=False)
    db = StateDB(config.db)
    db.add_cyclones([{"track_id": t, "n_timesteps": v[1], "lifecycle_hours": 3 * v[1]}
                     for t, v in tracks.items()], set())
    db.close()
    return config


def check_file(config, track_id, path=None):
    cyclone = arco.load_cyclone(config.tracks_dir, track_id)
    north, west, south, east = cyclone.area
    with xr.open_dataset(path or config.downloads_dir / f"{track_id}_ERA5.nc") as ds:
        assert ds["t"].dims == ("valid_time", "pressure_level", "latitude", "longitude")
        assert ds["t"].dtype == "float32"
        assert (ds.latitude.values[0], ds.latitude.values[-1]) == (north, south)
        assert (ds.longitude.values[0], ds.longitude.values[-1]) == (west, east)
        assert (ds.pressure_level.values[0], ds.pressure_level.values[-1]) == (1000, 1)
        rows = ((90 - ds.latitude.values) * 4).astype(int)
        cols = ((ds.longitude.values % 360) * 4).astype(int)
        for i, when in enumerate(cyclone.times):
            for name in arco.VARIABLES:
                full = field(name, when)[::-1]
                np.testing.assert_array_equal(ds[name].values[i], full[:, rows][:, :, cols])


def test_ranged_read_equals_full_chunk():
    from concurrent.futures import ThreadPoolExecutor

    store = arco.Store()
    with ThreadPoolExecutor(5) as a, ThreadPoolExecutor(8) as b:
        for row0, row1 in ((0, 1), (300, 480), (660, 721), (720, 721), (0, 721)):
            read = arco.submit_time(store, a, b, T0, row0, row1).wait()
            for name in arco.VARIABLES:
                np.testing.assert_array_equal(read.data[name], field(name, T0)[:, row0:row1])


def test_run_writes_cds_like_files_and_hands_over(config):
    assert common.try_claim(config, "19790002", "cds")  # already taken by the CDS route
    assert arco.run(config, 8, 2) == 0
    for track_id in ("19790001", "19790003"):
        check_file(config, track_id)
        ready = json.loads((config.ready_dir / f"{track_id}.json").read_text())
        assert (ready["source"], ready["levels"]) == ("arco", "37")
        assert common.claim_owner(config, track_id) == "arco"
    assert not (config.downloads_dir / "19790002_ERA5.nc").exists()
    assert not list((config.downloads_dir / "arco_partial").iterdir())
    lines = [json.loads(v) for v in (config.root / "arco" / "times.jsonl").read_text().splitlines()]
    assert len(lines) == 5 and set(lines[0]["etags"]) == set(arco.VARIABLES)


def test_resume_after_partial_walk(config):
    assert arco.run(config, 8, 1, limit_times=2) == 0  # stops inside all three cyclones
    assert not list(config.ready_dir.glob("*.json")) if config.ready_dir.exists() else True
    assert arco.run(config, 8, 2) == 0
    for track_id in ("19790001", "19790002", "19790003"):
        check_file(config, track_id)
    times = [json.loads(v)["time"] for v in (config.root / "arco" / "times.jsonl").read_text().splitlines()]
    assert len(times) == len(set(times)) == 5
    assert arco.run(config, 8, 2) == 0  # nothing left


def test_extract_with_and_without_hand_over(config, tmp_path):
    arco.extract(config, ["19790001"], tmp_path / "check", 8, 2)
    check_file(config, "19790001", tmp_path / "check" / "19790001_ERA5.nc")
    assert not config.ready_dir.exists() and common.claim_owner(config, "19790001") is None
    arco.extract(config, ["19790001"], config.downloads_dir, 8, 2, hand_over=True)
    check_file(config, "19790001")
    assert json.loads((config.ready_dir / "19790001.json").read_text())["source"] == "arco"
    common.try_claim(config, "19790003", "cds")
    with pytest.raises(RuntimeError, match="another route"):
        arco.extract(config, ["19790003"], config.downloads_dir, 8, 2, hand_over=True)


def test_chunk_with_unordered_blocks_is_read_whole(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(arco.ChunkHeader, "runs", None)  # must not be used
    original = arco.ChunkHeader.__init__

    def unordered(self, raw):
        original(self, raw)
        assert self.ordered
        self.ordered = False

    monkeypatch.setattr(arco.ChunkHeader, "__init__", unordered)
    with ThreadPoolExecutor(5) as a, ThreadPoolExecutor(8) as b:
        read = arco.submit_time(arco.Store(), a, b, T0, 300, 480).wait()
    np.testing.assert_array_equal(read.data["w"], field("w", T0)[:, 300:480])


def test_changed_chunk_is_refused(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    store = arco.Store()
    original = store.get
    monkeypatch.setattr(store, "get", lambda name, a=None, b=None: (
        original(name, a, b)[0], "first" if a == 0 else "second"))
    with ThreadPoolExecutor(5) as a, ThreadPoolExecutor(8) as b:
        with pytest.raises(arco.StoreError, match="changed"):
            arco.submit_time(store, a, b, T0, 300, 400).wait()
