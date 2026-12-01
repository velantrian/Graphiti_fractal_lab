from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import app as http_app
import mcp_server.server as mcp_server
from core.memory_erasure import AmbiguousMemoryUUID


@pytest.mark.parametrize("value", ["not-a-uuid", " " + str(uuid4()), str(uuid4()).replace("-", "")])
def test_http_delete_request_rejects_noncanonical_uuid(value):
    with pytest.raises(ValidationError):
        http_app.DeleteRequest(uuid=value)


def test_http_delete_request_rejects_truthy_non_boolean_hard_value():
    with pytest.raises(ValidationError):
        http_app.DeleteRequest(uuid=str(uuid4()), hard="false")


@pytest.mark.asyncio
async def test_http_delete_passes_configured_owner_to_shared_guard(monkeypatch):
    captured = {}
    object_uuid = str(uuid4())
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")
    monkeypatch.setenv("FRACTAL_ALLOW_HARD_DELETE", "1")

    async def fake_graphiti():
        return SimpleNamespace(driver=object())

    async def fake_delete(graphiti, *, uuid, owner, hard):
        captured.update(uuid=uuid, owner=owner, hard=hard)
        return True

    monkeypatch.setattr(http_app, "get_graphiti_dep", fake_graphiti)
    monkeypatch.setattr(http_app, "delete_owned_episode", fake_delete)
    result = await http_app.delete_node(http_app.DeleteRequest(uuid=object_uuid, hard=True))

    assert result == {"status": "ok", "deleted": True, "mode": "hard"}
    assert captured == {"uuid": object_uuid, "owner": "configured-owner", "hard": True}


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
async def test_mcp_delete_uses_same_guard_and_instance_owner(monkeypatch):
    captured = {}
    object_uuid = str(uuid4())
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")
    monkeypatch.delenv("FRACTAL_ALLOW_HARD_DELETE", raising=False)

    async def fake_graphiti():
        return SimpleNamespace(driver=object())

    async def fake_delete(graphiti, *, uuid, owner, hard):
        captured.update(uuid=uuid, owner=owner, hard=hard)
        return True

    monkeypatch.setattr(mcp_server, "_get_graphiti", fake_graphiti)
    monkeypatch.setattr(mcp_server, "delete_owned_episode", fake_delete)
    result = await mcp_server._tool_call("memory.delete", {"uuid": object_uuid})

    assert result == {"deleted": True, "mode": "soft"}
    assert captured == {"uuid": object_uuid, "owner": "configured-owner", "hard": False}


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
async def test_mcp_hard_delete_remains_disabled_by_default(monkeypatch):
    monkeypatch.delenv("FRACTAL_ALLOW_HARD_DELETE", raising=False)

    async def should_not_open_graph():
        raise AssertionError("disabled hard delete must not connect to graph")

    monkeypatch.setattr(mcp_server, "_get_graphiti", should_not_open_graph)
    with pytest.raises(PermissionError, match="hard delete is disabled"):
        await mcp_server._tool_call(
            "memory.delete", {"uuid": str(uuid4()), "hard": True}
        )


@pytest.mark.asyncio
async def test_http_clear_all_remains_disabled_by_default(monkeypatch):
    monkeypatch.delenv("FRACTAL_ALLOW_CLEAR_ALL", raising=False)

    async def should_not_open_graph():
        raise AssertionError("disabled clear-all must not connect to graph")

    monkeypatch.setattr(http_app, "get_graphiti_dep", should_not_open_graph)
    with pytest.raises(HTTPException) as raised:
        await http_app.clear_memory("CLEAR_ALL_MEMORY")
    assert raised.value.status_code == 403


@pytest.mark.asyncio
async def test_enabled_clear_all_calls_only_scoped_owner_helper(monkeypatch):
    captured = {}
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    monkeypatch.setenv("FRACTAL_USER_ID", "configured-owner")

    async def fake_graphiti():
        return SimpleNamespace(driver=object())

    async def fake_clear(graphiti, *, owner):
        captured["owner"] = owner
        return 2

    monkeypatch.setattr(http_app, "get_graphiti_dep", fake_graphiti)
    monkeypatch.setattr(http_app, "clear_owned_episodes", fake_clear)
    result = await http_app.clear_memory("CLEAR_ALL_MEMORY")
    assert result == {
        "status": "ok",
        "deleted_nodes": 2,
        "scope": "owner-authored-episodes",
    }
    assert captured == {"owner": "configured-owner"}
