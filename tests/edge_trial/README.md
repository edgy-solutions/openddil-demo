# Edge trial harness (draft)

A load generator for the broker trial: the medium scenario (scenarios/medium.json) against any broker that speaks the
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

- `scenarios/medium.json`, `mappings/{as-built,planning-arithmetic}.json`, `topics/edge-topics.json`: data, JSON only.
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

## Yardstick scenarios 9 and 10 (draft)

`edge_trial.py measure --candidate NAME --scenario 9|10 --profile full|reduced --out DIR` adds two scenarios to
the yardstick. Both write to `measure.json` under the scenario number. Both need a broker, so neither runs in the
unit tests; `test_round2_units.py` covers the decisions and arithmetic without one.

`EDGE_TRIAL_PLATFORM` describes the box in run.json (for example "container, not a VM"); when it is unset the
kernel's platform string (`platform.platform()`) is used.

- **10, saturation (maximum intake).** Scenario 5's mix and generator, write only, random filler. The write
  multiplier rises through 40, 60, 90, 135, 200, 300, 450, 675 and 1000 (reduced: 4 and 6), each with a warm-up
  (30 s, reduced 10 s) and a hold (300 s, reduced 30 s). The generator takes one worker per harness core.
- **9, large records.** One producer, not the mix. Three keys (`asset-0`..`asset-2`, in turn), 3,086,218-byte text
  records on `ys-large-records` (1 partition, compacted, 16 MiB ceiling), at acks=1 with no idempotence,
  compression or linger. The base rate is 0.094 records/s; the multipliers are 1, 4, 16, then x1.5 rounded: 24,
  36, 54, 81, 122, 182, 273, 410, 615 (reduced: 1 and 4). After the steps it watches compaction (data size over
  3 x record size, every 60 s for up to 900 s, stopping at 4 or under), reads the topic back from the beginning
  with 16 MiB fetches (`latest_per_key_ok`), and records the memory peak against scenario 1's baseline. It adds
  no candidate-file field.
- **Held.** A step is held when all four hold over the hold window: write at least 0.95 of target, no errors, no
  stalls (the producer's queue never fills), and produce-ack p99 at most 1000 ms (`step_held`). Latency is taken
  from the workers' histogram over the hold only.
- **Saturated.** The first step that is not held and is not held again when repeated once; the run stops there.
  A repeat that holds lets the run go on; both attempts are recorded. `ingest_max_mb_s` is the achieved rate of
  the last held step. If the top multiplier holds, `not_saturated_below_mb_s` is recorded and the figure is a floor.
- **Stopped by a guard.** When the disk or hold guard ends the run after a held step, `not_saturated_below_mb_s`
  is recorded with that step's rate, `saturated_at` stays null, and `ingest_max_mb_s` is the highest step run, not a
  ceiling. When the guard ends the run while a failed first try waits for its repeat, `first_try_failed_at` (the
  multiplier, the achieved rate and the failed conditions) is recorded in the scenario record and nothing else is
  claimed. Scenario 9 (large records) stores the same keys the same way, because it applies the same outcome to its
  own steps.
- **Generator-bound.** Each step records generator busy: the Gen workers' utime + stime from /proc over the hold,
  over hold seconds x harness cores. At 0.80 or more the run stops and records `generator_bound_mb_s`. That step
  is never counted as the broker's limit.
- **Candidate file.** `ingest_mb_s_max` comes from scenario 10 when it is in measure.json; otherwise from
  scenario 5, and the source text says it is a floor.
- **The simulator's numbers** (openddil-logistics-sim 688b8e3): key is the asset id (publisher.py:299); producer
  acks=1, no idempotence, compression and linger unset, 16 MiB request size (publisher.py:190-201); 30 s tick
  (values.yaml:1155); 23,712 elements per asset (element_gen.py:369-384, 676); mean record 3,086,218 bytes. The
  topic is as charted in openddil-helm openddil-demo/templates/_helpers.tpl:2462.

## Yardstick corrections (draft)

- Scenario 5's write rate (`Gen.rate`) is the total across the generator's workers. Before this fix it
  divided by every worker's reports as if they were one, so with W workers it read 1/W of the true rate.
  Scenario 5 runs 1 worker up to x4, 2 up to x16 and 3 at x40, so rows measured before the fix under-read
  `ingest_mb_s_max` and the write-side cores-per-MB/s fits at x16 and x40. Cores and read rates were right.
- Scenario 2 stops scaling when the broker's partition admission refuses a create (Redpanda at 1 GiB:
  `INVALID_PARTITIONS`, "Can not increase partition count due to memory limit"). It records
  `partition_limit` (`held`, `refused_at`, `error`), fits on the steps it held, and says so in the source.
  Any other create error still fails the scenario.
- `brokers/kafka-native.yml` runs a one-shot `data-init` before the broker: the native image runs as uid
  1000 and has no data volume of its own, so a fresh volume is root's and the broker cannot write to it.

## Write counts

Every yardstick write step also counts what the broker stored, so a wrong rate cannot reach a result row unnoticed.

- Generator side: the bytes of the values its delivery callbacks acknowledged (keys are not counted).
- Broker side: the growth of each partition's end offset over the step, times the mean stored value length read back
  from the last records written (`end_offsets`, `value_sizes`, `broker_written` in `measure.py`).
- Windowed steps (scenario 5 combined and write, scenarios 9 and 10) compare rates over the offset snapshots' own
  times. Whole-life totals (fill writes, scenario 7's drain with writes) compare totals.
- Tolerance: 3 %, or for a short window two generator report intervals divided by the window, whichever is larger.
  The generator's reports do not line up with the offset snapshots, so a window can be off by up to one interval at
  each end.
- A mismatch, or a count that cannot be taken, makes the scenario status `error` and the exit code 2. The mismatching
  point stays in the results with `count_check.ok` false.
- Exit codes of `measure`: 0 ok, 2 error (or bad arguments), 3 hold limit reached (`partial`), 4 disk guard (`stopped`),
  5 the scenario's own check did not pass (`failed`, e.g. the fit check), 6 the meter's client crashed so there is no
  verdict (`not_run`).
- A row measured before the count was added says so in its source: "Some write steps carry no broker count".
