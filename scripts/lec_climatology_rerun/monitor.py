#!/usr/bin/env python3
"""Independent progress monitor with active-runtime ETA."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Allow running this file directly, not only as `python -m`.
sys.path.append(str(Path(__file__).resolve().parents[2]))

from scripts.lec_climatology_rerun.common import RunConfig


def duration(seconds: float | None, *, active: bool = True) -> str:
    if seconds is None or not math.isfinite(seconds):
        return "n/a"
    if seconds >= 86400:
        qualifier = " active server-days" if active else " days"
        return f"{seconds / 86400:.1f}{qualifier}"
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    if seconds >= 60:
        return f"{seconds / 60:.1f} min"
    return f"{seconds:.0f} s"


def progress_records(config: RunConfig, stage: str) -> list[dict]:
    records = []
    for path in config.progress_dir.glob(f"{stage}_*.json"):
        try:
            value = json.loads(path.read_text())
            value["track_id"] = path.stem.replace(f"{stage}_", "")
            records.append(value)
        except Exception:
            pass
    return records


TIER_LABELS = {
    0: "reuse checks",
    1: "1 ARG/LA-PLATA/SE-BR",
    2: "2 other regions",
    3: "3 no region",
    9: "9 deferred",
}


def median(values: list[float]) -> float | None:
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if ordered else None


def tier_lines(
    rows: list,
    now: datetime,
    download_step: float | None,
    compute_step: float | None,
    download_workers: int,
    compute_workers: int,
) -> list[str]:
    """Per-tier counts and the projected end of each tier (catalogue mode).

    Tiers run in order, so a tier ends when every remaining time step of it
    and of the earlier tiers is done. The slower of the two overlapping
    stages bounds the rate. Calendar dates assume continuous operation.
    """
    per_step = None
    if download_step is not None and compute_step is not None:
        per_step = max(download_step / download_workers, compute_step / compute_workers)
    lines = [
        "",
        "TIERS (catalogue mode; projected end assumes continuous operation)",
        "  tier                  total  COMPLETE  active  failed  pending  deferred  ETA",
    ]
    cumulative_steps = 0
    for tier in sorted({int(row["priority"]) for row in rows}):
        members = [row for row in rows if int(row["priority"]) == tier]
        states = [row["state"] for row in members]
        complete = states.count("COMPLETE")
        failed = sum(state.startswith("FAILED") for state in states)
        deferred = states.count("DEFERRED")
        pending = states.count("PENDING")
        active = len(states) - complete - failed - deferred - pending
        remaining = sum(
            int(row["n_timesteps"]) for row in members
            if row["state"] not in ("COMPLETE", "FAILED_FINAL", "DEFERRED")
        )
        cumulative_steps += remaining
        if tier == 9:
            eta = "not scheduled"
        elif remaining == 0:
            eta = "done"
        elif per_step is None:
            eta = "n/a (no measured cyclone yet)"
        else:
            seconds = cumulative_steps * per_step
            eta = f"{duration(seconds)} -> {(now + timedelta(seconds=seconds)):%Y-%m-%d %H:%M} UTC"
        lines.append(
            f"  {TIER_LABELS.get(tier, str(tier)):20s} {len(members):6d} {complete:9d} {active:7d} "
            f"{failed:7d} {pending:8d} {deferred:9d}  {eta}"
        )
    return lines


def routes_end(rows: list, next_time: datetime, seconds_per_time: float, cds_per_hour: float) -> float:
    """Seconds until the forward (ARCO) and backward (CDS) routes meet.

    The CDS takes the newest pending cyclones; the walk still has to reach the
    genesis of the newest cyclone the CDS has not taken by then.
    """
    pending = sorted(datetime.fromisoformat(r["genesis"]) for r in rows
                     if r["state"] == "PENDING" and r["genesis"])
    pending = [when for when in pending if when >= next_time]
    walk = [(when - next_time).total_seconds() / 10800 * seconds_per_time for when in pending]
    while walk and cds_per_hour > 0 and (len(pending) - len(walk) + 1) / cds_per_hour * 3600 < walk[-1]:
        walk.pop()
    return walk[-1] if walk else 0.0


def route_lines(config: RunConfig, rows: list, now: datetime, compute_median: float | None) -> list[str]:
    """Rates of both ERA5 routes and the projected end (catalogue mode)."""
    def hours_ago(row) -> float:
        return (now - datetime.fromisoformat(row["completed_at"])).total_seconds() / 3600

    complete = [r for r in rows if r["state"] == "COMPLETE" and r["completed_at"]]
    lines = ["", "ERA5 ROUTES", "  route     complete  downloaded/computing  last 1 h  last 6 h"]
    rate = {}
    for source in ("cds", "arco", "reused"):
        mine = [r for r in rows if r["source"] == source]
        done = [r for r in complete if r["source"] == source]
        h1, h6 = (sum(hours_ago(r) <= h for r in done) for h in (1, 6))
        rate[source] = h6 / 6
        waiting = sum(r["state"] in ("DOWNLOADED", "COMPUTE_QUEUED", "COMPUTING", "VALIDATING") for r in mine)
        lines.append(f"  {source:8s} {sum(r['state'] == 'COMPLETE' for r in mine):9d} {waiting:21d} {h1:9d} {h6:9d}")
    lines.append(f"  CDS level set for new requests: {config.cds_levels}")
    try:
        walk = json.loads((config.root / "arco" / "progress.json").read_text())
    except FileNotFoundError:
        return lines + ["  ARCO walk: not started"]
    lines.append(f"  ARCO walk at {walk['last_time']}: {walk['times_done']} times done, {walk['times_left']} left, "
                 f"{walk['seconds_per_time']} s/time, {walk['MB_s']} MB/s, buffer {walk['buffer_GB']} GB "
                 f"(updated {walk['updated_at']})")
    seconds = routes_end(rows, datetime.fromisoformat(walk["last_time"]), walk["seconds_per_time"], rate["cds"])
    left = sum(r["state"] not in ("COMPLETE", "FAILED_FINAL", "DEFERRED") for r in rows)
    compute = left * (compute_median or 0) / max(1, config.max_compute_workers)
    end = max(seconds, compute)
    lines.append(f"  PROJECTED END, both routes: {duration(end, active=False)} -> "
                 f"{(now + timedelta(seconds=end)):%Y-%m-%d %H:%M} UTC "
                 f"(download {duration(seconds, active=False)}, compute {duration(compute, active=False)}; "
                 "continuous operation)")
    return lines


def snapshot(config: RunConfig) -> str:
    conn = sqlite3.connect(f"file:{config.db}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = list(conn.execute("SELECT * FROM cyclones"))
    counts = {row["state"]: row["n"] for row in conn.execute("SELECT state,COUNT(*) n FROM cyclones GROUP BY state")}
    meta = {row["key"]: row["value"] for row in conn.execute("SELECT key,value FROM meta")}
    keys = list(conn.execute("SELECT * FROM key_health ORDER BY key_id"))
    now = datetime.now(timezone.utc)
    now_epoch = time.time()
    total = len(rows)
    complete = counts.get("COMPLETE", 0)
    downloaded = sum(counts.get(state, 0) for state in ("DOWNLOADED", "COMPUTE_QUEUED", "COMPUTING", "VALIDATING", "COMPLETE"))
    failed_retry = counts.get("FAILED_RETRYABLE", 0)
    failed_final = counts.get("FAILED_FINAL", 0)
    bytes_downloaded = sum(int(row["bytes_downloaded"] or 0) for row in rows)
    staged_bytes = sum(
        path.stat().st_size for path in config.downloads_dir.rglob("*") if path.is_file()
    )
    active_seconds = float(meta.get("cumulative_active_runtime", 0))
    active_download_ids = {row["track_id"] for row in rows if row["state"] == "DOWNLOADING"}
    active_downloads = progress_records(config, "download")
    active_downloads = [
        item for item in active_downloads
        if item.get("status") == "requesting" and item["track_id"] in active_download_ids
    ]
    transferring = sum(
        any(path.is_file() and path.stat().st_size > 0 for path in [
            *(config.downloads_dir / "daily" / item["track_id"]).glob("*.part"),
            config.downloads_dir / f"{item['track_id']}_ERA5.nc.part",
        ])
        for item in active_downloads
    )
    waiting = max(0, len(active_downloads) - transferring)

    completed_rows = [row for row in rows if row["state"] == "COMPLETE"]
    download_per_step = sorted(
        float(row["download_seconds"]) / int(row["n_timesteps"])
        for row in completed_rows
        if int(row["n_timesteps"]) > 0 and row["download_seconds"] is not None
    )
    compute_per_step = sorted(
        float(row["compute_seconds"]) / int(row["n_timesteps"])
        for row in completed_rows
        if int(row["n_timesteps"]) > 0 and row["compute_seconds"] is not None
    )
    remaining_steps = sum(int(row["n_timesteps"]) for row in rows if row["state"] not in ("COMPLETE", "FAILED_FINAL", "DEFERRED"))
    usable_keys = sum(
        row["last_status"] not in ("licence_required", "authentication_failed")
        and float(row["cooldown_until"]) <= now_epoch
        for row in keys
    )
    download_workers = max(1, min(config.max_download_workers, usable_keys))
    compute_workers = max(1, config.max_compute_workers)

    def stage_estimates(samples: list[float], workers: int) -> tuple[float, float, float]:
        median = samples[len(samples) // 2]
        low = samples[max(0, int(len(samples) * 0.25) - 1)]
        high = samples[min(len(samples) - 1, int(len(samples) * 0.75))]
        return tuple(remaining_steps * value / workers for value in (median, low, high))

    if download_per_step and compute_per_step:
        download_eta = stage_estimates(download_per_step, download_workers)
        compute_eta = stage_estimates(compute_per_step, compute_workers)
        # Both stages overlap; the slower one bounds steady-state completion.
        eta, eta_low, eta_high = (
            max(download_eta[index], compute_eta[index]) for index in range(3)
        )
    elif complete and active_seconds:
        rate = complete / active_seconds
        eta = (total - complete) / rate
        eta_low, eta_high = eta * 0.7, eta * 1.5
    else:
        eta = eta_low = eta_high = None

    recent = []
    recent_downloads = []
    for row in rows:
        if row["downloaded_at"]:
            try:
                when = datetime.fromisoformat(row["downloaded_at"])
                if (now - when).total_seconds() <= 3600:
                    recent_downloads.append(row)
            except ValueError:
                pass
    for row in completed_rows:
        if row["completed_at"]:
            try:
                when = datetime.fromisoformat(row["completed_at"])
                if (now - when).total_seconds() <= 3600:
                    recent.append(row)
            except ValueError:
                pass
    recent_rate = len(recent)
    download_rate = downloaded / (active_seconds / 3600) if active_seconds > 0 else 0
    all_rate = complete / (active_seconds / 3600) if active_seconds > 0 else 0

    output = [
        f"Corrected LEC {'catalogue' if config.is_catalogue else 'climatology'} | {now.isoformat(timespec='seconds')}",
        "=" * 78,
        f"TOTAL {total} | COMPLETE {complete} | COMPUTING {counts.get('COMPUTING', 0)} | "
        f"DOWNLOADING {counts.get('DOWNLOADING', 0)} | QUEUED {counts.get('DOWNLOAD_QUEUED', 0) + counts.get('COMPUTE_QUEUED', 0)} | "
        f"PENDING {counts.get('PENDING', 0)} | FAILED/RETRYING {failed_final}/{failed_retry}",
        "",
        "DOWNLOAD PROGRESS",
        f"  {downloaded}/{total} downloaded or beyond | {bytes_downloaded / 1024**3:.2f} GiB validated",
        f"  ERA5 currently staged (daily/final/.part): {staged_bytes / 1024**3:.2f} GiB",
        f"  active workers: {counts.get('DOWNLOADING', 0)} | CDS submitted/waiting: {waiting} | transferring: {transferring}",
        f"  throughput: {download_rate:.2f} downloads/active h overall; {len(recent_downloads)}/last wall-clock h",
        "",
        "COMPUTE PROGRESS",
        f"  {complete}/{total} validated complete | active workers: {counts.get('COMPUTING', 0)}",
        f"  completion rate: {all_rate:.2f} cyclones/active h overall; {recent_rate}/last wall-clock h",
        "",
        "ACTIVE TIME AND ETA",
        f"  cumulative active runtime: {duration(active_seconds)}",
        f"  estimated remaining ACTIVE runtime: {duration(eta)}",
        f"  robust uncertainty interval: {duration(eta_low)} to {duration(eta_high)}",
        f"  ETA stage capacity: {download_workers} usable download workers; {compute_workers} compute workers",
        "  (calendar completion requires continuous server operation and is intentionally not asserted)",
        "",
        "FAILURES",
        f"  retryable: {failed_retry} | final: {failed_final}",
    ]
    if config.is_catalogue:
        measured = [row for row in completed_rows if row["download_seconds"] is not None]
        gb_each = [int(row["bytes_downloaded"]) / 1024**3 for row in rows if int(row["bytes_downloaded"] or 0) > 0]
        download_median = median([float(row["download_seconds"]) for row in measured])
        compute_median = median([
            float(row["compute_seconds"]) for row in completed_rows if row["compute_seconds"] is not None
        ])
        reused = sum(1 for row in rows if row["reused_from"])
        output[3:3] = [
            f"GB DOWNLOADED SO FAR: {bytes_downloaded / 1024**3:.1f} GiB validated ERA5 "
            f"({len(gb_each)} cyclones; median {median(gb_each) or 0:.2f} GiB per cyclone) | "
            f"reused from the corrected run: {reused} | deferred: {counts.get('DEFERRED', 0)}",
            f"MEDIAN PER CYCLONE: download {duration(download_median)} | compute {duration(compute_median)} "
            f"(over {len(measured)} measured)",
        ]
        routes = (config.root / "arco" / "progress.json").exists()
        if routes:
            # The one-route estimates below assume CDS downloads only.
            output = [line for line in output if "estimated remaining ACTIVE" not in line
                      and "robust uncertainty" not in line and "ETA stage capacity" not in line]
            output.extend(route_lines(config, rows, now, compute_median))
        else:
            output.extend(tier_lines(
                rows, now,
                download_per_step[len(download_per_step) // 2] if download_per_step else None,
                compute_per_step[len(compute_per_step) // 2] if compute_per_step else None,
                download_workers, compute_workers,
            ))
    failures = list(conn.execute(
        "SELECT track_id,state,last_error FROM cyclones WHERE state LIKE 'FAILED%' ORDER BY updated_at DESC LIMIT 5"
    ))
    for row in failures:
        output.append(f"  {row['track_id']} {row['state']}: {row['last_error'] or 'unspecified'}")
    output.extend(["", "KEY HEALTH (values are never displayed)", "  worker   status     successes retries failures cooldown"])
    for row in keys:
        cooldown = max(0, float(row["cooldown_until"]) - now_epoch)
        output.append(
            f"  {row['key_id']:9s} {(row['last_status'] or 'unused'):10s} "
            f"{row['successes']:9d} {row['retries']:7d} {row['failures']:8d} {duration(cooldown, active=False):>8s}"
        )
    conn.close()
    return "\n".join(output)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=int, default=30)
    args = parser.parse_args()
    config = RunConfig.load(args.run_root)
    while True:
        if args.watch:
            print("\033[2J\033[H", end="")
        print(snapshot(config), flush=True)
        if not args.watch:
            return 0
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
