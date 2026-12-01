from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import app as http_app
import mcp_server.server as mcp_server
from core.config import MemoryNamespaceConfigurationError
from core.memory_erasure import AmbiguousMemoryUUID, CLEAR_ALL_CONFIRMATION


@pytest.mark.parametrize("value", ["not-a-uuid", " " + str(uuid4()), str(uuid4()).replace("-", "")])
def test_http_delete_request_rejects_noncanonical_uuid(value):
    with pytest.raises(ValidationError):
        http_app.DeleteRequest(uuid=value)


def test_http_delete_request_rejects_truthy_non_boolean_hard_value():
    with pytest.raises(ValidationError):
        http_app.DeleteRequest(uuid=str(uuid4()), hard="false")


@pytest.mark.asyncio
async def test_http_and_mcp_delete_share_owner_guard_and_response(monkeypatch):
    captured = []
    object_uuid = str(uuid4())
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")
    monkeypatch.delenv("FRACTAL_ALLOW_HARD_DELETE", raising=False)

    async def fake_graphiti():
        return SimpleNamespace(driver=object())

    async def fake_delete(graphiti, *, uuid, owner, hard):
        captured.append((uuid, owner, hard))
        return True

    monkeypatch.setattr(http_app, "get_graphiti_dep", fake_graphiti)
    monkeypatch.setattr(http_app, "delete_owned_episode", fake_delete)
    monkeypatch.setattr(mcp_server, "_get_graphiti", fake_graphiti)
    monkeypatch.setattr(mcp_server, "delete_owned_episode", fake_delete)

    http_result = await http_app.delete_node(http_app.DeleteRequest(uuid=object_uuid))
    mcp_result = await mcp_server._tool_call("memory.delete", {"uuid": object_uuid})

    assert http_result == mcp_result == {
        "status": "ok",
        "deleted": True,
        "mode": "soft",
    }
    assert captured == [
        (object_uuid, "configured-owner", False),
        (object_uuid, "configured-owner", False),
    ]


@pytest.mark.asyncio
async def test_http_ambiguous_uuid_maps_to_conflict(monkeypatch):
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")

    async def fake_graphiti():
        return SimpleNamespace(driver=object())

    async def fake_delete(*args, **kwargs):
        raise AmbiguousMemoryUUID("UUID is ambiguous; no deletion was performed")

    monkeypatch.setattr(http_app, "get_graphiti_dep", fake_graphiti)
    monkeypatch.setattr(http_app, "delete_owned_episode", fake_delete)
    with pytest.raises(HTTPException) as raised:
        await http_app.delete_node(http_app.DeleteRequest(uuid=str(uuid4())))
    assert raised.value.status_code == 409


@pytest.mark.asyncio
async def test_mcp_delete_rejects_non_boolean_hard_before_graph_access(monkeypatch):
    async def should_not_open_graph():
        raise AssertionError("invalid request must fail before graph access")

    monkeypatch.setattr(mcp_server, "_get_graphiti", should_not_open_graph)
    with pytest.raises(ValueError, match="hard must be a boolean"):
        await mcp_server._tool_call(
            "memory.delete", {"uuid": str(uuid4()), "hard": "false"}
        )


@pytest.mark.asyncio
async def test_hard_delete_gate_is_shared_and_remains_disabled_by_default(monkeypatch):
    monkeypatch.delenv("FRACTAL_ALLOW_HARD_DELETE", raising=False)

    async def should_not_open_graph():
        raise AssertionError("disabled hard delete must not connect to graph")

    monkeypatch.setattr(http_app, "get_graphiti_dep", should_not_open_graph)
    monkeypatch.setattr(mcp_server, "_get_graphiti", should_not_open_graph)
    with pytest.raises(HTTPException) as http_raised:
        await http_app.delete_node(http_app.DeleteRequest(uuid=str(uuid4()), hard=True))
    with pytest.raises(PermissionError, match="hard delete is disabled"):
        await mcp_server._tool_call(
            "memory.delete", {"uuid": str(uuid4()), "hard": True}
        )
    assert http_raised.value.status_code == 403


