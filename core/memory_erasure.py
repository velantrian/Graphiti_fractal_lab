"""Owner- and namespace-scoped deletion for Graphiti episodic memory.

The configured single owner and API bearer token are not, by themselves, object-level
authorization. Deletion therefore requires a unique canonical UUID, an Episodic node,
a matching ``(:User {user_id})-[:AUTHORED]->(episode)`` edge, and a configured
memory group. Other graph object kinds fail closed.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from core.config import get_config


class AmbiguousMemoryUUID(RuntimeError):
    """The UUID is present on more than one graph node; no mutation was performed."""


_UUID_MATCH_COUNT = """
MATCH (n {uuid:$uuid})
WITH n LIMIT 2
RETURN count(n) AS matches
"""

_SOFT_DELETE_OWNED_EPISODE = """
MATCH (n:Episodic {uuid:$uuid})
WHERE n.group_id IN $group_ids
  AND coalesce(n.deleted, false) = false
  AND EXISTS {
      MATCH (:User {user_id:$owner})-[:AUTHORED]->(n)
  }
  AND NOT EXISTS {
      MATCH (other {uuid:$uuid})
      WHERE other <> n
  }
SET n.deleted=true, n.deleted_at=$ts
RETURN 1 AS done
"""

_HARD_DELETE_OWNED_EPISODE = """
MATCH (n:Episodic {uuid:$uuid})
WHERE n.group_id IN $group_ids
  AND EXISTS {
      MATCH (:User {user_id:$owner})-[:AUTHORED]->(n)
  }
  AND NOT EXISTS {
      MATCH (other {uuid:$uuid})
      WHERE other <> n
  }
DETACH DELETE n
RETURN 1 AS done
"""

_CLEAR_OWNED_EPISODES = """
MATCH (n:Episodic)
WHERE n.group_id IN $group_ids
  AND EXISTS {
      MATCH (:User {user_id:$owner})-[:AUTHORED]->(n)
  }
WITH DISTINCT n
DETACH DELETE n
RETURN count(n) AS deleted_nodes
"""


def normalize_memory_uuid(value: object) -> str:
    """Accept only canonical hyphenated UUIDs; never coerce or trim user input."""
    if not isinstance(value, str) or value != value.strip():
        raise ValueError("uuid must be a canonical UUID string")
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ValueError("uuid must be a canonical UUID string") from exc
    normalized = str(parsed)
    if normalized != value.lower():
        raise ValueError("uuid must be a canonical UUID string")
    return normalized


def permitted_memory_group_ids() -> list[str]:
    """Return the configured application memory namespaces, not arbitrary groups."""
    memory = get_config().memory
    configured = (
        memory.personal_group_id,
        memory.project_group_id,
        memory.knowledge_group_id,
        memory.experience_group_id,
    )
    return sorted({value.strip() for value in configured if isinstance(value, str) and value.strip()})


async def delete_owned_episode(
    graphiti,
    *,
    uuid: object,
    owner: str,
    hard: bool = False,
) -> bool:
    """Soft- or hard-delete one uniquely identified episode owned in an allowed group.

    The initial capped count distinguishes a duplicate UUID from a missing/foreign
    target. The mutation query repeats the uniqueness, owner and group predicates so
    a concurrent graph change cannot turn the preflight into authorization.
    """
    normalized_uuid = normalize_memory_uuid(uuid)
    if not isinstance(owner, str) or not owner or owner != owner.strip():
        raise ValueError("owner is required")
    group_ids = permitted_memory_group_ids()
    if not group_ids:
        return False

    count_result = await graphiti.driver.execute_query(
        _UUID_MATCH_COUNT,
        uuid=normalized_uuid,
    )
    if len(count_result.records) != 1:
        raise RuntimeError("UUID uniqueness check returned an invalid result")
    matches = count_result.records[0].get("matches")
    if type(matches) is not int or matches < 0:
        raise RuntimeError("UUID uniqueness check returned an invalid count")
    if matches > 1:
        raise AmbiguousMemoryUUID("UUID is ambiguous; no deletion was performed")
    if matches == 0:
        return False

    query = _HARD_DELETE_OWNED_EPISODE if hard else _SOFT_DELETE_OWNED_EPISODE
    params = {
        "uuid": normalized_uuid,
        "owner": owner,
        "group_ids": group_ids,
    }
    if not hard:
        params["ts"] = datetime.now(timezone.utc).isoformat()
    result = await graphiti.driver.execute_query(query, **params)
    return bool(result.records)


async def clear_owned_episodes(graphiti, *, owner: str) -> int:
    """Hard-clear only owner-authored episodes in configured memory groups.

    Non-episodic graph objects and episodes without verifiable authorship are left
    untouched. Callers must retain their explicit feature-flag and confirmation gates.
    """
    if not isinstance(owner, str) or not owner or owner != owner.strip():
        raise ValueError("owner is required")
    group_ids = permitted_memory_group_ids()
    if not group_ids:
        return 0
    result = await graphiti.driver.execute_query(
        _CLEAR_OWNED_EPISODES,
        owner=owner,
        group_ids=group_ids,
    )
    if len(result.records) != 1:
        raise RuntimeError("scoped clear-all returned an invalid result")
    deleted = result.records[0].get("deleted_nodes")
    if type(deleted) is not int or deleted < 0:
        raise RuntimeError("scoped clear-all returned an invalid count")
    return deleted
