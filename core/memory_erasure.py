"""Owner- and namespace-scoped deletion for Graphiti episodic memory.

The configured single owner and API bearer token are not, by themselves, object-level
authorization. A mutation requires one graph-wide UUID match, an Episodic node, one
matching owner attribution, a supported origin classification, and a configured
memory group. AUTHORED is an application-level ownership link, not proof of human
authorship, truth, or trusted provenance. Other graph object kinds fail closed.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from uuid import UUID

from core.config import (
    configured_memory_group_ids,
    get_config,
)


CLEAR_ALL_CONFIRMATION = "CLEAR_ALL_MEMORY"


class AmbiguousMemoryUUID(RuntimeError):
    """The UUID is present on more than one graph node; no mutation was performed."""


# The safety predicates intentionally distinguish owner attribution from origin.
# Multiple distinct authors, malformed AUTHORED sources, and unknown/untrusted/system
# origin classes are outside this deletion scope.
_OWNER_SCOPE = """
  AND EXISTS {
      MATCH (:User {user_id:$owner})-[:AUTHORED]->(n)
  }
  AND NOT EXISTS {
      MATCH (author)-[:AUTHORED]->(n)
      WHERE NOT (author:User) OR coalesce(author.user_id, '') <> $owner
  }
  AND n.origin_class IN ['owner', 'agent_derived']
"""

_SOFT_DELETE_OWNED_EPISODE = f"""
MATCH (n {{uuid:$uuid}})
WITH n LIMIT 2
WITH collect(n) AS matches
WITH matches,
     CASE WHEN size(matches) = 1 THEN matches[0] ELSE null END AS n
WITH size(matches) AS matches,
     n,
     size(matches) = 1
       AND n IS NOT NULL
       AND n:Episodic
       AND n.group_id IN $group_ids
       AND coalesce(n.deleted, false) = false
{_OWNER_SCOPE} AS eligible
FOREACH (_ IN CASE WHEN eligible THEN [1] ELSE [] END |
    SET n.deleted = true, n.deleted_at = $ts
)
RETURN matches AS matches,
       CASE WHEN eligible THEN 1 ELSE 0 END AS done
"""

_HARD_DELETE_OWNED_EPISODE = f"""
MATCH (n {{uuid:$uuid}})
WITH n LIMIT 2
WITH collect(n) AS matches
WITH matches,
     CASE WHEN size(matches) = 1 THEN matches[0] ELSE null END AS n
WITH size(matches) AS matches,
     n,
     size(matches) = 1
       AND n IS NOT NULL
       AND n:Episodic
       AND n.group_id IN $group_ids
{_OWNER_SCOPE} AS eligible
FOREACH (_ IN CASE WHEN eligible THEN [1] ELSE [] END |
    DETACH DELETE n
)
RETURN matches AS matches,
       CASE WHEN eligible THEN 1 ELSE 0 END AS done
"""

_CLEAR_OWNED_EPISODES = f"""
MATCH (n:Episodic)
WHERE n.group_id IN $group_ids
{ _OWNER_SCOPE }
WITH collect(DISTINCT n) AS candidates
CALL {{
    WITH candidates
    UNWIND candidates AS candidate
    OPTIONAL MATCH (other {{uuid:candidate.uuid}})
    WHERE candidate.uuid IS NULL OR other IS NULL OR other <> candidate
    WITH candidate, count(other) AS duplicate_count
    RETURN sum(
        CASE
            WHEN candidate.uuid IS NULL OR duplicate_count > 0 THEN 1
            ELSE 0
        END
    ) AS ambiguous_nodes
}}
WITH candidates, coalesce(ambiguous_nodes, 0) AS ambiguous_nodes
FOREACH (episode IN CASE WHEN ambiguous_nodes = 0 THEN candidates ELSE [] END |
    DETACH DELETE episode
)
RETURN ambiguous_nodes,
       CASE WHEN ambiguous_nodes = 0 THEN size(candidates) ELSE 0 END AS deleted_nodes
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
    """Return the validated configured memory namespaces, excluding reserved imports."""
    memory = get_config().memory
    return sorted(configured_memory_group_ids(memory).values())


