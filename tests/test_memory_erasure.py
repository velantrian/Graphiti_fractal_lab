from types import SimpleNamespace
from uuid import uuid4

import pytest

from core import memory_erasure
from core.config import Config, MemoryNamespaceConfigurationError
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


def _memory_config(**overrides):
    values = {
        "personal_group_id": "personal",
        "project_group_id": "project",
        "knowledge_group_id": "knowledge",
        "experience_group_id": "experience",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture(autouse=True)
def configured_groups(monkeypatch):
    monkeypatch.setattr(
        memory_erasure,
        "get_config",
        lambda: SimpleNamespace(memory=_memory_config()),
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


def test_permitted_groups_are_validated_configured_namespaces_only():
    assert permitted_memory_group_ids() == ["experience", "knowledge", "personal", "project"]


@pytest.mark.parametrize(
    ("overrides", "diagnostic"),
    [
        ({"personal_group_id": "imports"}, "reserved namespace"),
        ({"personal_group_id": "personal", "project_group_id": "personal"}, "duplicates"),
        ({"personal_group_id": ""}, "non-empty"),
        ({"personal_group_id": " personal"}, "whitespace"),
        ({"personal_group_id": "group\nname"}, "whitespace"),
        ({"personal_group_id": "x" * 129}, "128 characters"),
        ({"personal_group_id": "bad\x01id"}, "printable"),
    ],
)
def test_invalid_configured_namespaces_fail_with_diagnostic(monkeypatch, overrides, diagnostic):
    memory = _memory_config(**overrides)
    monkeypatch.setattr(memory_erasure, "get_config", lambda: SimpleNamespace(memory=memory))
    with pytest.raises(MemoryNamespaceConfigurationError, match=diagnostic):
        permitted_memory_group_ids()


def test_custom_configured_namespaces_are_supported_without_rewriting(monkeypatch):
    memory = _memory_config(
        personal_group_id="tenant:owner/notes",
        project_group_id="project-2",
        knowledge_group_id="knowledge.v2",
        experience_group_id="経験",
    )
    monkeypatch.setattr(memory_erasure, "get_config", lambda: SimpleNamespace(memory=memory))
    assert permitted_memory_group_ids() == [
        "knowledge.v2",
        "project-2",
        "tenant:owner/notes",
        "経験",
    ]


def test_config_validate_reports_namespace_diagnostics(monkeypatch):
    monkeypatch.setenv("PERSONAL_GROUP_ID", "imports")
    errors = Config().validate()
    assert any("PERSONAL_GROUP_ID" in error and "reserved namespace" in error for error in errors)


@pytest.mark.asyncio
async def test_missing_uuid_does_not_mutate_and_uses_one_query():
    driver = FakeDriver([{"matches": 0, "done": 0}])
    deleted = await delete_owned_episode(
        SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a"
    )
    assert deleted is False
    assert len(driver.calls) == 1
    assert "WITH n LIMIT 2" in driver.calls[0][0]
    assert "collect(n) AS matches" in driver.calls[0][0]


@pytest.mark.asyncio
async def test_ambiguous_uuid_is_rejected_without_a_second_mutation_query():
    driver = FakeDriver([{"matches": 2, "done": 0}])
    with pytest.raises(AmbiguousMemoryUUID, match="no deletion was performed"):
        await delete_owned_episode(
            SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a", hard=True
        )
    assert len(driver.calls) == 1


@pytest.mark.parametrize("hard", [False, True])
@pytest.mark.asyncio
async def test_delete_is_one_scoped_query_and_rejects_mixed_or_untrusted_ownership(hard):
    driver = FakeDriver([{"matches": 1, "done": 1}])
    memory_graph = SimpleNamespace(driver=driver)
    object_uuid = str(uuid4())

    assert await delete_owned_episode(
        memory_graph, uuid=object_uuid, owner="owner-a", hard=hard
    ) is True

    query, params = driver.calls[0]
    assert params["uuid"] == object_uuid
    assert params["owner"] == "owner-a"
    assert params["group_ids"] == ["experience", "knowledge", "personal", "project"]
    assert "MATCH (n {uuid:$uuid})" in query
    assert "n:Episodic" in query
    assert "n.group_id IN $group_ids" in query
    assert "(:User {user_id:$owner})-[:AUTHORED]->(n)" in query
    assert "WHERE NOT (author:User) OR coalesce(author.user_id, '') <> $owner" in query
    assert "n.origin_class IN ['owner', 'agent_derived']" in query
    assert "WITH n LIMIT 2" in query
    assert "SET n.deleted = true" in query if not hard else "DETACH DELETE n" in query
    assert "MATCH (other {uuid:$uuid})" not in query
    if not hard:
        assert "coalesce(n.deleted, false) = false" in query
        assert "ts" in params


@pytest.mark.asyncio
async def test_unique_but_out_of_scope_episode_is_not_mutated():
    driver = FakeDriver([{"matches": 1, "done": 0}])
    deleted = await delete_owned_episode(
        SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a"
    )
    assert deleted is False
    assert len(driver.calls) == 1


@pytest.mark.asyncio
async def test_invalid_namespace_config_fails_before_database_access(monkeypatch):
    monkeypatch.setattr(
        memory_erasure,
        "get_config",
        lambda: SimpleNamespace(memory=_memory_config(personal_group_id=" ")),
    )
    driver = FakeDriver()
    with pytest.raises(MemoryNamespaceConfigurationError, match="whitespace"):
        await delete_owned_episode(
            SimpleNamespace(driver=driver), uuid=str(uuid4()), owner="owner-a"
        )
    assert driver.calls == []


@pytest.mark.asyncio
async def test_clear_owned_episodes_is_scoped_and_reports_actual_count():
    driver = FakeDriver([{"ambiguous_nodes": 0, "deleted_nodes": 3}])
    deleted = await clear_owned_episodes(SimpleNamespace(driver=driver), owner="owner-a")
    assert deleted == 3
    query, params = driver.calls[0]
    assert "MATCH (n:Episodic)" in query
    assert "n.group_id IN $group_ids" in query
    assert "(:User {user_id:$owner})-[:AUTHORED]->(n)" in query
    assert "NOT EXISTS" in query
    assert "n.origin_class IN ['owner', 'agent_derived']" in query
    assert "OPTIONAL MATCH (other {uuid:candidate.uuid})" in query
    assert "FOREACH (episode IN CASE WHEN ambiguous_nodes = 0 THEN candidates ELSE [] END" in query
    assert "DETACH DELETE episode" in query
    assert params == {
        "owner": "owner-a",
        "group_ids": ["experience", "knowledge", "personal", "project"],
    }


@pytest.mark.asyncio
async def test_clear_all_uuid_ambiguity_rejects_the_entire_bulk_operation():
    driver = FakeDriver([{"ambiguous_nodes": 2, "deleted_nodes": 0}])
    with pytest.raises(AmbiguousMemoryUUID, match="no episodes were deleted"):
        await clear_owned_episodes(SimpleNamespace(driver=driver), owner="owner-a")
    assert len(driver.calls) == 1
