"""The accounts the realm file carries without a credential arrive disabled.

Run: `python3 -m pytest -q policy/test_realm_accounts.py` from openddil-demo/.

`maintainer.atlantia`, `autocheck-filer` and `autocheck-chooser` carry no
credential and no `home_tiers` in realm-openddil.json. They are imported
disabled, and the holder of the deployment supplies each one's credential
by hand and enables it; see realm-openddil.README.md.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

REALM = Path(__file__).resolve().parent / "realm-openddil.json"
NO_CREDENTIAL = ("maintainer.atlantia", "autocheck-filer", "autocheck-chooser")


def _users():
    # The tier clients are filled in at deploy time; the placeholder line is
    # not JSON, so it is dropped before parsing.
    text = "\n".join(
        line for line in REALM.read_text().splitlines()
        if line.strip() != "__TIER_CLIENTS__"
    )
    return {u["username"]: u for u in json.loads(text)["users"]}


@pytest.mark.parametrize("username", NO_CREDENTIAL)
def test_an_account_without_a_credential_arrives_disabled(username):
    user = _users()[username]
    assert user["enabled"] is False
    assert "credentials" not in user
    assert "home_tiers" not in user.get("attributes", {})


def test_every_other_account_stays_enabled():
    others = {n: u for n, u in _users().items() if n not in NO_CREDENTIAL}
    assert others
    assert all(u["enabled"] is True for u in others.values())
