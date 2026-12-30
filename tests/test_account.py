"""Tests for resetting account-bound record fields."""

import copy

from helpers import rec

from account import reset_account_fields


def test_account_fields_are_reset_and_others_kept():
    bound = {
        "remoteMcpServersConfig": [{"uuid": "u", "name": "Drive"}],
        "enabledMcpTools": {"u:read": True},
        "envScopeId": "env",
        "startedFromEnvironmentId": "env",
        "bridgeSessionIds": ["b"],
    }
    kept = rec(1, title="Renamed", titleSource="user", prior=[7], permissionMode="auto", someFutureField={"a": 1})
    source = {**kept, **bound}
    before = copy.deepcopy(source)

    out, reset = reset_account_fields(source)

    assert out == {**kept, "remoteMcpServersConfig": []}
    assert set(reset) == set(bound)
    assert source == before


def test_nothing_to_reset():
    source = rec(1, remoteMcpServersConfig=[], enabledMcpTools={})
    out, reset = reset_account_fields(source)
    assert out == rec(1, remoteMcpServersConfig=[])
    assert reset == []
