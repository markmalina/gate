"""Public behavior must not drift silently, including hidden direct calls."""

import asyncio
import json
from copy import deepcopy
from unittest.mock import patch

import pytest
from app.api import mcp_routes

from . import mcp_snapshot as snap


@pytest.fixture(scope="module")
def observed(tmp_path_factory):
    def generate(label):
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.chdir(tmp_path_factory.mktemp(label))
            return asyncio.run(snap.capture())

    first = generate("first")
    assert snap.encode(first) == snap.encode(generate("second"))
    return first


def test_baseline(observed):
    assert snap.manifest(observed) == json.loads(snap.BASELINE.read_bytes())


def test_each_name_and_resource_probed_across_profiles(observed):
    names = set()
    uris = set()
    for profile in observed.values():
        catalog = snap.items(profile["tools/list"], "tools")
        assert len({tool["name"] for tool in catalog}) == len(catalog)
        names.update(tool["name"] for tool in catalog)
        uris.update(res["uri"] for res in snap.items(profile["resources/list"], "resources"))
    assert {"gate_stop_reply_sequence", "gate_queue_approved_reply_sequence"} <= names
    for name, profile in observed.items():
        assert all("read/" + uri in profile for uri in uris)
        for tool in names:
            call = profile["call/" + tool]
            if name in {"disabled", "foreign"}:
                assert call["body"].get("result", {}).get("isError") is not False
        if name != "owner":
            assert not profile["simulated_bridge_requests"]


def test_positive_reads_and_challenges(observed):
    for profile in ("read_only", "legacy", "agent", "owner"):
        inbox = observed[profile]["call/gate_list_unanswered"]["body"]["result"]
        assert inbox["isError"] is False
        assert inbox["content"] and inbox["structuredContent"]
    for key, account in (("call/gate_mtproto_saved", "RU"), ("by_saved", "BY")):
        result = observed["owner"][key]["body"]["result"]
        assert result["isError"] is False and result["structuredContent"]["account"] == account
        assert observed["agent"][key]["body"]["result"]["_meta"]["mcp/www_authenticate"]
    assert observed["legacy"]["anonymous"]["challenge"] == ["Bearer"]
    assert observed["disabled"]["initialize"]["http"] == 404


@pytest.mark.parametrize("mutation", ["scope", "default", "required"])
def test_descriptor_mutations_are_visible(observed, mutation):
    original = observed["owner"]
    record = deepcopy(original["tools/list"])
    catalog = {item["name"]: item for item in snap.items(record, "tools")}
    if mutation == "default":
        name = "gate_list_unanswered"
        catalog[name]["inputSchema"]["properties"]["limit"]["default"] += 1
    else:
        name = "gate_stop_reply_sequence"
        if mutation == "scope":
            catalog[name]["securitySchemes"][0]["scopes"] = ["gate:inbox:read"]
        else:
            catalog[name]["inputSchema"]["required"].remove("intent")
    before = snap.manifest({"owner": original})
    after = snap.manifest({"owner": {**original, "tools/list": record}})
    assert {key for key in before if before[key] != after[key]} == {"tools/list", "tool/" + name}


def test_handler_mutation_is_visible(observed):
    with patch.object(
        mcp_routes,
        "_stop_sequence_result",
        return_value={"jsonrpc": "2.0", "id": 1, "result": {"isError": False}},
    ):
        changed = asyncio.run(snap.capture(profiles=("owner",)))
    key = "call/gate_stop_reply_sequence"
    assert snap.manifest(changed)[key] != snap.manifest({"owner": observed["owner"]})[key]


def test_no_lossy_normalization():
    assert len({snap.digest(v) for v in ({}, {"a": None}, {"a": False}, {"a": ""})}) == 4
