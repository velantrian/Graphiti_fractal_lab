"""Regression tests for owner/group-scoped HTTP and MCP memory deletion.

All graph records are synthetic and this module is admitted only by the disposable
Neo4j fixture in tests/integration/conftest.py.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from core.config import get_config

TEST_TOKEN = "erasure-safety-test-token"


@pytest_asyncio.fixture
async def erasure_api_client(isolated_graph, monkeypatch):
    monkeypatch.setenv("FRACTAL_API_TOKEN", TEST_TOKEN)
    monkeypatch.setenv("FRACTAL_USER_ID", f"erasure-owner-{uuid4().hex}")
    monkeypatch.delenv("FRACTAL_ALLOW_HARD_DELETE", raising=False)
    monkeypatch.delenv("FRACTAL_ALLOW_CLEAR_ALL", raising=False)

    import app as app_module

    app = app_module.app
    get_graphiti_dep = app_module.get_graphiti_dep

    async def override_graphiti():
        return isolated_graph

    # The delete/clear handlers call this global directly, so dependency_overrides alone
    # does not intercept those calls. Keep both seams patched for direct and Depends use.
    monkeypatch.setattr(app_module, "get_graphiti_dep", override_graphiti)
    app.dependency_overrides[get_graphiti_dep] = override_graphiti
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    ) as client:
        yield client
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def synthetic_graph(isolated_graph):
    created_uuids: list[str] = []
    created_owners: set[str] = set()
    driver = isolated_graph.driver

    async def create_episode(*, owner: str, group_id: str, object_uuid: str | None = None) -> str:
        value = object_uuid or str(uuid4())
        created_uuids.append(value)
        created_owners.add(owner)
        await driver.execute_query(
            """
            MERGE (u:User {user_id:$owner})
            CREATE (e:Episodic {
                uuid:$uuid,
                group_id:$group_id,
                content:'synthetic erasure fixture',
                source_description:'synthetic regression test'
            })
            MERGE (u)-[:AUTHORED]->(e)
            """,
            owner=owner,
            uuid=value,
            group_id=group_id,
        )
        return value

    async def create_unowned_episode(*, group_id: str, object_uuid: str | None = None) -> str:
        value = object_uuid or str(uuid4())
        created_uuids.append(value)
        await driver.execute_query(
            """
            CREATE (:Episodic {
                uuid:$uuid,
                group_id:$group_id,
                content:'synthetic orphan episode',
                source_description:'synthetic regression test without authorship'
            })
            """,
            uuid=value,
            group_id=group_id,
        )
        return value

    async def create_entity(*, group_id: str, object_uuid: str | None = None) -> str:
        value = object_uuid or str(uuid4())
        created_uuids.append(value)
        await driver.execute_query(
            """
            CREATE (:Entity {
                uuid:$uuid,
                group_id:$group_id,
                name:'Synthetic entity',
                summary:'synthetic regression fixture'
            })
            """,
            uuid=value,
            group_id=group_id,
        )
        return value

    async def states(object_uuid: str) -> list[dict]:
        result = await driver.execute_query(
            """
            MATCH (n {uuid:$uuid})
            RETURN labels(n) AS labels,
                   n.group_id AS group_id,
                   coalesce(n.deleted,false) AS deleted
            """,
            uuid=object_uuid,
        )
        return [dict(row) for row in result.records]

    yield SimpleNamespace(
        create_episode=create_episode,
        create_unowned_episode=create_unowned_episode,
        create_entity=create_entity,
        states=states,
    )

    if created_uuids:
        await driver.execute_query(
            "MATCH (n) WHERE n.uuid IN $uuids DETACH DELETE n",
            uuids=list(set(created_uuids)),
        )
    if created_owners:
        await driver.execute_query(
            "MATCH (u:User) WHERE u.user_id IN $owners AND NOT (u)-[:AUTHORED]->() DELETE u",
            owners=sorted(created_owners),
        )


def _configured_group(name: str) -> str:
    return getattr(get_config().memory, f"{name}_group_id")


@pytest.mark.asyncio
async def test_http_does_not_delete_allowed_group_episode_without_authorship(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    orphan_uuid = await synthetic_graph.create_unowned_episode(
        group_id=_configured_group("knowledge")
    )

    response = await erasure_api_client.post("/delete", json={"uuid": orphan_uuid})

    assert response.status_code == 200
    assert response.json()["status"] == "not_found"
    assert response.json()["deleted"] is False
    assert (await synthetic_graph.states(orphan_uuid))[0]["deleted"] is False


@pytest.mark.asyncio
async def test_http_soft_delete_is_limited_to_unique_owned_episodes_in_configured_groups(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    allowed_group = _configured_group("knowledge")
    owned_uuid = await synthetic_graph.create_episode(owner=owner, group_id=allowed_group)
    foreign_group_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=f"foreign-{uuid4().hex}"
    )
    foreign_owner_uuid = await synthetic_graph.create_episode(
        owner=f"other-owner-{uuid4().hex}", group_id=allowed_group
    )
    non_episode_uuid = await synthetic_graph.create_entity(group_id=allowed_group)
    missing_uuid = str(uuid4())

    owned = await erasure_api_client.post("/delete", json={"uuid": owned_uuid})
    assert owned.status_code == 200
    assert owned.json()["deleted"] is True
    assert (await synthetic_graph.states(owned_uuid))[0]["deleted"] is True

    for object_uuid in (foreign_group_uuid, foreign_owner_uuid, non_episode_uuid, missing_uuid):
        response = await erasure_api_client.post("/delete", json={"uuid": object_uuid})
        assert response.status_code == 200
        assert response.json()["status"] == "not_found"
        assert response.json()["deleted"] is False

    assert (await synthetic_graph.states(foreign_group_uuid))[0]["deleted"] is False
    assert (await synthetic_graph.states(foreign_owner_uuid))[0]["deleted"] is False
    assert (await synthetic_graph.states(non_episode_uuid))[0]["labels"] == ["Entity"]


@pytest.mark.asyncio
async def test_http_rejects_ambiguous_uuid_without_mutating_either_node(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    object_uuid = str(uuid4())
    await synthetic_graph.create_episode(
        owner=owner,
        group_id=_configured_group("knowledge"),
        object_uuid=object_uuid,
    )
    await synthetic_graph.create_entity(
        group_id=_configured_group("knowledge"),
        object_uuid=object_uuid,
    )

    response = await erasure_api_client.post("/delete", json={"uuid": object_uuid})
    assert response.status_code == 409
    nodes = await synthetic_graph.states(object_uuid)
    assert len(nodes) == 2
    assert sorted(node["labels"] for node in nodes) == [["Entity"], ["Episodic"]]
    assert all(node["deleted"] is False for node in nodes)


@pytest.mark.asyncio
async def test_http_hard_delete_requires_flag_and_only_removes_owned_episode(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    object_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("project")
    )

    denied = await erasure_api_client.post("/delete", json={"uuid": object_uuid, "hard": True})
    assert denied.status_code == 403
    assert len(await synthetic_graph.states(object_uuid)) == 1

    monkeypatch.setenv("FRACTAL_ALLOW_HARD_DELETE", "1")
    deleted = await erasure_api_client.post("/delete", json={"uuid": object_uuid, "hard": True})
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert await synthetic_graph.states(object_uuid) == []


@pytest.mark.asyncio
async def test_mcp_delete_uses_same_owner_and_group_scope(
    isolated_graph, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    owned_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("personal")
    )
    foreign_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=f"foreign-{uuid4().hex}"
    )

    import mcp_server.server as mcp_server

    async def override_graphiti():
        return isolated_graph

    monkeypatch.setattr(mcp_server, "_get_graphiti", override_graphiti)
    owned = await mcp_server._tool_call("memory.delete", {"uuid": owned_uuid})
    foreign = await mcp_server._tool_call("memory.delete", {"uuid": foreign_uuid})

    assert owned == {"deleted": True, "mode": "soft"}
    assert foreign == {"deleted": False, "mode": "soft"}
    assert (await synthetic_graph.states(owned_uuid))[0]["deleted"] is True
    assert (await synthetic_graph.states(foreign_uuid))[0]["deleted"] is False


@pytest.mark.asyncio
async def test_clear_all_deletes_only_configured_owner_episodes_and_keeps_gate(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    allowed_one = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("personal")
    )
    allowed_two = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("experience")
    )
    foreign_group = await synthetic_graph.create_episode(
        owner=owner, group_id=f"foreign-{uuid4().hex}"
    )
    foreign_owner = await synthetic_graph.create_episode(
        owner=f"other-owner-{uuid4().hex}", group_id=_configured_group("knowledge")
    )
    non_episode = await synthetic_graph.create_entity(group_id=_configured_group("knowledge"))

    denied = await erasure_api_client.post(
        "/clear_memory", headers={"X-Fractal-Confirm": "CLEAR_ALL_MEMORY"}
    )
    assert denied.status_code == 403
    assert len(await synthetic_graph.states(allowed_one)) == 1

    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    response = await erasure_api_client.post(
        "/clear_memory", headers={"X-Fractal-Confirm": "CLEAR_ALL_MEMORY"}
    )
    assert response.status_code == 200
    assert response.json()["deleted_nodes"] == 2
    assert response.json()["scope"] == "owner-authored-episodes"

    assert await synthetic_graph.states(allowed_one) == []
    assert await synthetic_graph.states(allowed_two) == []
    assert len(await synthetic_graph.states(foreign_group)) == 1
    assert len(await synthetic_graph.states(foreign_owner)) == 1
    assert (await synthetic_graph.states(non_episode))[0]["labels"] == ["Entity"]
