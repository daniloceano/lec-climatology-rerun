#!/usr/bin/env python3
"""ERA5 route without the CDS queue: Google's public ARCO-ERA5 store (CM-06).

The store holds one Blosc chunk per variable and hour: 37 levels, global, 0.25
degrees. The walk goes forward in time and reads each 3-hourly time once, for
every cyclone alive then. Each cyclone gets the file the CDS route would write:
same area, grid, levels, names, units, dimension order and dtype.

A chunk is made of independently compressed blocks, listed in its header, so
only the blocks holding the latitudes needed at that time are requested (HTTP
ranges). The decoded values are those of the full chunk.

    run      walk the whole population; resumable; never writes the database
    extract  write the files of a few cyclones to a folder (equivalence check)
    layout   check the store (time axis, levels, grid, chunking) and stop

Files under ``<run root>/arco``: ``state.json`` (first time not fully written),
``times.jsonl`` (one provenance line per time: chunk ETags and bytes),
``progress.json``, ``STOP``. Partial fields are plain float32 arrays written at
fixed offsets, so repeating a time after a crash is harmless.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import struct
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

# One BLAS thread per process, set before numpy is imported (and inherited by
# the toolkit). Many processes run at once and OpenBLAS would open 64 threads in
# each, which exceeds the server's per-user task limit and crashes the import.
for _name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")

import numpy as np
import pandas as pd

sys.path.append(str(Path(__file__).resolve().parents[2]))

from scripts.lec_climatology_rerun.common import (
    PRESSURE_LEVELS, RunConfig, claim_owner, download_area, read_track_times,
    safe_error, try_claim, utc_now, validate_netcdf, write_ready,
)

STORE = "https://storage.googleapis.com/gcp-public-data-arco-era5/ar/full_37-1h-0p25deg-chunk-1.zarr-v3"
OWNER = "arco"
NLEV, NLAT, NLON = 37, 721, 1440
ROW_BYTES = NLON * 4
VARIABLES = {  # file name: (store name, units, long name, standard name)
    "u": ("u_component_of_wind", "m s**-1", "U component of wind", "eastward_wind"),
    "v": ("v_component_of_wind", "m s**-1", "V component of wind", "northward_wind"),
    "t": ("temperature", "K", "Temperature", "air_temperature"),
    "w": ("vertical_velocity", "Pa s**-1", "Vertical velocity", "lagrangian_tendency_of_air_pressure"),
    "z": ("geopotential", "m**2 s**-2", "Geopotential", "geopotential"),
}
EPOCH = pd.Timestamp("1900-01-01")
BUFFER_LIMIT_BYTES = 200e9
COMMIT_EVERY = 16  # times between fsync + state.json


# --- store -------------------------------------------------------------------

class StoreError(RuntimeError):
    pass


class Store:
    """Range reader with one persistent HTTPS connection per thread.

    ``http.client`` instead of ``requests``: with 64 connections it used 0.4
    CPU cores against 6 for the same bytes. Requests of ~1.5 MB run at about
    0.8 MB/s each, so the total rate comes from the number of connections.
    """

    def __init__(self, base: str = STORE, retries: int = 12):
        self.base, self.retries = base, retries
        self.host, _, path = base.removeprefix("https://").partition("/")
        self.path = "/" + path
        self._local = threading.local()
        self._lock = threading.Lock()
        self.bytes_read = 0
        self.retried = 0

    def _request(self, name: str, headers: dict[str, str]):
        import http.client

        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = self._local.connection = http.client.HTTPSConnection(self.host, timeout=60)
        connection.request("GET", f"{self.path}/{name}", headers=headers)
        reply = connection.getresponse()
        return reply.status, reply.read(), reply.getheader("ETag", "").strip('"')

    def _drop(self) -> None:
        connection = self._local.__dict__.pop("connection", None)
        if connection is not None:
            connection.close()

    def get(self, name: str, first: int | None = None, last: int | None = None) -> tuple[bytes, str]:
        """Bytes ``first..last`` (inclusive) of an object, and its ETag."""
        headers = {} if first is None else {"Range": f"bytes={first}-{last}"}
        error: object = None
        for attempt in range(self.retries):
            try:
                status, body, etag = self._request(name, headers)
                if status == 404:
                    raise StoreError(f"missing object {name}")
                if status != (200 if first is None else 206):
                    raise OSError(f"HTTP {status}")
                if first is not None and len(body) != last - first + 1:
                    raise OSError("short range reply")
                with self._lock:
                    self.bytes_read += len(body)
                return body, etag
            except StoreError:
                raise
            except Exception as exc:
                error = exc
                self._drop()
                with self._lock:
                    self.retried += 1
                time.sleep(min(300, 2 ** attempt))
        raise StoreError(f"{name}: {safe_error(error)}")


def time_index(when: pd.Timestamp) -> int:
    return int((when - EPOCH) // pd.Timedelta(hours=1))


class ChunkHeader:
    """Blosc-1 header: block offsets of one (1, 37, 721, 1440) float32 chunk."""

    SIZE = 16 + 4 * 1200  # generous: 294 blocks of 512 KiB in this store

    def __init__(self, raw: bytes):
        (self.version, self.versionlz, self.flags, self.typesize,
         self.nbytes, self.blocksize, self.cbytes) = struct.unpack("<BBBBIII", raw[:16])
        if self.nbytes != NLEV * NLAT * ROW_BYTES or self.flags & 0x2:
            raise StoreError("unexpected Blosc chunk (size or uncompressed copy)")
        self.nblocks = -(-self.nbytes // self.blocksize)
        if 16 + 4 * self.nblocks > len(raw):
            raise StoreError("Blosc header longer than expected")
        starts = np.frombuffer(raw, "<u4", self.nblocks, 16).astype("i8")
        self.bounds = np.append(starts, self.cbytes)
        # A multi-threaded writer may store blocks out of order. Such a chunk
        # is valid but cannot be cut by ranges: it is then read whole.
        self.ordered = bool(starts[0] == 16 + 4 * self.nblocks and (np.diff(self.bounds) > 0).all())

    def runs(self, row0: int, row1: int) -> list[tuple[int, int]]:
        """Block runs [b0, b1) covering latitude rows [row0, row1) of all levels."""
        merged: list[list[int]] = []
        for level in range(NLEV):
            first = (level * NLAT + row0) * ROW_BYTES // self.blocksize
            stop = -(-(level * NLAT + row1) * ROW_BYTES // self.blocksize)
            if merged and first <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], stop)
            else:
                merged.append([first, stop])
        # The last block is shorter than the others, and Blosc cannot decode it
        # as a buffer of its own: take the block before it too.
        return [(a - 1, b) if a == self.nblocks - 1 and a else (a, b) for a, b in merged]

    def decode(self, first: int, stop: int, payload: bytes) -> bytes:
        """Decompress blocks [first, stop) by wrapping them as a small Blosc buffer."""
        from numcodecs import blosc

        size = min(stop * self.blocksize, self.nbytes) - first * self.blocksize
        head = 16 + 4 * (stop - first)
        offsets = (self.bounds[first:stop] - self.bounds[first] + head).astype("<u4").tobytes()
        header = struct.pack("<BBBBIII", self.version, self.versionlz, self.flags, self.typesize,
                             size, self.blocksize, head + len(payload))
        out = blosc.decompress(header + offsets + payload)
        if len(out) != size:
            raise StoreError("Blosc block run decoded to a wrong size")
        return out


@dataclass
class TimeRead:
    """One time: rows [row0, row1) of the five variables, filled by range jobs."""

    when: pd.Timestamp
    row0: int
    row1: int
    data: dict[str, np.ndarray]
    jobs: list[Future] = field(default_factory=list)
    etags: dict[str, str] = field(default_factory=dict)
    nbytes: int = 0

    def wait(self) -> "TimeRead":
        for job in self.jobs:  # header jobs, then the range jobs they started
            for part in job.result():
                part.result()
        for name, array in self.data.items():
            if not np.isfinite(array).all():
                raise StoreError(f"missing values in {name} at {self.when}")
        return self


def submit_time(store: Store, headers: ThreadPoolExecutor, ranges: ThreadPoolExecutor,
                when: pd.Timestamp, row0: int, row1: int) -> TimeRead:
    read = TimeRead(when, row0, row1, {
        name: np.full((NLEV, row1 - row0, NLON), np.nan, "f4") for name in VARIABLES})
    lock = threading.Lock()

    def fetch(name: str, chunk: str, header: ChunkHeader, etag: str, b0: int, b1: int) -> None:
        if header.ordered:
            payload, tag = store.get(chunk, int(header.bounds[b0]), int(header.bounds[b1]) - 1)
        else:
            from numcodecs import blosc

            payload, tag = store.get(chunk)
        if tag != etag:
            raise StoreError(f"{chunk} changed while being read")
        start = b0 * header.blocksize
        raw = np.frombuffer(header.decode(b0, b1, payload) if header.ordered else blosc.decompress(payload), "u1")
        out = read.data[name]
        for level in range(NLEV):
            origin = (level * NLAT + row0) * ROW_BYTES
            a = max(origin, start)
            b = min(origin + (row1 - row0) * ROW_BYTES, start + raw.size)
            if a < b:
                out[level].reshape(-1).view("u1")[a - origin:b - origin] = raw[a - start:b - start]
        with lock:
            read.nbytes += len(payload)

    def open_chunk(name: str) -> list[Future]:
        chunk = f"{VARIABLES[name][0]}/{time_index(when)}.0.0.0"
        raw, etag = store.get(chunk, 0, ChunkHeader.SIZE - 1)
        header = ChunkHeader(raw)
        read.etags[name] = etag
        runs = header.runs(row0, row1) if header.ordered else [(0, header.nblocks)]
        return [ranges.submit(fetch, name, chunk, header, etag, b0, b1) for b0, b1 in runs]

    read.jobs = [headers.submit(open_chunk, name) for name in VARIABLES]
    return read


def check_layout(store: Store, when: list[pd.Timestamp]) -> dict:
    """Refuse a store whose axes or chunking are not the ones assumed here."""
    from numcodecs import blosc

    def axis(name: str, dtype: str, chunk: int = 0) -> np.ndarray:
        return np.frombuffer(blosc.decompress(store.get(f"{name}/{chunk}")[0]), dtype)

    levels = axis("level", "<i8")
    if [str(v) for v in levels] != PRESSURE_LEVELS:
        raise StoreError("unexpected level axis")
    if not (np.array_equal(axis("latitude", "<f4"), 90 - 0.25 * np.arange(NLAT))
            and np.array_equal(axis("longitude", "<f4"), 0.25 * np.arange(NLON))):
        raise StoreError("unexpected grid")
    meta = json.loads(store.get("time/.zarray")[0])
    units = json.loads(store.get("time/.zattrs")[0])["units"]
    if not units.startswith("hours since 1900-01-01"):
        raise StoreError(f"unexpected time units: {units}")
    size = meta["chunks"][0]
    for stamp in when:
        index = time_index(stamp)
        if axis("time", "<i8", index // size)[index % size] != index:
            raise StoreError("time axis is not one step per hour since 1900")
    for name, *_ in VARIABLES.values():
        info = json.loads(store.get(f"{name}/.zarray")[0])
        if info["chunks"] != [1, NLEV, NLAT, NLON] or info["dtype"] != "<f4" or info["filters"]:
            raise StoreError(f"unexpected chunking of {name}")
    return {"store": store.base, "attrs": json.loads(store.get(".zattrs")[0]), "n_times": meta["shape"][0]}


# --- cyclones ----------------------------------------------------------------

@dataclass(frozen=True)
class Cyclone:
    track_id: str
    times: tuple[pd.Timestamp, ...]
    area: tuple[int, int, int, int]  # north, west, south, east

    @property
    def rows(self) -> tuple[int, int]:
        north, _, south, _ = self.area
        return (90 - north) * 4, (90 - south) * 4 + 1

    @property
    def lons(self) -> np.ndarray:
        _, west, _, east = self.area
        n = min((east - west) * 4 + 1, NLON)
        return west + 0.25 * np.arange(n)

    @property
    def shape(self) -> tuple[int, int, int, int, int]:
        row0, row1 = self.rows
        return len(VARIABLES), len(self.times), NLEV, row1 - row0, len(self.lons)

    @property
    def nbytes(self) -> int:
        return int(np.prod(self.shape)) * 4


def load_cyclone(tracks_dir: Path, track_id: str) -> Cyclone:
    path = tracks_dir / f"track_{track_id}.txt"
    track = pd.read_csv(path, sep=";")
    return Cyclone(track_id, tuple(pd.to_datetime(read_track_times(path))),
                   download_area(track["Lat"], track["Lon"]))


def write_step(partial: Path, cyclone: Cyclone, step: int, read: TimeRead) -> None:
    """Write one time at its fixed offset (levels 1000 to 1 hPa, as the CDS)."""
    row0, row1 = cyclone.rows
    columns = np.round((cyclone.lons % 360) * 4).astype(int) % NLON
    _, nt, nlev, ny, nx = cyclone.shape
    size = nlev * ny * nx * 4
    fd = os.open(partial, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        for index, name in enumerate(VARIABLES):
            block = read.data[name][::-1, row0 - read.row0:row1 - read.row0]
            view = memoryview(np.take(block, columns, axis=2).tobytes())
            offset = (index * nt + step) * size
            while view:
                done = os.pwrite(fd, view, offset)
                view, offset = view[done:], offset + done
    finally:
        os.close(fd)


def write_netcdf(partial: Path, cyclone: Cyclone, output: Path) -> dict:
    """Turn the partial array into the CDS-like NetCDF, check it, and rename it."""
    import xarray as xr

    if partial.stat().st_size != cyclone.nbytes:
        raise ValueError("partial file has a wrong size")
    data = np.memmap(partial, "<f4", "r", shape=cyclone.shape)
    row0, row1 = cyclone.rows
    dims = ("valid_time", "pressure_level", "latitude", "longitude")
    dataset = xr.Dataset(
        {name: (dims, data[i], {"units": units, "long_name": long_name, "standard_name": standard})
         for i, (name, (_, units, long_name, standard)) in enumerate(VARIABLES.items())},
        coords={
            "valid_time": ("valid_time", pd.DatetimeIndex(cyclone.times).astype("datetime64[ns]")),
            "pressure_level": ("pressure_level", np.array([float(v) for v in PRESSURE_LEVELS[::-1]]),
                               {"units": "hPa", "positive": "down", "standard_name": "air_pressure"}),
            "latitude": ("latitude", 90 - 0.25 * np.arange(row0, row1),
                         {"units": "degrees_north", "standard_name": "latitude"}),
            "longitude": ("longitude", cyclone.lons, {"units": "degrees_east", "standard_name": "longitude"}),
        },
        attrs={"Conventions": "CF-1.7", "institution": "European Centre for Medium-Range Weather Forecasts",
               "source": f"ARCO-ERA5, {STORE}"},
    )
    part = output.with_suffix(".nc.part")
    part.unlink(missing_ok=True)
    dataset.to_netcdf(part, encoding={name: {"dtype": "f4", "_FillValue": np.float32(np.nan)} for name in VARIABLES})
    info = validate_netcdf(part, [str(t) for t in cyclone.times])
    part.replace(output)
    return info


# --- walk --------------------------------------------------------------------

@dataclass
class Step:
    when: pd.Timestamp
    members: list[tuple[Cyclone, int]]


def plan_steps(cyclones: list[Cyclone]) -> list[Step]:
    by_time: dict[pd.Timestamp, list[tuple[Cyclone, int]]] = {}
    for cyclone in cyclones:
        for index, when in enumerate(cyclone.times):
            by_time.setdefault(when, []).append((cyclone, index))
    return [Step(when, by_time[when]) for when in sorted(by_time)]


class Walk:
    """Reads the steps in order, a few ahead; writes and finishes in order.

    ``accept`` is asked once, at a cyclone's first time, whether it is ours.
    ``finished`` receives each cyclone after its last time has been written.
    """

    def __init__(self, store: Store, partial_dir: Path, connections: int, ahead: int, accept, finished,
                 owned: set[str] | None = None):
        self.store, self.partial_dir, self.ahead = store, partial_dir, ahead
        self.accept, self.finished = accept, finished
        self.ours: set[str] = set(owned or ())
        self.headers = ThreadPoolExecutor(max(2, 5 * min(ahead, 2)))
        self.ranges = ThreadPoolExecutor(connections)
        partial_dir.mkdir(parents=True, exist_ok=True)

    def partial(self, track_id: str) -> Path:
        return self.partial_dir / f"{track_id}.f4"

    def run(self, steps: list[Step], on_step=lambda *a: None, stopped=lambda: False,
            pause=lambda: None) -> bool:
        """Return True when every step is done, False when stopped earlier."""
        queue: deque[tuple[TimeRead, list[tuple[Cyclone, int]]]] = deque()
        source = iter(steps)
        exhausted = False
        while True:
            while not exhausted and len(queue) < self.ahead and not stopped():
                step = next(source, None)
                if step is None:
                    exhausted = True
                    break
                pause()
                for cyclone, index in step.members:
                    if index == 0 and cyclone.track_id not in self.ours and self.accept(cyclone):
                        self.ours.add(cyclone.track_id)
                members = [m for m in step.members if m[0].track_id in self.ours]
                if members:
                    row0 = min(c.rows[0] for c, _ in members)
                    row1 = max(c.rows[1] for c, _ in members)
                    queue.append((submit_time(self.store, self.headers, self.ranges, step.when, row0, row1), members))
            if not queue:
                return exhausted
            read, members = queue.popleft()
            read.wait()
            for cyclone, index in members:
                write_step(self.partial(cyclone.track_id), cyclone, index, read)
            on_step(read, members)
            for cyclone, index in members:
                if index == len(cyclone.times) - 1:
                    self.finished(cyclone)

    def close(self) -> None:
        self.headers.shutdown(cancel_futures=True)
        self.ranges.shutdown(cancel_futures=True)


def finish_file(partial: str, cyclone: Cyclone, output: str) -> dict:
    info = write_netcdf(Path(partial), cyclone, Path(output))
    Path(partial).unlink()
    return info


# --- commands ----------------------------------------------------------------

def atomic_json(path: Path, payload: dict) -> None:
    temp = path.with_suffix(".part")
    with temp.open("w") as stream:
        stream.write(json.dumps(payload, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def database_states(config: RunConfig) -> dict[str, str]:
    connection = sqlite3.connect(f"file:{config.db}?mode=ro", uri=True, timeout=60)
    try:
        return dict(connection.execute("SELECT track_id,state FROM cyclones WHERE role='population'"))
    finally:
        connection.close()


def buffered_bytes(config: RunConfig, partial_dir: Path) -> int:
    """Partial arrays plus finished ARCO files the scheduler has not used up."""
    total = 0
    for path in partial_dir.glob("*.f4"):
        try:
            total += path.stat().st_blocks * 512
        except FileNotFoundError:
            pass
    for path in config.downloads_dir.glob("*_ERA5.nc*"):
        try:
            if claim_owner(config, path.name.split("_ERA5")[0]) == OWNER:
                total += path.stat().st_size
        except FileNotFoundError:
            pass
    return total


def run(config: RunConfig, connections: int, ahead: int, limit_times: int | None = None) -> int:
    folder = config.root / "arco"
    folder.mkdir(exist_ok=True)
    stop_file, state_file = folder / "STOP", folder / "state.json"
    stop_file.unlink(missing_ok=True)
    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())

    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    resume = pd.Timestamp(state["next_time"]) if state else None
    # Notes first, states second: a note taken in between shows as DOWNLOADED.
    ready = {p.stem for p in config.ready_dir.glob("*.json")} if config.ready_dir.exists() else set()
    states = database_states(config)
    mine = {p.name for p in config.claims_dir.iterdir() if claim_owner(config, p.name) == OWNER} \
        if config.claims_dir.exists() else set()
    wanted = [t for t, s in states.items() if s == "PENDING" and t not in ready]
    with ProcessPoolExecutor(8) as pool:
        cyclones = list(pool.map(load_cyclone, [config.tracks_dir] * len(wanted), wanted, chunksize=200))
    # A walk never goes back: after a restart only our own open cyclones may
    # have started before the resume point.
    if resume is not None:
        cyclones = [c for c in cyclones if c.times[0] >= resume or c.track_id in mine]
    # Finished walking but not packed (stopped in between): pack first.
    unpacked = [c for c in cyclones if resume is not None and c.times[-1] < resume]
    done = {c.track_id for c in unpacked}
    steps = [s for s in plan_steps([c for c in cyclones if c.track_id not in done])
             if resume is None or s.when >= resume]
    if limit_times:
        steps = steps[:limit_times]
    if not steps and not unpacked:
        print("nothing to extract")
        return 0
    store = Store()
    if steps:
        layout = check_layout(store, [steps[0].when, steps[-1].when])
        atomic_json(folder / "store.json", {**layout, "checked_at": utc_now()})
    partial_dir = config.downloads_dir / "arco_partial"
    packer = ProcessPoolExecutor(4)
    packing: dict[Future, Cyclone] = {}
    failures: list[str] = []
    began = time.time()
    counters = {"times": 0, "cyclones": 0}
    dirty: set[Path] = set()

    def accept(cyclone: Cyclone) -> bool:
        return try_claim(config, cyclone.track_id, OWNER)

    def finished(cyclone: Cyclone) -> None:
        output = config.downloads_dir / f"{cyclone.track_id}_ERA5.nc"
        packing[packer.submit(finish_file, str(walk.partial(cyclone.track_id)), cyclone, str(output))] = cyclone

    def collect(wait: bool = False) -> None:
        for future in list(packing):
            if wait or future.done():
                cyclone = packing.pop(future)
                try:
                    info = future.result()
                except Exception as exc:
                    # Keep the partial for inspection; the claim stays ours, so
                    # a restart packs it again and no other route takes it.
                    failures.append(cyclone.track_id)
                    print(utc_now(), "PACK_FAILED", cyclone.track_id, safe_error(exc), flush=True)
                    continue
                counters["cyclones"] += 1
                write_ready(config, cyclone.track_id, ready_note(cyclone, info, "arco/times.jsonl"))

    def commit(next_time: pd.Timestamp) -> None:
        for path in dirty:
            try:
                fd = os.open(path, os.O_RDONLY)
            except FileNotFoundError:  # already packed
                continue
            os.fsync(fd)
            os.close(fd)
        dirty.clear()
        atomic_json(state_file, {"next_time": str(next_time), "updated_at": utc_now()})

    def on_step(read: TimeRead, members) -> None:
        counters["times"] += 1
        dirty.update(walk.partial(c.track_id) for c, _ in members)
        with (folder / "times.jsonl").open("a") as stream:
            stream.write(json.dumps({"time": str(read.when), "read_at": utc_now(), "etags": read.etags,
                                     "bytes": read.nbytes, "rows": [read.row0, read.row1],
                                     "cyclones": len(members)}) + "\n")
        collect()
        if counters["times"] % COMMIT_EVERY == 0:
            commit(read.when + pd.Timedelta(hours=3))
            elapsed = time.time() - began
            payload = {"last_time": str(read.when), "times_done": counters["times"], "times_left":
                       len(steps) - counters["times"], "MB_s": round(store.bytes_read / elapsed / 1e6, 1),
                       "seconds_per_time": round(elapsed / counters["times"], 2),
                       "cyclones_ready": counters["cyclones"], "packing": len(packing), "failures": failures,
                       "buffer_GB": round(buffered_bytes(config, partial_dir) / 1e9, 1),
                       "connections": connections, "retried_requests": store.retried, "updated_at": utc_now()}
            atomic_json(folder / "progress.json", payload)
            print("progress", json.dumps(payload), flush=True)
        last[0] = read.when

    def pause() -> None:
        while (counters["times"] % COMMIT_EVERY == 0 and not stopped()
               and buffered_bytes(config, partial_dir) > BUFFER_LIMIT_BYTES):
            print(utc_now(), "buffer full, waiting for the compute stage", flush=True)
            collect()
            time.sleep(60)

    def stopped() -> bool:
        return stopping.is_set() or stop_file.exists()

    last: list[pd.Timestamp | None] = [None]
    walk = Walk(store, partial_dir, connections, ahead, accept, finished, owned=mine)
    try:
        for cyclone in unpacked:
            finished(cyclone)
        complete = walk.run(steps, on_step, stopped, pause)
        collect(wait=True)
        if last[0] is not None:
            commit(last[0] + pd.Timedelta(hours=3))
        print(utc_now(), "walk complete" if complete else "stopped", counters, "failures", failures, flush=True)
        return 1 if failures else 0
    finally:
        walk.close()
        packer.shutdown()


def ready_note(cyclone: Cyclone, info: dict, chunks: str) -> dict:
    return {"source": OWNER, "levels": "37", "bytes": info["bytes"], "n_times": info["n_times"],
            "store": STORE, "first_time": str(cyclone.times[0]), "last_time": str(cyclone.times[-1]),
            "chunks": chunks, "ready_at": utc_now()}


def extract(config: RunConfig, ids: list[str], output: Path, connections: int, ahead: int,
            hand_over: bool = False) -> int:
    """Write the files of a few cyclones.

    With ``hand_over`` they are claimed first and given to the scheduler, as
    in ``run``; otherwise the run does not see them.
    """
    output.mkdir(parents=True, exist_ok=True)
    if hand_over:
        taken = [t for t in ids if not try_claim(config, t, OWNER)]
        if taken:
            raise RuntimeError(f"claimed by another route: {taken}")
    cyclones = [load_cyclone(config.tracks_dir, track_id) for track_id in ids]
    steps = plan_steps(cyclones)
    store = Store()
    check_layout(store, [steps[0].when, steps[-1].when])
    began, count = time.time(), [0]

    log = config.root / "arco" / "times_extract.jsonl"
    log.parent.mkdir(exist_ok=True)

    def on_step(read, members):
        count[0] += 1
        with log.open("a") as stream:
            stream.write(json.dumps({"time": str(read.when), "read_at": utc_now(), "etags": read.etags,
                                     "bytes": read.nbytes, "rows": [read.row0, read.row1],
                                     "ids": [c.track_id for c, _ in members]}) + "\n")
        if count[0] % 10 == 0:
            elapsed = time.time() - began
            print(f"{count[0]}/{len(steps)} times, {elapsed / count[0]:.2f} s/time, "
                  f"{store.bytes_read / elapsed / 1e6:.1f} MB/s, {read.nbytes / 1e6:.0f} MB, "
                  f"rows {read.row1 - read.row0}", flush=True)

    def finished(cyclone: Cyclone) -> None:
        info = finish_file(str(walk.partial(cyclone.track_id)), cyclone, str(output / f"{cyclone.track_id}_ERA5.nc"))
        if hand_over:
            write_ready(config, cyclone.track_id, ready_note(cyclone, info, "arco/times_extract.jsonl"))
        print(cyclone.track_id, info, flush=True)

    walk = Walk(store, output / "arco_partial_extract", connections, ahead, lambda c: True, finished)
    try:
        walk.run(steps, on_step)
    finally:
        walk.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["run", "extract", "layout", "stop"])
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--connections", type=int, default=64)
    parser.add_argument("--ahead", type=int, default=4, help="times read ahead")
    parser.add_argument("--limit-times", type=int)
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--hand-over", action="store_true", help="extract: claim the cyclones and give them to the run")
    args = parser.parse_args()
    config = RunConfig.load(args.run_root)
    if args.command == "layout":
        print(json.dumps(check_layout(Store(), [pd.Timestamp("1979-01-01"), pd.Timestamp("2021-01-07")]), indent=1))
        return 0
    if args.command == "stop":
        (config.root / "arco" / "STOP").write_text(utc_now() + "\n")
        return 0
    if args.command == "extract":
        if args.hand_over == (args.output is not None):
            parser.error("extract needs either --output or --hand-over")
        return extract(config, args.ids, args.output or config.downloads_dir, args.connections, args.ahead,
                       args.hand_over)
    return run(config, args.connections, args.ahead, args.limit_times)


if __name__ == "__main__":
    raise SystemExit(main())
