from types import SimpleNamespace
from uuid import uuid4

import pytest

from core import memory_erasure
from core.memory_erasure import (
    AmbiguousMemoryUUID,
    clear_owned_episodes,
    delete_owned_episode,
    normalize_memory_uuid,
    permitted_memory_group_ids,
)


class FakeResult:
    def __init__(self, records):
        self.records = records


class FakeDriver:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def execute_query(self, query, **params):
        self.calls.append((query, params))
        if not self.responses:
            raise AssertionError("unexpected database call")
        return FakeResult(self.responses.pop(0))


@pytest.fixture(autouse=True)
def configured_groups(monkeypatch):
    monkeypatch.setattr(
        memory_erasure,
        "get_config",
        lambda: SimpleNamespace(
            memory=SimpleNamespace(
                personal_group_id="personal",
                project_group_id="project",
                knowledge_group_id="knowledge",
                experience_group_id="experience",
            )
        ),
    )


def test_normalize_memory_uuid_accepts_only_canonical_hyphenated_uuid():
    value = str(uuid4())
    assert normalize_memory_uuid(value) == value
    assert normalize_memory_uuid(value.upper()) == value


@pytest.mark.parametrize(
    "value",
    [None, 123, "", " ", " " + str(uuid4()), str(uuid4()).replace("-", ""), "not-a-uuid"],
)
def test_normalize_memory_uuid_rejects_coercion_whitespace_and_noncanonical_forms(value):
    with pytest.raises(ValueError, match="canonical UUID"):
        normalize_memory_uuid(value)


def test_permitted_groups_are_configured_memory_namespaces_only():
    assert permitted_memory_group_ids() == ["experience", "knowledge", "personal", "project"]


@pytest.mark.asyncio
async def test_missing_uuid_does_not_run_a_mutation():
    driver = FakeDriver([{"matches": 0}])
    deleted = await delete_owned_episode(
        SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a"
    )
    assert deleted is False
    assert len(driver.calls) == 1
    assert "LIMIT 2" in driver.calls[0][0]


@pytest.mark.asyncio
async def test_ambiguous_uuid_is_rejected_before_any_mutation():
    driver = FakeDriver([{"matches": 2}])
    with pytest.raises(AmbiguousMemoryUUID):
        await delete_owned_episode(
            SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a", hard=True
        )
    assert len(driver.calls) == 1


@pytest.mark.parametrize("hard", [False, True])
@pytest.mark.asyncio
async def test_delete_query_rechecks_episode_owner_group_and_uuid_uniqueness(hard):
    driver = FakeDriver([{"matches": 1}], [{"done": 1}])
    memory_graph = SimpleNamespace(driver=driver)
    object_uuid = str(uuid4())

    assert await delete_owned_episode(
        memory_graph, uuid=object_uuid, owner="owner-a", hard=hard
    ) is True

    query, params = driver.calls[1]
    assert params["uuid"] == object_uuid
    assert params["owner"] == "owner-a"
    assert params["group_ids"] == ["experience", "knowledge", "personal", "project"]
    assert "MATCH (n:Episodic {uuid:$uuid})" in query
    assert "n.group_id IN $group_ids" in query
    assert "(:User {user_id:$owner})-[:AUTHORED]->(n)" in query
    assert "MATCH (other {uuid:$uuid})" in query
    assert "WHERE other <> n" in query
    if hard:
        assert "DETACH DELETE n" in query
    else:
        assert "SET n.deleted=true" in query
        assert "coalesce(n.deleted, false) = false" in query
        assert "ts" in params


@pytest.mark.asyncio
async def test_scope_change_between_preflight_and_mutation_fails_closed():
    driver = FakeDriver([{"matches": 1}], [])
    deleted = await delete_owned_episode(
        SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a"
    )
    assert deleted is False
    assert len(driver.calls) == 2


@pytest.mark.asyncio
async def test_empty_memory_group_configuration_fails_closed(monkeypatch):
    monkeypatch.setattr(
        memory_erasure,
        "get_config",
        lambda: SimpleNamespace(
            memory=SimpleNamespace(
                personal_group_id="",
                project_group_id=" ",
                knowledge_group_id="",
                experience_group_id="",
            )
        ),
    )
    driver = FakeDriver()
    deleted = await delete_owned_episode(
        SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a"
    )
    assert deleted is False
    assert driver.calls == []


@pytest.mark.asyncio
async def test_clear_owned_episodes_uses_owner_and_configured_groups_only():
    driver = FakeDriver([{"deleted_nodes": 3}])
    deleted = await clear_owned_episodes(SimpleNamespace(driver=driver), owner="owner-a")
    assert deleted == 3
    query, params = driver.calls[0]
    assert "MATCH (n:Episodic)" in query
    assert "n.group_id IN $group_ids" in query
    assert "(:User {user_id:$owner})-[:AUTHORED]->(n)" in query
    assert "DETACH DELETE n" in query
    assert "owner_id=$owner" not in query
    assert params == {
        "owner": "owner-a",
        "group_ids": ["experience", "knowledge", "personal", "project"],
    }
