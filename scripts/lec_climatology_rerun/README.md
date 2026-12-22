# Corrected LEC climatology rerun

This workflow recomputes, without overwriting published/legacy outputs, the
semi-Lagrangian Lorenz Energy Cycle climatology used by the article. The rerun
is required because LorenzCycleToolKit 2.0.0 corrected equations and numerical
handling that change scientific results (notably `Ca`, the fifth `Ck` subterm,
`BPhi_Z`, `BPhi_E`, vertical-level alignment, time tendencies, and NaNs).

The production toolkit is immutable: the workflow creates a detached worktree
at commit `d38cda7e37d8e8a3a937a5919640a94bef19e34a`. That commit contains the
2.0.0 correction commit `d07707767c2962fed0475ff4573e7d15a97f8c69`. There is
no automatic `git pull`.

## Audited scientific chain

```text
Atlantic Extratropical Cyclone Tracks Database (1979-2020)
  -> ARG, LA-PLATA, and SE-BR genesis selection: 6,789 cyclones
  -> CycloPhaser phase averages in tracked data/energy_cache.parquet
  -> complete ordered lifecycle + finite Ca,Ck,BAe,BKe,Ae,Ke,Ge: 3,820 cyclones
  -> frozen article lifecycle windows from Zenodo 10.5281/zenodo.18243447
  -> complete 1-hourly positions from Zenodo 10.5281/zenodo.18133432
  -> exact 3-hour UTC positions (hours divisible by 3; no floor/round shift)
  -> ERA5 pressure-level data (u,v,t,w,z)
  -> 15 x 15 degree moving LEC box
  -> LorenzCycleToolKit -t -r, pinned corrected commit
  -> validated per-cyclone integrated and pressure-level CSVs
  -> energy_cache_corrected.parquet (only after all 3,820 are COMPLETE)
  -> PCA / k-means / figures (separate; never on partial data)
```

`results/ep_structure/ep1_cases.csv` is not a population source. It contains a
downstream EP1 subset (332 cases in the current checkout). EP structure also
excludes intensification phases shorter than 24 hours, reducing EPALL from
3,820 to 2,733; that filter does not belong in this rerun.

The source of truth is the committed `data/energy_cache.parquet` plus the
selection implemented in `prepare.population_from_cache`. Preparation writes a
frozen manifest, hashes cache/source/tracks, and records both repository commits.

## ERA5 and LEC configuration

- Time resolution: 3 hours.
- Moving computational domain: 15 x 15 degrees centered at each track point.
- CDS envelope: the full track range plus 15 degrees on every side, matching
  the toolkit downloader.
- Requested levels: 37 levels from 1 to 1000 hPa.
- Actual toolkit control volume: 32 levels from 10 to 1000 hPa. The manuscript
  currently says 100-1000 hPa; code and archived vertical outputs show
  10-1000 hPa. Resolve this in the manuscript, not by silently changing data.
- Variables: geopotential, temperature, vertical velocity, and both winds.
- Flags: moving framework (`-t`), residuals (`-r`), verbose logs (`-v`), ERA5
  namelist (`--cdsapi`), and 3-hour data.
- Lifecycle windows are frozen from the article's archived per-cyclone
  `periods.csv` files (Zenodo DOI 10.5281/zenodo.18243447). Re-running a newer
  CycloPhaser would silently change the population/aggregation independently
  of the LEC equation correction. Secondary cycles are retained: the corrected
  cache will contain 15,829 main-phase period rows, not just 3,820 x 4 rows.

## Storage, state, and validation

Recommended run root:

```text
/p1-swell/danilocs/lec_climatology_corrected_v2/
  config.json  provenance.json  population_manifest.csv  state.sqlite3
  tracks/  phase_windows/  era5/  lec_results/  logs/  worker_progress/  invalid_outputs/
  LorenzCycleToolkit-pinned/
```

Legacy Ck/EP1 results, Zenodo data, and the old cache are never overwritten.
SQLite uses WAL, `synchronous=FULL`, and a single scheduler writer. States are
`PENDING`, `DOWNLOAD_QUEUED`, `DOWNLOADING`, `DOWNLOADED`, `COMPUTE_QUEUED`,
`COMPUTING`, `VALIDATING`, `COMPLETE`, `FAILED_RETRYABLE`, and `FAILED_FINAL`.

