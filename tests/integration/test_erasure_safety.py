"""Regression tests for owner/group-scoped HTTP and MCP memory deletion.

All graph records are synthetic and this module is admitted only by the disposable
Neo4j fixture in tests/integration/conftest.py. Concurrency cases synchronize task
starts with asyncio.Event barriers; they do not use random sleeps. These tests exercise
selected schedules and are not a proof of global serializable erasure safety.
"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from core.config import get_config
from core.memory_erasure import clear_owned_episodes, delete_owned_episode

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

    # Direct handler calls use this global, not only dependency_overrides.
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
    created_markers: list[str] = []
    created_owners: set[str] = set()
    driver = isolated_graph.driver

    async def create_episode(
        *,
        owner: str,
        group_id: str,
        object_uuid: str | None = None,
        origin_class: str | None = "owner",
    ) -> str:
        value = object_uuid or str(uuid4())
        created_uuids.append(value)
        created_owners.add(owner)
        await driver.execute_query(
            """
            MERGE (u:User {user_id:$owner})
            CREATE (e:Episodic {
                uuid:$uuid,
                group_id:$group_id,
                origin_class:$origin_class,
                content:'synthetic erasure fixture',
                source_description:'synthetic regression test'
            })
            MERGE (u)-[:AUTHORED]->(e)
            """,
            owner=owner,
            uuid=value,
            group_id=group_id,
            origin_class=origin_class,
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

    async def create_episode_without_uuid(*, owner: str, group_id: str) -> str:
        marker = str(uuid4())
        created_markers.append(marker)
        created_owners.add(owner)
        await driver.execute_query(
            """
            MERGE (u:User {user_id:$owner})
            CREATE (e:Episodic {
                group_id:$group_id,
                origin_class:'owner',
                test_marker:$marker,
                content:'synthetic episode missing UUID',
                source_description:'synthetic regression test'
            })
            MERGE (u)-[:AUTHORED]->(e)
            """,
            owner=owner,
            group_id=group_id,
            marker=marker,
        )
        return marker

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

    async def create_taskrun(*, group_id: str) -> str:
        value = str(uuid4())
        created_uuids.append(value)
        await driver.execute_query(
            "CREATE (:TaskRun {uuid:$uuid, group_id:$group_id, task_type:'synthetic'})",
            uuid=value,
            group_id=group_id,
        )
        return value

    async def add_author(*, object_uuid: str, owner: str) -> None:
        created_owners.add(owner)
        await driver.execute_query(
            """
            MERGE (u:User {user_id:$owner})
            WITH u
            MATCH (e:Episodic {uuid:$uuid})
            MERGE (u)-[:AUTHORED]->(e)
            """,
            owner=owner,
            uuid=object_uuid,
        )

    async def states(object_uuid: str) -> list[dict]:
        result = await driver.execute_query(
            """
            MATCH (n {uuid:$uuid})
            RETURN labels(n) AS labels,
                   n.group_id AS group_id,
                   n.origin_class AS origin_class,
                   coalesce(n.deleted,false) AS deleted
            """,
            uuid=object_uuid,
        )
        return [dict(row) for row in result.records]

    async def authors(object_uuid: str) -> list[str]:
        result = await driver.execute_query(
            """
            MATCH (u:User)-[:AUTHORED]->(e:Episodic {uuid:$uuid})
            RETURN DISTINCT u.user_id AS user_id
            ORDER BY user_id
            """,
            uuid=object_uuid,
        )
        return [row["user_id"] for row in result.records]

    yield SimpleNamespace(
        create_episode=create_episode,
        create_unowned_episode=create_unowned_episode,
        create_episode_without_uuid=create_episode_without_uuid,
        create_entity=create_entity,
        create_taskrun=create_taskrun,
        add_author=add_author,
        states=states,
        authors=authors,
    )

    if created_uuids:
        await driver.execute_query(
            "MATCH (n) WHERE n.uuid IN $uuids DETACH DELETE n",
            uuids=list(set(created_uuids)),
        )
    if created_markers:
        await driver.execute_query(
            "MATCH (n) WHERE n.test_marker IN $markers DETACH DELETE n",
            markers=list(set(created_markers)),
        )
    if created_owners:
        await driver.execute_query(
            "MATCH (u:User) WHERE u.user_id IN $owners AND NOT (u)-[:AUTHORED]->() DELETE u",
            owners=sorted(created_owners),
        )


def _configured_group(name: str) -> str:
    return getattr(get_config().memory, f"{name}_group_id")


async def _event_barrier(parties: int):
    """Return a no-delay barrier for coordinating real async database operations."""
    ready = 0
    lock = asyncio.Lock()
    released = asyncio.Event()

    async def wait():
        nonlocal ready
        async with lock:
            ready += 1
            if ready == parties:
                released.set()
        await released.wait()

    return wait


@pytest.mark.asyncio
async def test_http_does_not_delete_allowed_group_orphan_episode(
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

    repeated = await erasure_api_client.post("/delete", json={"uuid": owned_uuid})
    assert repeated.status_code == 200
    assert repeated.json() == {
        "status": "not_found",
        "deleted": False,
        "mode": "soft",
    }

    for object_uuid in (foreign_group_uuid, foreign_owner_uuid, non_episode_uuid, missing_uuid):
        response = await erasure_api_client.post("/delete", json={"uuid": object_uuid})
        assert response.status_code == 200
        assert response.json()["status"] == "not_found"
        assert response.json()["deleted"] is False

    assert (await synthetic_graph.states(foreign_group_uuid))[0]["deleted"] is False
    assert (await synthetic_graph.states(foreign_owner_uuid))[0]["deleted"] is False
    assert (await synthetic_graph.states(non_episode_uuid))[0]["labels"] == ["Entity"]


@pytest.mark.asyncio
async def test_mixed_owner_episode_fails_closed_for_single_delete_and_clear_all(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    co_owner = f"co-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    group_id = _configured_group("knowledge")
    mixed_uuid = await synthetic_graph.create_episode(owner=owner, group_id=group_id)
    await synthetic_graph.add_author(object_uuid=mixed_uuid, owner=co_owner)
    safe_uuid = await synthetic_graph.create_episode(owner=owner, group_id=group_id)

    single = await erasure_api_client.post("/delete", json={"uuid": mixed_uuid})
    assert single.status_code == 200
    assert single.json()["deleted"] is False
    assert (await synthetic_graph.states(mixed_uuid))[0]["deleted"] is False

    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    bulk = await erasure_api_client.post(
        "/clear_memory", headers={"X-Fractal-Confirm": "CLEAR_ALL_MEMORY"}
    )
    assert bulk.status_code == 200
    assert bulk.json()["deleted_nodes"] == 1
    assert await synthetic_graph.states(safe_uuid) == []
    assert (await synthetic_graph.states(mixed_uuid))[0]["deleted"] is False
    assert await synthetic_graph.authors(mixed_uuid) == sorted([owner, co_owner])


@pytest.mark.asyncio
async def test_imported_agent_derived_system_and_legacy_episode_policy(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    configured_group = _configured_group("knowledge")
    imported = await synthetic_graph.create_episode(
        owner=owner, group_id="imports", origin_class="untrusted"
    )
    misbucketed_import = await synthetic_graph.create_episode(
        owner=owner, group_id=configured_group, origin_class="untrusted"
    )
    system_episode = await synthetic_graph.create_episode(
        owner=owner, group_id=configured_group, origin_class="system"
    )
    legacy_episode = await synthetic_graph.create_episode(
        owner=owner, group_id=configured_group, origin_class=None
    )
    derived_episode = await synthetic_graph.create_episode(
        owner=owner, group_id=configured_group, origin_class="agent_derived"
    )

    for object_uuid in (imported, misbucketed_import, system_episode, legacy_episode):
        response = await erasure_api_client.post("/delete", json={"uuid": object_uuid})
        assert response.status_code == 200
        assert response.json()["deleted"] is False
        assert (await synthetic_graph.states(object_uuid))[0]["deleted"] is False

    derived = await erasure_api_client.post("/delete", json={"uuid": derived_episode})
    assert derived.status_code == 200
    assert derived.json()["deleted"] is True
    assert (await synthetic_graph.states(derived_episode))[0]["deleted"] is True


@pytest.mark.asyncio
async def test_http_rejects_ambiguous_uuid_across_label_and_group_without_mutation(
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
        group_id=f"foreign-{uuid4().hex}",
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

    assert owned == {"status": "ok", "deleted": True, "mode": "soft"}
    assert foreign == {"status": "not_found", "deleted": False, "mode": "soft"}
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
        owner=owner,
        group_id=_configured_group("experience"),
        origin_class="agent_derived",
    )
    foreign_group = await synthetic_graph.create_episode(
        owner=owner, group_id=f"foreign-{uuid4().hex}"
    )
    foreign_owner = await synthetic_graph.create_episode(
        owner=f"other-owner-{uuid4().hex}", group_id=_configured_group("knowledge")
    )
    imported = await synthetic_graph.create_episode(
        owner=owner, group_id="imports", origin_class="untrusted"
    )
    non_episode = await synthetic_graph.create_entity(group_id=_configured_group("knowledge"))
    taskrun = await synthetic_graph.create_taskrun(group_id=_configured_group("experience"))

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
    assert response.json() == {
        "status": "ok",
        "deleted_nodes": 2,
        "scope": "configured-owner-linked-episodes",
    }

    assert await synthetic_graph.states(allowed_one) == []
    assert await synthetic_graph.states(allowed_two) == []
    assert len(await synthetic_graph.states(foreign_group)) == 1
    assert len(await synthetic_graph.states(foreign_owner)) == 1
    assert len(await synthetic_graph.states(imported)) == 1
    assert (await synthetic_graph.states(non_episode))[0]["labels"] == ["Entity"]
    assert (await synthetic_graph.states(taskrun))[0]["labels"] == ["TaskRun"]


@pytest.mark.asyncio
async def test_clear_all_ambiguity_aborts_entire_bulk_operation_without_partial_mutation(
    erasure_api_client, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    safe_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("personal")
    )
    ambiguous_uuid = str(uuid4())
    await synthetic_graph.create_episode(
        owner=owner,
        group_id=_configured_group("knowledge"),
        object_uuid=ambiguous_uuid,
    )
    await synthetic_graph.create_entity(
        group_id=f"foreign-{uuid4().hex}",
        object_uuid=ambiguous_uuid,
    )

    response = await erasure_api_client.post(
        "/clear_memory", headers={"X-Fractal-Confirm": "CLEAR_ALL_MEMORY"}
    )
    assert response.status_code == 409
    assert "no episodes were deleted" in response.json()["detail"]
    assert len(await synthetic_graph.states(safe_uuid)) == 1
    ambiguous_nodes = await synthetic_graph.states(ambiguous_uuid)
    assert len(ambiguous_nodes) == 2
    assert all(node["deleted"] is False for node in ambiguous_nodes)


@pytest.mark.asyncio
async def test_clear_all_with_no_owned_candidates_returns_zero(erasure_api_client, monkeypatch):
    monkeypatch.setenv("FRACTAL_USER_ID", f"erasure-owner-{uuid4().hex}")
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")

    response = await erasure_api_client.post(
        "/clear_memory", headers={"X-Fractal-Confirm": "CLEAR_ALL_MEMORY"}
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "deleted_nodes": 0,
        "scope": "configured-owner-linked-episodes",
    }


@pytest.mark.asyncio
async def test_clear_all_aborts_for_candidate_missing_uuid_without_partial_mutation(
    erasure_api_client, isolated_graph, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    safe_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("personal")
    )
    marker = await synthetic_graph.create_episode_without_uuid(
        owner=owner, group_id=_configured_group("knowledge")
    )

    response = await erasure_api_client.post(
        "/clear_memory", headers={"X-Fractal-Confirm": "CLEAR_ALL_MEMORY"}
    )

    assert response.status_code == 409
    assert "no episodes were deleted" in response.json()["detail"]
    assert len(await synthetic_graph.states(safe_uuid)) == 1
    marker_state = await isolated_graph.driver.execute_query(
        "MATCH (e:Episodic {test_marker:$marker}) RETURN e.uuid AS uuid",
        marker=marker,
    )
    assert len(marker_state.records) == 1
    assert marker_state.records[0]["uuid"] is None


@pytest.mark.asyncio
async def test_mcp_clear_all_uses_same_bounded_scope_and_response(
    isolated_graph, synthetic_graph, monkeypatch
):
    owner = f"erasure-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner)
    monkeypatch.setenv("FRACTAL_ALLOW_CLEAR_ALL", "1")
    allowed = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("project")
    )
    foreign = await synthetic_graph.create_episode(
        owner=owner, group_id=f"foreign-{uuid4().hex}"
    )

    import mcp_server.server as mcp_server

    async def override_graphiti():
        return isolated_graph

    monkeypatch.setattr(mcp_server, "_get_graphiti", override_graphiti)
    result = await mcp_server._tool_call(
        "memory.clear_all", {"confirmation": "CLEAR_ALL_MEMORY"}
    )

    assert result == {
        "status": "ok",
        "deleted_nodes": 1,
        "scope": "configured-owner-linked-episodes",
    }
    assert await synthetic_graph.states(allowed) == []
    assert len(await synthetic_graph.states(foreign)) == 1


@pytest.mark.asyncio
async def test_concurrent_duplicate_uuid_creation_races_single_delete_on_real_db(
    erasure_api_client, isolated_graph, synthetic_graph, monkeypatch
):
    owner_one = f"erasure-owner-{uuid4().hex}"
    owner_two = f"other-owner-{uuid4().hex}"
    monkeypatch.setenv("FRACTAL_USER_ID", owner_one)
    object_uuid = str(uuid4())
    barrier = await _event_barrier(3)

    async def create(owner: str, group_id: str):
        await barrier()
        return await synthetic_graph.create_episode(
            owner=owner, group_id=group_id, object_uuid=object_uuid
        )

    async def erase():
        await barrier()
        return await erasure_api_client.post("/delete", json={"uuid": object_uuid})

    first, second, response = await asyncio.gather(
        create(owner_one, _configured_group("knowledge")),
        create(owner_two, f"foreign-{uuid4().hex}"),
        erase(),
    )
    assert first == second == object_uuid
    assert response.status_code in {200, 409}
    if response.status_code == 409:
        nodes = await synthetic_graph.states(object_uuid)
        assert len(nodes) == 2
        assert all(node["deleted"] is False for node in nodes)
    else:
        assert response.json()["status"] in {"ok", "not_found"}


@pytest.mark.asyncio
async def test_parallel_delete_operations_use_real_db_and_event_barrier(
    isolated_graph, synthetic_graph
):
    owner = f"erasure-owner-{uuid4().hex}"
    object_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("knowledge")
    )
    barrier = await _event_barrier(2)

    async def erase():
        await barrier()
        return await delete_owned_episode(
            isolated_graph, uuid=object_uuid, owner=owner, hard=False
        )

    results = await asyncio.gather(erase(), erase())
    assert all(isinstance(value, bool) for value in results)
    assert any(results)
    assert (await synthetic_graph.states(object_uuid))[0]["deleted"] is True


@pytest.mark.asyncio
async def test_concurrent_group_reassignment_and_delete_run_on_real_db(
    isolated_graph, synthetic_graph
):
    owner = f"erasure-owner-{uuid4().hex}"
    object_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("knowledge")
    )
    barrier = await _event_barrier(2)

    async def reassign():
        await barrier()
        await isolated_graph.driver.execute_query(
            "MATCH (e:Episodic {uuid:$uuid}) SET e.group_id=$group_id",
            uuid=object_uuid,
            group_id=f"foreign-{uuid4().hex}",
        )

    async def erase():
        await barrier()
        return await delete_owned_episode(
            isolated_graph, uuid=object_uuid, owner=owner, hard=False
        )

    deleted, _ = await asyncio.gather(erase(), reassign())
    state = await synthetic_graph.states(object_uuid)
    assert len(state) == 1
    assert state[0]["group_id"].startswith("foreign-")
    # Either update may linearize first. The final state is recorded, but this test
    # does not prove that Neo4j's default isolation always re-evaluates the scope.
    assert isinstance(deleted, bool)


@pytest.mark.asyncio
async def test_concurrent_authorship_change_and_delete_run_on_real_db(
    isolated_graph, synthetic_graph
):
    owner = f"erasure-owner-{uuid4().hex}"
    co_owner = f"co-owner-{uuid4().hex}"
    object_uuid = await synthetic_graph.create_episode(
        owner=owner, group_id=_configured_group("knowledge")
    )
    barrier = await _event_barrier(2)

    async def add_owner():
        await barrier()
        await synthetic_graph.add_author(object_uuid=object_uuid, owner=co_owner)

    async def erase():
        await barrier()
        return await delete_owned_episode(
            isolated_graph, uuid=object_uuid, owner=owner, hard=False
        )

    deleted, _ = await asyncio.gather(erase(), add_owner())
    state = await synthetic_graph.states(object_uuid)
    assert len(state) == 1
    assert set(await synthetic_graph.authors(object_uuid)) == {owner, co_owner}
    assert isinstance(deleted, bool)
    # This synchronized race exercises real writes but is not a proof against every
    # read-committed interleaving; full concurrency safety remains blocked.


@pytest.mark.asyncio
async def test_episode_deletion_preserves_independent_graph_objects(
    isolated_graph, synthetic_graph
):
    owner = f"erasure-owner-{uuid4().hex}"
    group_id = _configured_group("knowledge")
    episode_uuid = await synthetic_graph.create_episode(owner=owner, group_id=group_id)
    entity_uuid = await synthetic_graph.create_entity(group_id=group_id)
    await isolated_graph.driver.execute_query(
        """
        MATCH (e:Episodic {uuid:$episode_uuid})
        MATCH (n:Entity {uuid:$entity_uuid})
        MERGE (e)-[:MENTIONS]->(n)
        """,
        episode_uuid=episode_uuid,
        entity_uuid=entity_uuid,
    )

    deleted = await clear_owned_episodes(isolated_graph, owner=owner)
    assert deleted == 1
    assert await synthetic_graph.states(episode_uuid) == []
    assert len(await synthetic_graph.states(entity_uuid)) == 1


@pytest.mark.asyncio
async def test_group_reassignment_requires_unique_exclusive_owner_episode(
    isolated_graph, synthetic_graph
):
    from knowledge.ingest import set_group_id

    owner = f"erasure-owner-{uuid4().hex}"
    co_owner = f"co-owner-{uuid4().hex}"
    other_owner = f"other-owner-{uuid4().hex}"
    source_group = _configured_group("knowledge")
    target_group = _configured_group("project")

    owned_uuid = await synthetic_graph.create_episode(owner=owner, group_id=source_group)
    await set_group_id(
        isolated_graph, None, target_group, episode_uuid=owned_uuid, owner=owner
    )
    assert (await synthetic_graph.states(owned_uuid))[0]["group_id"] == target_group

    mixed_uuid = await synthetic_graph.create_episode(owner=owner, group_id=source_group)
    await synthetic_graph.add_author(object_uuid=mixed_uuid, owner=co_owner)
    with pytest.raises(PermissionError, match="owner-linked episode"):
        await set_group_id(
            isolated_graph, None, target_group, episode_uuid=mixed_uuid, owner=owner
        )
    assert (await synthetic_graph.states(mixed_uuid))[0]["group_id"] == source_group

    foreign_uuid = await synthetic_graph.create_episode(
        owner=other_owner, group_id=source_group
    )
    with pytest.raises(PermissionError, match="owner-linked episode"):
        await set_group_id(
            isolated_graph, None, target_group, episode_uuid=foreign_uuid, owner=owner
        )
    assert (await synthetic_graph.states(foreign_uuid))[0]["group_id"] == source_group

    ambiguous_uuid = await synthetic_graph.create_episode(owner=owner, group_id=source_group)
    await synthetic_graph.create_entity(group_id=target_group, object_uuid=ambiguous_uuid)
    with pytest.raises(ValueError, match="UUID is ambiguous"):
        await set_group_id(
            isolated_graph, None, target_group, episode_uuid=ambiguous_uuid, owner=owner
        )
    assert sorted(row["group_id"] for row in await synthetic_graph.states(ambiguous_uuid)) == [
        source_group,
        target_group,
    ]
