# Edge trial harness (draft)

A load generator for the broker trial: lane 02's medium scenario against any broker that speaks the
Kafka protocol. It knows only a bootstrap address; the one optional exception is a named container
for `docker stats`. Design: "Design: the edge trial harness (draft, no lab)", 2026-12-19.

This draft covers the part the design calls "The draft", nothing else.

## Run

    python -m pip install -r tests/broker_conformance/requirements.txt
    PYTHON=python3 scripts/edge-trial.sh --scenario medium --mode refined --mapping as-built \
        --phases smoke --workers 1 --out /path/to/out          # pinned broker in Docker, torn down after
    PYTHON=python3 scripts/edge-trial.sh --bootstrap H:P --mode refined ...   # existing broker
    python tests/edge_trial/edge_trial.py mix --scenario medium               # the totals table
    python -m pytest tests/edge_trial -q -p no:cacheprovider                  # unit tests, no broker

The script does not take the shared test lock; wrap it in the lock yourself.

## What is here

- `scenarios/medium.json`, `mappings/{as-built,lane02-arithmetic}.json`, `topics/edge-topics.json`: data, JSON only.
- `edge_trial/`: `mix` (totals), `schedule` (time-based scheduler), `record` (32-byte header),
  `shares` (the "proposed" retention profile), `loadgen` (worker processes), `bridge` (rate-held
  consumer group), `sampler` (watermarks, lag, optional docker stats), `run` (phases and outputs).
- `edge_trial.py`: the command line. `run` writes `run.json`, `metrics.jsonl` and `summary.json` to `--out`.
- Records carry the send time in the header; the delivery latency is measured from it.
  D (alarms) and the heartbeat are not scaled by the multiplier.

## Phases

`smoke` is one phase, 30 s at x0.1 with the bridge on. `trial` is warm, fill, steady, cut, restore,
diskfull (raw mode goes straight to diskfull). It is written and has not been run.

## What the draft leaves out

Toxiproxy, the sink broker, the Kafka (E1) and Nisshi (E2) compose files, the tail readers, the
P0-first read order in the bridge, the alarm storm in the scheduler, the unscaled restore comparison,
bytes-per-topic estimates and the data-volume size, and any run longer than the smoke run.

## Notes on the numbers

- Latency percentiles are the upper bound of a histogram bucket, so p50 and p99 can read slightly
  above the exact maximum at low load.
- Alarms (D) and the heartbeat run at their own rates and are not scaled by the phase multiplier.
- A phase's rates divide by its wall time. The first phase starts when the workers start producing;
  the last runs until they stop.