Restart reconciles active states by opening artifacts; a directory alone never
means completion. NetCDF checks cover variables, coordinates, levels,
timestamps, dimensions, and readability. LEC checks cover named integrated
terms, finite values, tracks/periods, pressure-level CSVs/timestamps, and the
toolkit completion marker. `.part` paths are renamed only after validation;
invalid results are quarantined.

ERA5 is deleted only after validated `COMPLETE`, because requests, tracks,
hashes, and commits remain reproducible. Set `cleanup_era5_after_complete` to
`false` in `config.json` before starting if intermediates must be retained.

## CDS keys and parallelism

The server has 39 token-plus-label lines in `/p1-swell/danilocs/cds-keys`, mode `0600`.
Only the first whitespace-delimited token is used; the human label is ignored.
Values never enter the repository, database, logs, commands, or monitor. Each
download subprocess gets a unique temporary mode-`0700` `HOME` with one
mode-`0600` `.cdsapirc`, removed on exit. Labels are only `key-001`, etc.

Downloads start at 16 and may rise to 22 after clean completion windows. HTTP
429/5xx, timeouts, and network degradation lower the limit and cool down keys;
authentication failures quarantine a key for six hours. Retries use capped
exponential backoff plus jitter (7 download/3 compute attempts). This is
resilience, not quota bypass.

The two stages are sized from measurement, not symmetry. On 2026-08-24 a
cyclone took a median 496 s to download and 28 s to compute, so a download
worker feeds roughly seventeen compute workers and CDS is the only real
constraint: the server sat at load 4.6 of 112 CPUs and 22 GiB of 1007 GiB.
Downloads are therefore capped at 22 with 27 authorized accounts, leaving five
spare for cooldown rotation, while compute stays at 8 and is still oversized.
Backpressure caps buffered cases at 44, about 7 GiB at 170 MiB per cyclone.
Raise the download ceiling only alongside the authorized-account count.

Before the pilot, discover accounts whose owners accepted the official ERA5
licence. The preflight submits one tiny request per account and records no
credential value. Licence and authentication verdicts arrive with the
submission response, so it neither waits for the job nor downloads a result,
and it releases the queued job; a full 39-account sweep costs seconds per
account. Anything that is not a licence or authentication verdict is retried,
so a flaky CDS cannot demote a good account. Unlicensed accounts are disabled
for 30 days:

```bash
python scripts/lec_climatology_rerun/preflight_keys.py --run-root "$RUN"
```

Re-run it whenever account owners report accepting the licence. The 2026-08-21
sweep found 2 authorized accounts of 39; by 2026-08-25 that had reached 27,
with 11 awaiting licence acceptance and 1 failing authentication. Accounts in
either hard-disabled state stay excluded until the preflight is rerun.

## Initialize and validate pilots

Run in the `lec-climatology-rerun` orchestration environment. Population data
remain external and are passed explicitly:

```bash
RUN=/p1-swell/danilocs/lec_climatology_corrected_v2
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.prepare \
  --run-root "$RUN" \
  --population-cache /p1-swell/danilocs/paper_energy_patterns/data/energy_cache.parquet \
  --track-source /p1-swell/danilocs/paper_energy_patterns/data/tracks_SAt_filtered_with_energetics_processed.csv \
  --periods-source /p1-swell/danilocs/paper_energy_patterns/data/temp_lec_zenodo/LEC_Results_energetic-patterns \
  --ep1-cases /p1-swell/danilocs/paper_energy_patterns/results/ep_structure/ep1_cases.csv \
  --download-workers 16 --max-download-workers 22 --compute-workers 8
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.pipeline \
  provision --run-root "$RUN"
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.pipeline \
  pilot --run-root "$RUN"
```

Preparation chooses minimum-duration, median-duration, upper-5%-duration long,
and EP1 cases. The long case has the smallest CDS envelope within that upper
tail, isolating lifecycle length from globe-spanning spatial-footprint cost.
Production remains
locked until every pilot is `COMPLETE`:

```bash
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.pipeline \
  approve-production --run-root "$RUN"
```

## Persistent operations

Production runs from the ordinary server checkout at
`/p1-swell/danilocs/lec-climatology-rerun`, on this branch. The run root is a
separate directory, so the checkout carries code only: switching branches or
pulling never touches downloaded ERA5, state, or results.

Start/resume (same command after a shutdown):

```bash
RUN=/p1-swell/danilocs/lec_climatology_corrected_v2
tmux new-session -d -s lec-climatology \
  "cd /p1-swell/danilocs/lec-climatology-rerun && exec conda run --no-capture-output -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.pipeline production --run-root '$RUN' >>'$RUN/logs/scheduler.log' 2>&1"
```

