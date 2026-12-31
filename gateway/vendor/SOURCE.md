# Vendored: openddil_labels

- Repo: openddil-contracts
- Path: lib/python/openddil_labels/
- Commit: ee5bd3b on branch `feat/holder-scoped-widening-on-site-door` (contracts
  PR #85, pushed, not yet merged; a merge of feat/holder-scoped-widening 3878c8e into
  lib/site-declaration-door 06952d7). Changed from a21d3d1: `__init__.py`, `door.py`,
  `policy.py`. The rest are byte-equal to both. Every file below is byte-equal to ee5bd3b.

Byte copies. Do not edit here; change the library and re-copy.

The `vectors/` directory is not copied. The gateway never calls `load_policy`,
so the library's lazy yaml import is never reached.

sha256 of each file in `vendor/openddil_labels/`:

- __init__.py a36b01149adca5291cea30263f2f6d06c567ee287583dddac9dcd509b8ceaee4
- admission.py 7da2c36c4544a65602597b4ee6aa0f45d52490ae7d63c172cfd652f1a65ab861
- door.py 98696cdf78b9ab611919ca613289a0d215ebff79aedb7191bb877c105551cc39
- downgrade.py 928e15b7fc03e504d24d12d6114cb410e290f950504ab12ce0802aa1e0811dfa
- lk1.py 3326d7bb31d54ba9a38f0401a003a9b69ff619c6085074c69bd0661fa2a747d7
- lk2.py c5e649e37ea0f503e761857c508dcb1b2cfd4cfebb3321c2af6d92722f118109
- model.py 4baf20f5e35b9029d65693f49e340ed06eaabadb366bf44a91e9cbf22e6d07dd
- pdp.py 7da2b1ddda70da1542752c5c27b9d65540350e26fc1c42a01aabd2df4c314270
- policy.py faab0fbd2df4a509831703e4eda80e8444bda4a3daafc1198fbefac9bc50a418
- rollup.py 62f3f07e951b4fb94eb85606470d9beeae5852b524b1e09738bf4cf846504fa5
- rollup_vectors.py 4fa8a974b4bba2ab15939dab65cdd7466fd995f4f5e57b5f70b49f7ab9ded862
- stamp.py 86cb0aa8120ff56f69011c0e677582a5474d9da9233b250d5f0200d2e119fd8d

## Test fixtures

- `testdata/first_dimension_chain.json`: a byte copy of
  `vectors/first_dimension_chain.json`, sha256
  23d8bb60760c3cf1da132c1a603f7bb6c2152a0b1c424099be67f66dc3f2f853.
- `testdata/policy-first-dimension.json`: the document of
  `vectors/policy-first-dimension.yaml` (sha256
  08c1469e4f8d0b0f1465c30497a569b129f8818f42526efe94efa8ce32bae479), converted
  once to JSON with the library's own yaml loader. The JSON's sha256 is
  d598c71ee9681b3753e7005d2867ac7fe804182ffc5041c49c911c597ca2ba05. The
  conversion is not part of the gateway.

# Vendored: dis_assign

- Repo: openddil-sensor-ingest
- Path: assign.py
- Commit: ab23fb3fcee3d3e505cb0614e3117709e16a51e7

A byte copy at `vendor/dis_assign/assign.py`, with an empty `__init__.py` beside
it. The gateway calls its `_parse_match` so that a site rule's `match` is
judged by the parser the sidecar will run. Do not edit here.

sha256 of `vendor/dis_assign/assign.py` (the digest is not listed in the
per-file form above, which the label tests read for `openddil_labels` only):
744aa8d04c8207440f09a8488d361b8897d548556ea9beed429326d11ca1b55e
