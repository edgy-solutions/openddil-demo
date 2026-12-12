# Vendored: openddil_labels

- Repo: openddil-contracts
- Path: lib/python/openddil_labels/
- Commit: 9855f2a on branch `lib/openddil-labels-policy` (PR #70, not yet merged).
  Only `stamp.py` changed since fb8777a: an absent release stamps as [] (ruled 9 December).

Byte copies. Do not edit here; change the library and re-copy.

The `vectors/` directory is not copied. The gateway never calls `load_policy`,
so the library's lazy yaml import is never reached.

sha256 of each file in `vendor/openddil_labels/`:

- __init__.py ffb9b3ea890ed2c47878c69fd4c29c0cc30a3842535fe602ddde609d751b9a9f
- admission.py 7da2c36c4544a65602597b4ee6aa0f45d52490ae7d63c172cfd652f1a65ab861
- downgrade.py 928e15b7fc03e504d24d12d6114cb410e290f950504ab12ce0802aa1e0811dfa
- lk1.py 3326d7bb31d54ba9a38f0401a003a9b69ff619c6085074c69bd0661fa2a747d7
- lk2.py c5e649e37ea0f503e761857c508dcb1b2cfd4cfebb3321c2af6d92722f118109
- model.py 4baf20f5e35b9029d65693f49e340ed06eaabadb366bf44a91e9cbf22e6d07dd
- pdp.py 7da2b1ddda70da1542752c5c27b9d65540350e26fc1c42a01aabd2df4c314270
- policy.py e0fada6fb2e68734e36573ec4130d40f9635f96238f5e5d2ea04379fa5b59037
- rollup.py 62f3f07e951b4fb94eb85606470d9beeae5852b524b1e09738bf4cf846504fa5
- rollup_vectors.py 4fa8a974b4bba2ab15939dab65cdd7466fd995f4f5e57b5f70b49f7ab9ded862
- stamp.py 86cb0aa8120ff56f69011c0e677582a5474d9da9233b250d5f0200d2e119fd8d

## Test fixtures

- `testdata/first_dimension_chain.json`: a byte copy of
  `vectors/first_dimension_chain.json`, sha256
  23d8bb60760c3cf1da132c1a603f7bb6c2152a0b1c424099be67f66dc3f2f853.
- `testdata/policy-first-dimension.json`: the document of
  `vectors/policy-first-dimension.yaml` (sha256
  1859ece787443657a29bf219e1024dfb04d8aca99ffafa8bc8dbd1b58aab206c), converted
  once to JSON with the library's own yaml loader. The JSON's sha256 is
  96798484d4fc3744e327df97a8b5f32661e941980893a73e1635dbba592755ff. The
  conversion is not part of the gateway.