Status/monitor, graceful stop, logs, and retry:

```bash
tmux ls
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.monitor --run-root "$RUN"
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.monitor --run-root "$RUN" --watch
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.pipeline stop --run-root "$RUN"
tail -f "$RUN/logs/scheduler.log"
tail -f "$RUN/logs/"*_compute.stderr.log
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.pipeline retry-failures --run-root "$RUN"
```

Every command above runs on the server: the run root, its SQLite state, and
the ERA5 files exist only there, so a workstation copy of the repository has
nothing to read and fails on the missing `config.json`. To check progress from
a workstation, go through ssh:

```bash
alias lecmon='ssh swell "cd /p1-swell/danilocs/lec-climatology-rerun && conda run -n lec-climatology-rerun python scripts/lec_climatology_rerun/monitor.py --run-root /p1-swell/danilocs/lec_climatology_corrected_v2"'
```

Scripts run either as `python -m scripts.lec_climatology_rerun.<name>` from the
repository root or as `python scripts/lec_climatology_rerun/<name>.py` from any
directory.

The ETA uses `cumulative_active_runtime`, advanced only by the running
scheduler. Shutdown days do not count. Once pilots exist, robust per-timestep
costs drive the estimate and uncertainty interval.

## Rebuild downstream products (only after 3,820 COMPLETE)

Three builders turn the run root into the artefacts the analysis scripts read.
All of them refuse partial state unless `--allow-partial` is given, which
labels the output `_partial` and is for exploration only: on a growing subset
the population would depend on the moment the script ran.

```bash
RUN=/p1-swell/danilocs/lec_climatology_corrected_v2
cd /p1-swell/danilocs/lec-climatology-rerun

# 1. Phase-mean cache — input to the PCA/k-means Energy Patterns
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.build_corrected_cache \
  --run-root "$RUN" \
  --output /p1-swell/danilocs/paper_energy_patterns/data/corrected/energy_cache_corrected.parquet

# 2. Per-timestep tracks + corrected energetics — LPS, case study, phase density
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.build_corrected_tracks \
  --run-root "$RUN" \
  --track-source /p1-swell/danilocs/paper_energy_patterns/data/tracks_SAt_filtered_with_energetics_processed.csv \
  --output /p1-swell/danilocs/paper_energy_patterns/data/corrected/tracks_with_energetics_corrected.csv

# 3. Phase-mean vertical profiles, incl. the five Ck subterms for all 3,820
conda run -n lec-climatology-rerun python -m scripts.lec_climatology_rerun.build_corrected_vertical_levels \
  --run-root "$RUN" \
  --output /p1-swell/danilocs/paper_energy_patterns/data/corrected/vertical_phase_means_corrected.parquet
```

The established commands write into the downstream article's `data/corrected/`
directory. The builders themselves and their run-root conventions live here:

| Product | Replaces | Consumers |
|---|---|---|
| `energy_cache_corrected.parquet` | `data/energy_cache.parquet` | cluster analysis (PCA + k-means) |
| `tracks_with_energetics_corrected.csv` | `data/tracks_SAt_filtered_with_energetics_processed.csv` | LPS diagrams, case study, phase density |
| `vertical_phase_means_corrected.parquet` | `data/temp_lec_zenodo/.../{Ca,Ck}_level.csv` | vertical-levels figure, Ck subterms for every EP |

PCA, k-means, Energy Patterns and publication figures remain outside this
repository. Review corrected products before triggering those downstream
analyses, and publish corrected artifacts as a separately versioned dataset
rather than overwriting the legacy dataset in place.

## Catalogue mode (cyclone monitor front CM-06)

A second, additive mode runs the same corrected LEC (same pinned toolkit
commit, box, levels, flags, ERA5 product and 3-hour step) for every cyclone of
`daniloceano/south-atlantic-cyclone-catalogue`. The article mode above is
unchanged: its run roots have no `mode` key in `config.json`, every row has
`priority = 0`, and the scheduler order is still shortest lifecycle first.

What differs in catalogue mode (`"mode": "catalogue"` in `config.json`):

- **Population and tracks** — `prepare_catalogue.py` freezes every `track_id`
  of `catalogue_cyclones.parquet` and writes track files from
  `catalogue_points.parquet` exactly like the article mode (exact 3-hour UTC
  times, no rounding; `time;Lat;Lon`; 6 decimals; longitude as stored).
  Fewer than two points: `FAILED_FINAL` with reason `TOO_SHORT`.
