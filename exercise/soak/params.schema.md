# Soak parameters

One JSON file per soak. Every value is an input: no record of the last
packet-loss soak exists, so nothing here is defaulted from one. See
`params.example.json`.

| field | type | meaning |
|---|---|---|
| `name` | string `[a-z]{1,24}` | the soak; the sequences are `<name>on` and `<name>off` |
| `duration_s` | number > 0 | how long the checker reads |
| `read_interval_s` | number > 0 | seconds between read rounds |
| `read_timeout_s` | number > 0 | timeout of each HTTP GET |
| `pep_children` | list of tier ids, optional | the direct child tier ids of the chosen gateway; `links[].proxy` `uplink-<id>` with `<id>` listed here is sent to `/proxies/<id>` (`--pep-children` overrides) |
| `links` | list, 1 or more | `{proxy, profile}`, see below; a proxy appears once |
| `kinds` | list of strings | the record kinds measured |
| `labels` | object | `{keyFilter: true, policySetIndex: "<file>"}`; `keyFilter` must be `true` |
| `broker_volume_size_bytes` | number > 0 | the stated broker volume size, the denominator of the disk share |
| `stops` | object | `{broker_volume_share_max: number, case_record_ids: [string]}` |
| `pass_marks` | object | measure name to a threshold, or `null` for report only |
| `baseline` | object or `null` | the same fields as these (except `name` and `baseline`), for the last packet-loss soak; a baseline `loss_rate` above 0 shows DIFFERENT |

`links[].proxy` is a chart link name, `uplink-<tier id>`, the tier id matching
`[a-z0-9]([a-z0-9-]*[a-z0-9])?`. It must be the chosen gateway's own uplink
(`--pep-uplink`) or `uplink-<id>` of a direct child in `pep_children`.

`links[].profile`:

| field | type | meaning |
|---|---|---|
| `mechanism` | `link-route` or `netem` | `link-route`: the gateway's link route; `netem`: a node write, no sequence (exit 3). The old `toxiproxy-*` names are refused |
| `loss_rate` | number 0..1 | required; must be 0 for `link-route` (the route has no loss setting; a follow-up) |
| `latency_ms` | whole number >= 0, at most 60000 | latency; 0 = none |
| `jitter_ms` | whole number >= 0, at most 60000 | jitter of the latency |
| `bandwidth_kbps` | number >= 0 | kilobits per second; sent as `max(1, round(kbps/8))` KB/s, at most 1000000; 0 = none |

`link-route` needs `latency_ms` > 0 or `bandwidth_kbps` > 0.

## Measures and pass marks

`pass_marks` keys are the measures below. Each has a direction; a `null`
mark is REPORT ONLY.

| measure | pass when | value |
|---|---|---|
| `delivery` | value >= mark | records projected / records sent, per kind (and per link when the source carries it) |
| `relay_lag_s` | value <= mark | relay lag in seconds |
| `relay_restarts` | value <= mark | relay restarts |
| `held_rows` | value <= mark | held rows (the completeness check), per reason |
| `broker_volume_share` | value <= mark | broker disk used / `broker_volume_size_bytes` |
| `sessions_surviving` | value >= mark | sign-in sessions still valid |
| `label_with_key` | value >= mark | records arriving with a label key, per kind |
| `label_without_key` | value <= mark | records arriving without one, per kind |

A measure with a mark and no successful read is FAIL. A measure with no
source is NO-SOURCE whatever its mark.

## Baseline

`baseline` carries the same fields. The checker compares field by field
(links by proxy, profile field by profile field) and writes SAME,
DIFFERENT (both values) or, when `baseline` is `null`, NO-BASELINE.
