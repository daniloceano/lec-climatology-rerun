#!/usr/bin/env python3
"""CDS queue test: 13 against 37 pressure levels (CM-06 mandate 02, step 1b).

Downloads two groups of comparable pending cyclones at the same time, each
cyclone on its own key, with the ordinary download worker; only the level list
differs. The files are normal results: each is claimed first and then handed to
the scheduler through ``ready/``. The database is only read here.

    start    choose the pairs, download, write levels_test/summary.json
    report   add queue wait and run time of every job, from the CDS job list
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[2]))

from scripts.lec_climatology_rerun.common import (
    CDS_URL, RunConfig, isolated_cds_home, load_keys, read_track_times,
    release_claim, try_claim, utc_now, validate_netcdf, write_ready,
)

OWNER = "cds-test"
DISABLED = {"licence_required", "authentication_failed"}


def choose_pairs(manifest, pending: set[str], n_pairs: int, days: int = 2):
    """Newest pending cyclones with ``days`` calendar days, paired by box area."""
    import pandas as pd

    frame = manifest[manifest["track_id"].isin(pending)].copy()
    start, end = pd.to_datetime(frame["start"]), pd.to_datetime(frame["end"])
    frame = frame[(end.dt.normalize() - start.dt.normalize()).dt.days + 1 == days]
    area = frame["download_envelope_degrees2"]
    frame = frame[area.between(area.quantile(0.25), area.quantile(0.75))]
    frame = frame.sort_values("start", ascending=False).head(2 * n_pairs)
    if len(frame) < 2 * n_pairs:
        raise RuntimeError("not enough comparable pending cyclones")
    ids = frame.sort_values("download_envelope_degrees2")["track_id"].tolist()
    return list(zip(ids[::2], ids[1::2]))


def database(config: RunConfig) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{config.db}?mode=ro", uri=True, timeout=60)
    connection.row_factory = sqlite3.Row
    return connection


def start(config: RunConfig, n_pairs: int) -> int:
    import pandas as pd

    folder = config.root / "levels_test"
    folder.mkdir(exist_ok=True)
    plan_file = folder / "plan.json"
    if plan_file.exists():
        plan = json.loads(plan_file.read_text())
    else:
        with database(config) as db:
            pending = {r[0] for r in db.execute("SELECT track_id FROM cyclones WHERE state='PENDING'")}
            busy = {r[0] for r in db.execute(
                "SELECT key_id FROM cyclones WHERE state IN ('DOWNLOADING','DOWNLOAD_QUEUED')")}
            free = [r["key_id"] for r in db.execute("SELECT * FROM key_health ORDER BY key_id")
                    if r["last_status"] not in DISABLED and r["key_id"] not in busy]
        if len(free) < 2 * n_pairs:
            raise RuntimeError(f"only {len(free)} free authorized keys")
        manifest = pd.read_csv(config.manifest, dtype={"track_id": str})
        rng = random.Random(20261222)
        rng.shuffle(free)
        plan = []
        for pair in choose_pairs(manifest, pending, n_pairs):
            for track_id, levels in zip(pair, rng.sample(["13", "37"], 2)):
                plan.append({"track_id": track_id, "levels": levels, "key_id": free.pop()})
        plan_file.write_text(json.dumps(plan, indent=1) + "\n")
    config.reserved_keys_file.write_text(json.dumps([item["key_id"] for item in plan]) + "\n")
    keys = load_keys(Path(config.keys_file))

    def one(item: dict) -> dict:
        track_id = item["track_id"]
        done = folder / f"{track_id}.json"
        if done.exists():
            return json.loads(done.read_text())
        if not try_claim(config, track_id, OWNER):
            return {**item, "status": "claimed elsewhere"}
        started, started_at, rc = time.time(), utc_now(), 75
        log = config.logs_dir / f"{track_id}_download.launcher.log"
        for attempt in range(4):
            with isolated_cds_home(config, keys[int(item["key_id"][4:]) - 1], item["key_id"]) as home, log.open("a") as out:
                rc = subprocess.run(
                    [sys.executable, "-m", "scripts.lec_climatology_rerun.worker", "download",
                     "--run-root", config.run_root, "--track-id", track_id, "--levels", item["levels"]],
                    cwd=config.paper_repo, env={**os.environ, "HOME": str(home)},
                    stdout=out, stderr=subprocess.STDOUT).returncode
            if rc != 75:
                break
            time.sleep(60 * (attempt + 1))
        result = {**item, "status": "ok" if rc == 0 else f"exit {rc}", "attempts": attempt + 1,
                  "started_at": started_at, "seconds": round(time.time() - started, 1)}
        if rc == 0:
            info = validate_netcdf(config.downloads_dir / f"{track_id}_ERA5.nc",
                                   read_track_times(config.tracks_dir / f"track_{track_id}.txt"), (item["levels"],))
            result["bytes"] = info["bytes"]
            write_ready(config, track_id, {"source": "cds", **result})
        else:
            release_claim(config, track_id)
        done.write_text(json.dumps(result) + "\n")
        print(utc_now(), json.dumps(result), flush=True)
        return result

    with ThreadPoolExecutor(len(plan)) as pool:
        results = list(pool.map(one, plan))
    config.reserved_keys_file.unlink(missing_ok=True)
    print(json.dumps(summarise(folder, results), indent=1))
    return 0


def summarise(folder: Path, results: list[dict]) -> dict:
    ok = [r for r in results if r.get("status") == "ok"]
    summary: dict = {"n_ok": {k: sum(r["levels"] == k for r in ok) for k in ("13", "37")}}
    if all(summary["n_ok"].values()):
        medians = {k: statistics.median(r["seconds"] for r in ok if r["levels"] == k) for k in ("13", "37")}
        summary |= {"median_seconds": medians, "speedup_13": medians["37"] / medians["13"],
                    "switch_to_13": medians["37"] >= 2 * medians["13"]}
    (folder / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    return summary


def report(config: RunConfig) -> int:
    """Queue wait and run time per job. Prints counts and times, never a key."""
    import requests

    folder = config.root / "levels_test"
    plan = json.loads((folder / "plan.json").read_text())
    keys = load_keys(Path(config.keys_file))
    since = datetime.fromtimestamp((folder / "plan.json").stat().st_mtime).astimezone()

    def parse(value: str) -> datetime:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)  # the CDS reports UTC

    def jobs(item: dict) -> list[dict]:
        reply = requests.get(f"{CDS_URL}/retrieve/v1/jobs", params={"limit": 20, "sortby": "-created"},
                             headers={"PRIVATE-TOKEN": keys[int(item["key_id"][4:]) - 1]}, timeout=(10, 60))
        reply.raise_for_status()
        rows = []
        for job in reply.json().get("jobs", []):
            if parse(job["created"]) < since:
                continue
            row = {**item, "status": job["status"], "created": job["created"][:19]}
            if job.get("started"):
                row["queue_s"] = round((parse(job["started"]) - parse(job["created"])).total_seconds())
                if job.get("finished"):
                    row["run_s"] = round((parse(job["finished"]) - parse(job["started"])).total_seconds())
            rows.append(row)
        return rows

    with ThreadPoolExecutor(10) as pool:
        rows = [row for part in pool.map(jobs, plan) for row in part]
    (folder / "jobs.json").write_text(json.dumps(rows, indent=1) + "\n")
    for levels in ("13", "37"):
        mine = [r for r in rows if r["levels"] == levels]
        print(f"{levels} levels: {len(mine)} jobs, started {sum('queue_s' in r for r in mine)}")
        for name in ("queue_s", "run_s"):
            values = sorted(r[name] for r in mine if name in r)
            if values:
                print(f"  {name}: median {statistics.median(values)} min {values[0]} max {values[-1]}")
    for done in sorted(folder.glob("[0-9]*.json")):
        print(done.read_text().strip())
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["start", "report"])
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=10)
    args = parser.parse_args()
    config = RunConfig.load(args.run_root)
    return start(config, args.pairs) if args.command == "start" else report(config)


if __name__ == "__main__":
    raise SystemExit(main())
