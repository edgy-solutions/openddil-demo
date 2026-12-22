# Candidate parameter file

Schema version: 1

One JSON file per broker candidate, in the candidates folder. A broker parameter
that is not measured yet is `null`; the calculator then prints "unmeasured" for
every output that depends on it.

All figures are at durable settings (ruling of 20 December): Redpanda with fsync on, Apache Kafka with `log.flush.interval.messages=1`, Nisshi's Postgres with `fsync=on` and `synchronous_commit=on`. A file measured any other way must say so in `source`.

| Field | Unit | Meaning |
|---|---|---|
| name | text | Display name of the candidate. |
| version | text or null | Version measured. |
| measured | true/false | True only when every broker parameter comes from a harness run. |
| source | text | Where the numbers came from. |
| storage_bytes_per_data_byte | ratio | On-disk bytes per byte of payload produced (segments, indexes, headers, after the broker's own compression if any). |
| mem_baseline_mib | MiB | Resident memory of an idle broker with no partitions or clients. |
| mem_per_partition_mib | MiB | Added resident memory per partition. |
| mem_per_connection_mib | MiB | Added resident memory per client connection. |
| cpu_cores_per_mb_s | cores per MB/s | Cores busy per MB/s moved (written and read counted together). |
| restart_seconds_base | s | Time from process start to accepting produce, with an empty log. |
| restart_seconds_per_gb | s per GB | Extra restart time per GB of retained data (log recovery). |
| drain_mb_s | MB/s | Maximum read rate one lagging consumer or replicator gets from this broker on the tier's disk. |

## Optional fields

Absent or null means not supplied; files without them work unchanged.

| Field | Unit | Meaning and use |
|---|---|---|
| cpu_cores_per_mb_s_write, cpu_cores_per_mb_s_read | cores per MB/s | If both are given, CPU load = write x MB/s written (tier ingest) + read x MB/s read (tier consumer read), and "CPU basis" shows "split". Catch-up CPU headroom is divided by the read figure on the sending side (edge drain) and by the write figure on the receiving side (region and HQ intake). Otherwise `cpu_cores_per_mb_s` is used ("single"). |
| restart_seconds_clean_base, restart_seconds_clean_per_gb | s, s per GB | Restart after a clean stop, same formula as the kill restart. Shown only in the "clean restart (s)" column; catch-up keeps using the kill fields. GB is the tier's retained data (cut hours; retention hours for hq). |
| storage_bytes_per_data_byte_text | ratio | Storage overhead with text payloads. Gives the "h cut per GB, text" column. |
| ingest_mb_s_max | MB/s | Highest sustained write rate the broker held on the measurement box. Further cap on region and HQ intake during catch-up (binding limit "broker max intake"). If a tier's steady ingest is above it, catch-up reads "does not keep up". |
| reference | true/false | Default false. A reference row is printed in its own "Reference (not a candidate)" table under each tier. |
| restart_max_measured_gb | GB | Largest stored-data size at which a restart was measured. Default 80 (the harness's largest restart point) when absent or null. Sets the ‡ threshold. |
| measured_on | object | e.g. `{"region": {"cpu": true, "ingest_mb_s_max": true}}`. Marks a tier/field as measured on that tier's own node, which removes the dagger. |
| provisional | true/false | Default false. Whether or not `measured` is true, the "measured?" cell reads "provisional" and a line "Provisional: name version: provenance" is printed after each table that shows the candidate. |
| provenance | text | Where a provisional result comes from (run, suite and harness commits). Printed with the provisional line. |
| mem_floor_mib_per_core | MiB per core | Least memory the broker needs per core it runs on. The RAM figure is the larger of the model figure and this floor times the tier's `broker_cores`. When the floor is the larger, the RAM cell ends in "(floor)" and the text says so. Not varied in `--sensitivity`. |
| broker_cores | cores (integer) | Optional. Cores the broker runs on in this candidate's configuration, for a candidate run smaller than the tier's node. When set, it replaces the tier's core count in the memory floor, in the spare CPU used for the intake limit, and in the "of N" in the CPU cell; the floor line shows it. When absent, the tier's `broker_cores` (or its `cores`) is used as before. |
| tiers | list of tier names | Optional. When present, the candidate's row, provisional line, floor line and sensitivity output appear only for the listed tiers (`edge`, `region`, `hq`). When absent, the candidate appears in every tier. |

Tier fields that are optional (in `tiers.json`): `ingest_written_mb_s` is the MB/s written; it drives CPU, flushes and the uplink. `ingest_kept_mb_s` is the MB/s kept on disk; it drives storage, retained data and restart size. Compacted topics make the two very different. Each falls back to `ingest_mb_s` when absent, and a tier with neither is an error. `broker_cores` is the number of cores the broker runs on; it defaults to the tier's `cores`.

Section rule (§): if `restart_seconds_per_gb` or `restart_seconds_clean_per_gb` is negative, it is taken as zero in every computation (kill and clean restart cells, edge catch-up) and the affected cells get §, with a footnote under the table. A fit at or above zero behaves as before.

Dagger rule: all parameters are measured once on one H1-class box (4 cores, 8 GiB).
In the region and hq tables the CPU and max intake cells that hold a number get a
dagger, with a footnote, unless `measured_on` says otherwise. Edge rows never get it.

Double dagger rule (‡): the kill restart cell, the clean restart cell and, on the edge, the catch-up cell (which contains a restart) get ‡ when the stored data behind the restart is above `restart_max_measured_gb` (80 GB by default). Stored data is the tier's own: the edge's cut, the region's cut, hq's full retention. A footnote is printed under each table that has one (\u2020 first, then ‡). A straight line fitted up to the largest measured point says little about terabytes.

Edge catch-up is the smallest of four limits: the uplink; the broker drain (`drain_mb_s`); the CPU-bound read rate (spare CPU after the edge's steady intake and reads, divided by the read figure); and the upstream intake, the rate the region can take from this one edge while its other edges keep sending their steady stream (smallest of the region link share, `ingest_mb_s_max` less the other edges' stream, and the region's spare write CPU plus this edge's own stream). The binding limit column names the smallest.

MB means 1e6 bytes and GB means 1e9 bytes throughout. Tier assumptions live in
`tiers.json`, not in the candidate files.