def _validate_owner(owner: str) -> None:
    if not isinstance(owner, str) or not owner or owner != owner.strip():
        raise ValueError("owner is required")


async def delete_owned_episode(
    graphiti,
    *,
    uuid: object,
    owner: str,
    hard: bool = False,
) -> bool:
    """Delete one unique, owner-linked episode in a configured memory group.

    UUID counting, scope checks, ownership checks, and mutation occur in one Cypher
    statement. This removes the application-level preflight/mutation gap but does not
    create a global UUID constraint or serializable protection against concurrent
    graph-wide writes; see docs/ERASURE_SCOPE_SAFETY.md.
    """
    normalized_uuid = normalize_memory_uuid(uuid)
    _validate_owner(owner)
    group_ids = permitted_memory_group_ids()
    query = _HARD_DELETE_OWNED_EPISODE if hard else _SOFT_DELETE_OWNED_EPISODE
    params: dict[str, object] = {
        "uuid": normalized_uuid,
        "owner": owner,
        "group_ids": group_ids,
    }
    if not hard:
        params["ts"] = datetime.now(timezone.utc).isoformat()

    result = await graphiti.driver.execute_query(query, **params)
    if len(result.records) != 1:
        raise RuntimeError("scoped delete returned an invalid result")
    record = result.records[0]
    matches = record.get("matches")
    done = record.get("done")
    if type(matches) is not int or matches < 0 or type(done) is not int or done not in {0, 1}:
        raise RuntimeError("scoped delete returned an invalid result")
    if matches > 1:
        raise AmbiguousMemoryUUID("UUID is ambiguous; no deletion was performed")
    return done == 1


async def clear_owned_episodes(graphiti, *, owner: str) -> int:
    """Hard-clear only unambiguous owner-linked episodes in configured groups.

    The bulk statement checks every candidate UUID before mutating any candidate. A
    detected ambiguity aborts the entire operation without partial deletion. Non-episode
    objects, imported/untrusted/system-origin episodes, mixed-owner episodes, and
    episodes without a supported origin classification are outside this bounded scope.
    Callers must retain the shared feature-flag and explicit-confirmation gates.
    """
    _validate_owner(owner)
    group_ids = permitted_memory_group_ids()
    result = await graphiti.driver.execute_query(
        _CLEAR_OWNED_EPISODES,
        owner=owner,
        group_ids=group_ids,
    )
    if len(result.records) != 1:
        raise RuntimeError("scoped clear-all returned an invalid result")
    record = result.records[0]
    ambiguous = record.get("ambiguous_nodes")
    deleted = record.get("deleted_nodes")
    if type(ambiguous) is not int or ambiguous < 0 or type(deleted) is not int or deleted < 0:
        raise RuntimeError("scoped clear-all returned an invalid result")
    if ambiguous:
        raise AmbiguousMemoryUUID(
            "UUID ambiguity detected in scoped clear-all; no episodes were deleted"
        )
    return deleted


def require_hard_delete_enabled() -> None:
    """Shared HTTP/MCP hard-delete feature gate."""
    if os.getenv("FRACTAL_ALLOW_HARD_DELETE") != "1":
        raise PermissionError("hard delete is disabled")


def require_clear_all_enabled(confirmation: object) -> None:
    """Shared HTTP/MCP clear-all feature flag and exact confirmation gate."""
    if os.getenv("FRACTAL_ALLOW_CLEAR_ALL") != "1":
        raise PermissionError("clear-all is disabled")
    if not isinstance(confirmation, str) or confirmation != CLEAR_ALL_CONFIRMATION:
        raise ValueError("missing destructive confirmation")
