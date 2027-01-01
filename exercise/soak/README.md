# Labels-on soak: definitions and checks

The long-haul soak runs with the label switches on, over the cross-tier links.
The definition is data (`params.json`), matched field by field to the last
packet-loss soak so the results compare. No record of that soak exists, so
every parameter is an input; the checker names each field that differs from
`baseline`, or says NO-BASELINE when none is given.

Files: `params.schema.md`, `params.example.json`, `make_sequences.py`,
`values.example.yaml`, `soak_check.py`, `sources.example.json`,
`test_soak.py`. Python 3.11, stdlib only (the tests also use pytest).

## Run it

1. Write `params.json` (see `params.schema.md`).
2. `python3 make_sequences.py params.json --release <release> --format yaml`
   prints the `exerciseControl.sequences` fragment: `<name>on` and
   `<name>off`. `--toxiproxy-host` (default `<release>-toxiproxy`) and
   `--port` (default 8475) set the toxiproxy service. Put the fragment in an
   overlay like `values.example.yaml` and render the chart with it.
3. Press `<name>on` in the exercise control.
4. `python3 soak_check.py params.json --sources sources.json --out DIR`.
   It writes `DIR/prediction.md` before the first read, one JSON line per read
   in `DIR/reads.jsonl`, and `DIR/summary.md` at the end. It only sends HTTP
   GET: no POST, no kubectl, no exec.
5. Press `<name>off`.

`labelPolicy` exists only on helm draft #64 (feat/region-label-policy-switch),
not on helm master; the overlay needs that chart.

## Exit codes

`make_sequences.py`: 0 ok; 2 refused, naming the field (more than 32 steps, a
sequence name outside `[a-z]{1,32}`, a built-in op name or `reset`, an `@` in a
URL, a bad params field); 3 netem (below).

`soak_check.py`: 0 every measure with a mark passed; 1 a measure failed; 2 bad
input; 4 a stop: the broker volume passed the share, or a listed case record id
was seen in a changed state. `DIR/stop.md` names the read round.

## The toxicity caveat

For `toxiproxy-timeout` and `toxiproxy-reset-peer`, `loss_rate` becomes the
toxic's `toxicity`. Toxiproxy chooses toxicity per connection, not per packet.
Kafka connections are long-lived, so this is not packet loss. A soak with this
mechanism does not compare with one that used netem.

Other choices in the sequences: the toxics sit on the `upstream` stream (the
produce direction); `latency_ms` and `jitter_ms` add a `soak-latency` toxic;
`bandwidth_kbps` adds `soak-bandwidth` (toxiproxy's rate is KB/s, so kbps/8).
`loss_rate` must be 0 for slicer and latency-only. The sequences have no
waits: toxics persist until `off` removes them, and a sequence may wait at
most 1800 s. The checker keeps the duration.

## netem

`netem` is a node write, outside the chart. `make_sequences.py` prints
"netem is a node write, outside the chart; no sequence emitted" and exits 3,
and it does so if any link names netem.

## Sources and the NO-SOURCE list

`sources.json` maps each measure to `{url, parse}` (or `null`). `parse` is
`{type: "prom", metric, labels?, by?}` (sum of matching samples, grouped by the
label `by`) or `{type: "json", path: "a.b.0"}`. A measure with no source is
NO-SOURCE in `prediction.md`, in every read round of `reads.jsonl` and in
`summary.md`. The checker never invents a metric.

Found in the demo repo at origin/master (33ca635):

- `delivery_sent`: `dis_pdus_received_total` on each sensor-ingest `/metrics`
  (`exercise/control.py:66`, the URL built as in the chart's
  `exercise-control.yaml`: `http://<release>-sensor-ingest-<id>:<httpPort>/metrics`),
  grouped by `pdu_type`. This is the sent side only, per edge; it is not a
  per-link count.

NO-SOURCE (nothing in the demo repo serves it):

- `delivery_projected`: records projected, by kind. So `delivery` is NO-SOURCE.
- `relay_lag_s`: `redpanda-connect-edge-01.yaml:3` only says the bridge lag is
  read with `rpk group describe`; no HTTP source.
- `relay_restarts`.
- `held_rows` by reason (the completeness check). `openddil_pep_label_hold_dropped_total`
  (`gateway/pep.py:1121`) counts dropped dimensions, not held rows.
- `broker_volume_used_bytes`, so `broker_volume_share` and the broker-volume stop.
- `sessions_surviving`: `/auth/me` answers for one session, not a count.
- `label_with_key`, `label_without_key`, per kind.
- `case_states`: the source for the changed-state stop (a JSON object of
  record id to state). `/cases` in `egress/pane_api.py` needs an asset id and
  is not that shape. While it is NO-SOURCE the listed case ids are not watched,
  and `summary.md` says so.

## Tests

`python3 -m pytest exercise/soak/test_soak.py -q`. Pure tests (class
`TestMakeSequencesPure`) run alone with `-k Pure`. The stub-server tests bind
ports. The container test (class `TestToxiproxyContainer`) starts
`ghcr.io/shopify/toxiproxy:2.12.0` and runs only with `OPENDDIL_TEST_DOCKER=1`;
the container is named `soak-test-toxiproxy-<pid>` unless
`SOAK_TEST_TOXIPROXY_NAME` sets it, and is removed with `docker rm -f -v`.
