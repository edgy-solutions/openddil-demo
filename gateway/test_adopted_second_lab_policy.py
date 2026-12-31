"""The second lab's adopted first-dimension policy file loads with the vendored library.

The second lab adopted this first-dimension policy file on 19 December. It carries
`widen_roles` and `holder_widen_roles`. A vendored library older than contracts
ee5bd3b refuses one of them (a21d3d1 refuses `holder_widen_roles`, 9855f2a refuses
`widen_roles`). So this test fails if the vendored copy slips back below ee5bd3b.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "testdata" / "policy-first-dimension.second-lab-holder-scoped.json"
FIXTURE_SHA256 = "d021844ac3a40513dda1a7e586f4a240374ea61c3b0b93d4fb80b7b50f5f98d6"
POLICY_ID = "urn:oid:2.25.202596141409218652962742680103443204499"

sys.path.insert(0, str(HERE / "vendor"))


def test_the_fixture_is_the_adopted_file():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256


def test_the_vendored_library_loads_it():
    from openddil_labels.policy import policy_from_data  # noqa: PLC0415

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    pol = policy_from_data(data)
    assert pol.policy_id == POLICY_ID
    assert pol.widen_roles.get("data_rights_holder") == ("rights-steward",)
    assert pol.holder_widen_roles.get("data_rights_holder") == ("holder-steward",)
    assert not pol.widen_roles.get("nation")
    assert not pol.holder_widen_roles.get("nation")
