# Label fixtures: where they come from

These four files are byte-exact copies of the golden vectors and the example
policy in the contracts repository's label library, at contracts commit
`9855f2a`. They are the truth that `dynamic-mappings/label-stamp.yaml` must
reproduce, and `tests/test_label_stamp_blobl.py` runs every one of them through
the Bloblang maps. Do not edit them here: regenerate them in the contracts
repository and copy them over, then update the hashes below. A test checks
each hash.

Each line below names the file, its source path in the contracts repository,
the commit and the sha256 of the bytes.

- lk2.json: source lib/python/openddil_labels/vectors/lk2.json, contracts commit 9855f2a, sha256 46282ff48e733c1a4f3158539cae977943cb9b32f7f578f4f41d203cc75f5ed7
- lk1.json: source lib/python/openddil_labels/vectors/lk1.json, contracts commit 9855f2a, sha256 f7d8075fb8fd674bad470b737d990c4566dd8d170ffbd3fd86434d300cd5db48
- first_dimension_chain.json: source lib/python/openddil_labels/vectors/first_dimension_chain.json, contracts commit 9855f2a, sha256 23d8bb60760c3cf1da132c1a603f7bb6c2152a0b1c424099be67f66dc3f2f853
- policy-first-dimension.yaml: source lib/python/openddil_labels/vectors/policy-first-dimension.yaml, contracts commit 9855f2a, sha256 1859ece787443657a29bf219e1024dfb04d8aca99ffafa8bc8dbd1b58aab206c

`policy-hierarchical-test.yaml` is not a copy: it is a test-only policy written
in this repository (nation plus one hierarchical dimension with an invented
vocabulary). Its expected keys in `tests/test_label_stamp_blobl.py` were computed
with the contracts library's `stamp` at fbab484; none has an absent release, so
they are unchanged at 9855f2a.
