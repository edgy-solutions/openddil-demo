# Bloblang golden files: sim-dis-mapping.yaml

Characterisation tests. Each case pins what `dynamic-mappings/sim-dis-mapping.yaml`
(resource `sim_dis_mapping`) produces today under Redpanda Connect 4.91.0 (the goldens are unchanged on Bento 1.23.0), so that a move to
another engine (Bento) can be checked case by case. They record behaviour, not intent: where an
output looks wrong the case README says so.

    ./run.sh                              # verify, pinned Bento 1.23.0 fetched into .bin/ (sha256-checked)
    ./run.sh --bless                      # regenerate goldens (Connect only; the goldens were blessed with it), then READ the diff
    ./run.sh --case es-sparse             # one case
    ./run.sh --bin /path/to/bento         # same suite on a local binary (flavour inferred from the name,
                                          #   or --flavour connect|bento; env GOLDEN_BIN / GOLDEN_FLAVOUR)

Needs bash, python3 and, the first time, curl and sha256sum (or shasum). The fetched tarball is
verified against a pinned sha256 per os/arch (linux and darwin, amd64 and arm64) before it is
extracted; any other platform or version fails closed.

## Case layout

`cases/<name>/{input.json, expected.json, README}` plus optional `meta.json` (string-to-string
metadata set before the mapping, e.g. `declared_originator`), `ontology/` (files that replace the
frozen ones for that case only) and `drops` (expects no output; none uses it).

- **Output is `{"doc", "meta", "error"}`.** The mapping sets `label_source`, `label_declaration_id`,
  `label_declared_under` and `label_dims` as metadata, so output metadata is part of the golden.
  Input metadata (`declared_*`) also passes through to the output metadata. `error` is present
  only when the mapping failed.
- **Masked fields.** Only `event_id` (`uuid_v4()`) and `provenance.ingest_time` (`now()`), each
  checked for shape first (UUID v4, RFC 3339). Nothing else is masked: `sample_time` and
  `valid_at` come from the input here.
- **No dropped-message case.** No branch deletes the whole message (`deleted()` only removes fields).

## Frozen ontology

The mapping reads two files by absolute path. They are copied here so that the goldens test the
mapping, not the shipped ontology. The runner runs a temp copy of the mapping with `/ontology/`
rewritten to `ontology/` here; the mapping itself is never changed.

| File | Source | Commit | sha256 |
|---|---|---|---|
| `ontology/dis_entity_types.yaml` | openddil-contracts `ontology/dis_entity_types.yaml` | 0bdb19a | 27adb39ee74e6b43c0668495eba37ac14f170b925f8d5177bcaa130f64130c7e |
| `ontology/releasability.yaml` | this repo (the demo overlay) `ontology/releasability.yaml` | 33ca635 | 78edc3cceb94bdf98f8a7e9a1faf196c9e7e569fa9ff5d1ed8d32cc5acacb8be |

At runtime the container assembles `/ontology` from contracts plus the demo overlay; these are the
two sides. The mapping reads no other ontology file. Refresh (then re-bless and read the diff):

    git -C ../openddil-contracts show <commit>:ontology/dis_entity_types.yaml > tests/bloblang-golden/ontology/dis_entity_types.yaml
    git show HEAD:ontology/releasability.yaml > tests/bloblang-golden/ontology/releasability.yaml

The frozen `releasability.yaml` leaves `default_originator_nation` null, so the two `file_default`
cases carry their own `ontology/releasability.yaml` with it set to BDR.

## Bento CLI finding

`bento -r M run H` drops the resources silently (the failure only shows as "processor resource ...
was not found"). Use `bento -r M -c H` (what run.sh does) or `bento run -r M H`. Connect: `run -r M H`.

## Case count

26 cases, counted by branch: 10 label-precedence cases on Entity State (file row, declaration,
minimal declaration, sidecar stamp, file default, stamp over default, unlabelled, lookup failed with
and without a row, declaration without releasable), 11 Entity State content cases (health, power,
status, kills, force, condition, sensor and launcher deployment signals, unknown type), 1 sparse
input, and 4 Remove Entity cases (file row, declaration, stamp, unlabelled). Above the usual 12-20
because the label order has six paths and the appearance block has many arms.
