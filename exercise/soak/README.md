# Labels-on soak: definitions and checks

The long-haul soak runs with the label switches on, over the cross-tier links.
The definition is data (`params.json`), matched field by field to the last
packet-loss soak so the results compare. No record of that soak exists, so
every parameter is an input; the checker names each field that differs from
`baseline`, or says NO-BASELINE when none is given.

Files: `params.schema.md`, `params.example.json`, `make_sequences.py`,
`values.example.yaml`, `soak_check.py`, `sources.example.json`,
`test_soak.py`. Python 3.11, stdlib only (the tests also use pytest).

## Before it runs on a cluster

Three things must be in place; this directory builds none of them.

- The control service's link steps: demo `fix/exercise-link-steps-via-pep`
  merged. Its `LinkControl` adds the session to every link step and refuses a
  link step that does not start with `EXERCISE_LINK_CONTROL_PEP_URL + "/proxies/"`.
- The chart's link-control identity: helm `feat/exercise-link-identity`
  merged. `exerciseControl.linkControl` points the control service at ONE
  gateway (`http://<release>-pep:8080` when `pepTier` is `""`, else the tier's
  gateway) and renders the egress to that gateway and its identity provider.
- The owner's secret object, named in `exerciseControl.linkControl.existingSecret`
  (`{name, key}`), with `serviceAccountUserId` filled. The chart never creates
  the secret.

The control service gets the session. No step and no values file carries a
credential, header, token or cookie; a step is `method`, `url`, `body`, `name`.

## Run it

1. Write `params.json` (see `params.schema.md`), with `pep_children`: the
   direct child tier ids of the chosen gateway.
2. `python3 make_sequences.py params.json --release <release> --format yaml`
   prints the `exerciseControl.sequences` fragment: `<name>on` and
   `<name>off`. Options: `--pep-url` (default `http://<release>-pep:8080`, the
   hub gateway; plain `http://host[:port]`), `--pep-uplink uplink-<id>` (the
   link that is the chosen gateway's own uplink, sent to `/proxies/uplink`),
   `--pep-children id,id` (default `pep_children` of the params file). A link
   that is neither is refused, naming `links[i].proxy`. `--toxiproxy-host` and
   `--port` are refused: the soak goes through the gateway's link route, never
   the toxiproxy admin port. Put the fragment in an overlay like
   `values.example.yaml` and render the chart with it.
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
sequence name outside `[a-z]{1,32}`, a built-in op name or `reset`, an `@` or
`-toxiproxy` in a URL, a value outside the route's bounds, a link the gateway
cannot reach, a bad params field); 3 netem (below).

`soak_check.py`: 0 every measure with a mark passed; 1 a measure failed; 2 bad
input; 4 a stop: the broker volume passed the share, or a listed case record id
was seen in a changed state. `DIR/stop.md` names the read round.

## The link route and no loss

Each step is `POST <pep-url>/proxies/uplink` or `/proxies/<id>` with
`{"toxics": {"latency_ms", "jitter_ms", "bandwidth_kb_s"}}`, the complete desired
state of the link: 0 removes a toxic, so `off` sends `{"toxics": {}}`.
`bandwidth_kbps` becomes `max(1, round(kbps / 8))` KB/s. The gateway applies
the toxics on the `upstream` stream (the produce direction). The route has no
loss setting, so `loss_rate` must be 0 and the soak runs with no loss: the
prediction and summary say it does not compare on loss with the last
packet-loss soak, and a baseline with `loss_rate` above 0 shows DIFFERENT. The
sequences have no waits: toxics persist until `off`. The checker keeps the
duration.

## Follow-ups

Recorded, not built.

- (a) A loss setting on the gateway's link route.
- (b) A link that is not the chosen gateway's own uplink or a direct child's
  cannot be changed by one control service, because the chart points it at one
  gateway.
- (c) A short-lived token for a soak step (a token the step's pod obtains for
  its own service account, checked by the gateway), for a later release.
  Today the control service's realm client signs every link step.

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
`ghcr.io/shopify/toxiproxy:2.12.0`, points the gateway's own link code
(`pep._apply_link_toxics`) at it, and runs only with `OPENDDIL_TEST_DOCKER=1`;
the container is named `soak-test-toxiproxy-<pid>` unless
`SOAK_TEST_TOXIPROXY_NAME` sets it, and is removed with `docker rm -f -v`.
