# Vendored: openddil_labels

- Repo: openddil-contracts
- Path: lib/python/openddil_labels/
- Commit: a21d3d1 on branch `lib/site-declaration-door` (not yet merged). It holds
  35c73bd (the site declaration door) and 9855f2a (PR #70: an absent release stamps as [],
  ruled 9 December). Every file below is byte-equal to it.

Byte copies. Do not edit here; change the library and re-copy.

The `vectors/` directory is not copied. The gateway never calls `load_policy`,
so the library's lazy yaml import is never reached.

sha256 of each file in `vendor/openddil_labels/`:

- __init__.py 81fcc536eda232160bf3581210e46184a09ac4a331a3a827f6783d49cce1562e
- admission.py 7da2c36c4544a65602597b4ee6aa0f45d52490ae7d63c172cfd652f1a65ab861
- door.py 588b18e4f3e9b45658139087f4feede5846c599cc2d1ba4b101ddfa83cf6a8d1
- downgrade.py 928e15b7fc03e504d24d12d6114cb410e290f950504ab12ce0802aa1e0811dfa
- lk1.py 3326d7bb31d54ba9a38f0401a003a9b69ff619c6085074c69bd0661fa2a747d7
- lk2.py c5e649e37ea0f503e761857c508dcb1b2cfd4cfebb3321c2af6d92722f118109
- model.py 4baf20f5e35b9029d65693f49e340ed06eaabadb366bf44a91e9cbf22e6d07dd
- pdp.py 7da2b1ddda70da1542752c5c27b9d65540350e26fc1c42a01aabd2df4c314270
- policy.py aec4b432ce5c42d3744a070fd1293314569fc0740bcd455ee6253fd880ffbdea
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