- **Priority tiers** — column `priority`: 1 = genesis in ARG, LA-PLATA,
  SE-BR; 2 = other genesis regions; 3 = no genesis region; 9 = deferred. The
  scheduler picks `ORDER BY priority, lifecycle_hours`.
- **Antimeridian** — the toolkit's moving framework selects the 15 x 15 box
  with a plain longitude slice and does not support wrapped domains. Tracks
  whose box crosses +/-180 at any step (every antimeridian-crossing track
  included) are `DEFERRED` (tier 9, reason `DEFERRED_ANTIMERIDIAN`) and never
  scheduled.
- **No lifecycle windows** — the LEC is computed per time step for the whole
  track; phase aggregation is a later, separate step. The toolkit runs without
  `-p`, so it neither calls CycloPhaser nor writes `periods.csv`, and the
  per-timestep terms do not depend on phases. Validation = every article-mode
  check except those on `periods.csv`.
- **Reuse (criterion L2)** — a catalogue track `matched` in
  `old_to_new_ids.csv` whose old id is `COMPLETE` in the validated corrected
  run is reused only if its track file is byte-identical to the old run's and
  the configurations are identical except paths, population and worker counts.
  Old outputs are copied (never moved or linked) under the new id, contents
  unchanged, validated, and recorded in `reuse.csv`, `reuse_files.csv` (old
  sha256) and the `reused_from` column. Two reused cyclones are also
  recomputed from scratch as pilots `reusecheck-<id>`;
  `compare_reuse_checks.py` compares them term by term.
- **Workers** — `preflight_keys.py --set-workers`: download ceiling =
  authorised accounts - 3, initial downloads = min(16, ceiling), compute 8,
  backpressure = 2 x ceiling.
- **Monitor** — per-tier counts and projected end, total GB downloaded and
  median download/compute time per cyclone. The scheduler also writes the
  snapshot to `<run root>/logs/status.txt` every 30 minutes.

```bash
RUN=/p1-swell/danilocs/lec_catalogue_v1
python -m scripts.lec_climatology_rerun.prepare_catalogue --run-root "$RUN" \
  --catalogue-repo /home/danilocs/south-atlantic-cyclone-catalogue \
  --old-run-root /p1-swell/danilocs/lec_climatology_corrected_v2
python -m scripts.lec_climatology_rerun.pipeline provision --run-root "$RUN"
python -m scripts.lec_climatology_rerun.preflight_keys --run-root "$RUN" --set-workers
python -m scripts.lec_climatology_rerun.pipeline pilot --run-root "$RUN"
python -m scripts.lec_climatology_rerun.compare_reuse_checks --run-root "$RUN"
python -m scripts.lec_climatology_rerun.pipeline approve-production --run-root "$RUN"
```

Production then starts exactly as in "Persistent operations", with this run
root and the `tmux` session `lec-catalogue`.

### Two ERA5 routes (CM-06 mandate 02)

The CDS queue sets the pace of a CDS-only run, so catalogue mode has a second
source: Google's public ARCO-ERA5 copy (0.25 degrees, hourly, 37 levels, no
key). Configuration, box and grid are the same in both routes.

- **`arco_extract.py run`** walks the 3-hourly times forward from 1979 and
  reads each time once for every cyclone alive then. Only the Blosc blocks
  holding the needed latitudes are requested; the values are those of the full
  chunk. Resumable (`arco/state.json`), stopped with `arco_extract.py stop`,
  buffer limit 200 GB. It never writes the database. Needs `numcodecs`.
- **The scheduler** gives the CDS the newest genesis first, so the routes meet
  once, and takes finished ARCO files from `ready/`.
- **Ownership:** `claims/<id>`, created atomically, holds the route of each
  cyclone, so none is fetched or computed twice. An invalid ARCO file is set
  aside and its cyclone goes to the CDS.
- **Provenance:** columns `source` (`cds`, `arco`, `reused`) and `levels`
  (`37`, `13`), `provenance/<id>.json`, and `arco/times.jsonl` (ETag of every
  chunk). Registry entry `era5_arco_0p25_37lev` in the catalogue.
- **Level set of the CDS route:** `cds_levels` in `config.json` (`37` or `13`).
  `levels_queue_test.py` measures the queue with both.
- **Equivalence:** `compare_arco.py fields` and `compare_arco.py terms`.

```bash
# tmux session lec-arco
python scripts/lec_climatology_rerun/arco_extract.py run --run-root "$RUN" --connections 64
```
