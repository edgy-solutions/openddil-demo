"""The sign-in state answer and a role that is not text.

The answer carries the subject's role and one affordance worked out from it.
A role that is a list or a mapping cannot be looked up in the configured
list at all: before this was handled, the lookup raised and the browser got
no sign-in state. With no list configured, or for a number or a boolean, the
value went to the browser as the PDP gave it.

Here every such role is answered as null and offers nothing, and one line
gives its type and length and never its content.
"""
from __future__ import annotations

import json
import logging

import pytest

from test_oidc import key, mint, oidc  # noqa: F401  (fixtures)
from test_pep_resolve_affordance import _me, configured  # noqa: F401

MARK = "zq-marker-17"

# name -> (the role the PDP answers with, the shape the line must give,
#          text that must not be in any log line or in the answer)
NOT_TEXT = {
    "list": (["supervisor", MARK], "list of length 2", (MARK,)),
    "list-of-one": (["supervisor"], "list of length 1", ("['super", "supervisor")),
    "dict": ({MARK: "supervisor"}, "dict of length 1", (MARK, "supervisor")),
    "int": (90817, "int", ("90817",)),
    "float": (908.25, "float", ("908.25",)),
    "true": (True, "bool", ("role=True",)),
    "null": (None, "NoneType", ("role=None",)),
}


def _lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("AUTH ME subject=")]


@pytest.mark.parametrize("name", sorted(NOT_TEXT))
def test_a_role_that_is_not_text_is_answered_as_null(
        oidc, key, monkeypatch, configured, caplog, name):
    role, shape, absent = NOT_TEXT[name]
    caplog.set_level(logging.DEBUG)
    body = _me(configured, oidc, key, monkeypatch, role)
    assert body["role"] is None
    assert body["may_resolve_discrepancy"] is False
    assert body["authenticated"] is True and body["nations"] == ["ATL"]
    assert _lines(caplog) == [
        f"AUTH ME subject={body['subject']} role: expected text, got {shape}"]
    for word in absent:
        assert word not in caplog.text
        assert word not in json.dumps(body)


@pytest.mark.parametrize("name", sorted(NOT_TEXT))
def test_the_same_with_no_resolve_roles_configured(
        oidc, key, monkeypatch, configured, name):
    """With an empty list the lookup is never reached, so nothing raised and
    the value itself went out."""
    role, _shape, _absent = NOT_TEXT[name]
    monkeypatch.setattr(configured, "CM_RESOLVE_ROLES", frozenset())
    body = _me(configured, oidc, key, monkeypatch, role)
    assert body["role"] is None
    assert body["may_resolve_discrepancy"] is False


def test_a_list_holding_an_allowed_role_is_not_that_role(
        oidc, key, monkeypatch, configured):
    assert _me(configured, oidc, key, monkeypatch,
               "supervisor")["may_resolve_discrepancy"] is True
    assert _me(configured, oidc, key, monkeypatch,
               ["supervisor"])["may_resolve_discrepancy"] is False


@pytest.mark.parametrize("role", ["supervisor", "observer", ""])
def test_a_text_role_is_answered_as_before(
        oidc, key, monkeypatch, configured, caplog, role):
    caplog.set_level(logging.DEBUG)
    body = _me(configured, oidc, key, monkeypatch, role)
    assert body["role"] == role
    assert body["may_resolve_discrepancy"] is (role == "supervisor")
    assert _lines(caplog) == []


@pytest.mark.parametrize("name", sorted(NOT_TEXT))
def test_the_line_is_written_as_a_warning(
        oidc, key, monkeypatch, configured, caplog, name):
    """Read at the level the gateway runs at, the line is still there."""
    caplog.set_level(logging.DEBUG)
    _me(configured, oidc, key, monkeypatch, NOT_TEXT[name][0])
    levels = [(r.levelname, r.name) for r in caplog.records
              if r.getMessage().startswith("AUTH ME subject=")]
    assert levels == [("WARNING", "pep")]