@pytest.mark.asyncio
async def test_http_and_mcp_clear_all_share_flag_confirmation_scope_and_response(monkeypatch):
    captured = []
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")

    async def fake_graphiti():
        return SimpleNamespace(driver=object())

    async def fake_clear(graphiti, *, owner):
        captured.append(owner)
        return 2

    monkeypatch.setattr(http_app, "get_graphiti_dep", fake_graphiti)
    monkeypatch.setattr(http_app, "clear_owned_episodes", fake_clear)
    monkeypatch.setattr(mcp_server, "_get_graphiti", fake_graphiti)
    monkeypatch.setattr(mcp_server, "clear_owned_episodes", fake_clear)

    http_result = await http_app.clear_memory(CLEAR_ALL_CONFIRMATION)
    mcp_result = await mcp_server._tool_call(
        "memory.clear_all", {"confirmation": CLEAR_ALL_CONFIRMATION}
    )

    assert http_result == mcp_result == {
        "status": "ok",
        "deleted_nodes": 2,
        "scope": "configured-owner-linked-episodes",
    }
    assert captured == ["configured-owner", "configured-owner"]


@pytest.mark.asyncio
async def test_http_clear_all_remains_disabled_by_default(monkeypatch):
    monkeypatch.delenv("FRACTAL_ALLOW_CLEAR_ALL", raising=False)

    async def should_not_open_graph():
        raise AssertionError("disabled clear-all must not connect to graph")

    monkeypatch.setattr(http_app, "get_graphiti_dep", should_not_open_graph)
    with pytest.raises(HTTPException) as raised:
        await http_app.clear_memory(CLEAR_ALL_CONFIRMATION)
    assert raised.value.status_code == 403


@pytest.mark.asyncio
async def test_mcp_clear_all_flag_and_confirmation_are_required_before_graph(monkeypatch):
    async def should_not_open_graph():
        raise AssertionError("clear-all gate must run before graph access")

    monkeypatch.setattr(mcp_server, "_get_graphiti", should_not_open_graph)
    monkeypatch.delenv("FRACTAL_ALLOW_CLEAR_ALL", raising=False)
    with pytest.raises(PermissionError, match="clear-all is disabled"):
        await mcp_server._tool_call(
            "memory.clear_all", {"confirmation": CLEAR_ALL_CONFIRMATION}
        )

    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    with pytest.raises(ValueError, match="confirmation"):
        await mcp_server._tool_call("memory.clear_all", {"confirmation": "no"})


@pytest.mark.asyncio
async def test_bulk_ambiguity_is_conflict_in_http_and_error_in_mcp(monkeypatch):
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")

    async def fake_graphiti():
        return SimpleNamespace(driver=object())

    async def ambiguous(*args, **kwargs):
        raise AmbiguousMemoryUUID("UUID ambiguity detected; no episodes were deleted")

    monkeypatch.setattr(http_app, "get_graphiti_dep", fake_graphiti)
    monkeypatch.setattr(http_app, "clear_owned_episodes", ambiguous)
    monkeypatch.setattr(mcp_server, "_get_graphiti", fake_graphiti)
    monkeypatch.setattr(mcp_server, "clear_owned_episodes", ambiguous)

    with pytest.raises(HTTPException) as http_raised:
        await http_app.clear_memory(CLEAR_ALL_CONFIRMATION)
    with pytest.raises(ValueError, match="no episodes were deleted"):
        await mcp_server._tool_call(
            "memory.clear_all", {"confirmation": CLEAR_ALL_CONFIRMATION}
        )
    assert http_raised.value.status_code == 409


def test_mcp_clear_all_tool_is_discoverable_with_exact_confirmation_schema():
    tool = next(item for item in mcp_server.TOOLS if item.name == "memory.clear_all")
    assert tool.input_schema["required"] == ["confirmation"]
    assert tool.input_schema["properties"]["confirmation"]["const"] == CLEAR_ALL_CONFIRMATION
    assert "не полная очистка графа" in tool.description


@pytest.mark.asyncio
async def test_invalid_namespace_configuration_fails_before_http_or_mcp_graph_access(monkeypatch):
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")

    def invalid_groups():
        raise MemoryNamespaceConfigurationError(
            "invalid memory namespace configuration: PERSONAL_GROUP_ID conflicts with reserved namespace 'imports'"
        )

    async def should_not_open_graph():
        raise AssertionError("invalid namespace must fail before graph access")

    monkeypatch.setattr(http_app, "permitted_memory_group_ids", invalid_groups)
    monkeypatch.setattr(mcp_server, "permitted_memory_group_ids", invalid_groups)
    monkeypatch.setattr(http_app, "get_graphiti_dep", should_not_open_graph)
    monkeypatch.setattr(mcp_server, "_get_graphiti", should_not_open_graph)

    with pytest.raises(HTTPException) as http_raised:
        await http_app.clear_memory(CLEAR_ALL_CONFIRMATION)
    with pytest.raises(ValueError, match="reserved namespace"):
        await mcp_server._tool_call(
            "memory.clear_all", {"confirmation": CLEAR_ALL_CONFIRMATION}
        )
    assert http_raised.value.status_code == 503
