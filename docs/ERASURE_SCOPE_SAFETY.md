# Erasure scope safety (GFL-ERASURE-SAFETY-02)

## Current decision

**Concurrency safety is BLOCKED.** The implementation narrows deletion scope and puts the UUID/scope checks and mutation in one Cypher statement, but the repository does not have a graph-wide UUID uniqueness constraint or a shared locking/version protocol used by every writer. Neo4j's default `READ COMMITTED` isolation does not make a predicate read serializable against concurrent writes. Do not describe this deletion path as race-proof or reviewer-ready until a separate, approved technical contract closes that gap.

No production database was used, no migration was run, and no global lock subsystem was added. The bounded deletion behavior below describes the implementation, not a guarantee against all concurrent schedules.

## What single delete can affect

`POST /delete` and MCP `memory.delete` call `core.memory_erasure.delete_owned_episode`. A UUID is accepted only in canonical hyphenated form (uppercase hex is normalized; whitespace, coercion, and noncanonical forms are rejected). The query looks up at most two nodes with that UUID across labels. If it observes more than one, it reports ambiguity and does not intentionally mutate either match. A unique target must also be an `:Episodic` node in one of the four configured memory groups and satisfy all ownership/origin checks below.

- At least one `(:User {user_id: configured_owner})-[:AUTHORED]->(episode)` relationship must exist.
- No other `AUTHORED` source may point to that episode. Multiple distinct owners or a non-`User` source fail closed.
- `origin_class` must be exactly `owner` or `agent_derived`.
- Namespace configuration must be valid: the four configured group IDs must be non-empty, canonical, distinct, and must not collide with reserved `imports`. Invalid configuration causes a diagnostic failure; values are not silently trimmed or deduplicated.

`AUTHORED` is only an application-level owner-link used for this bounded scope. It is **not** proof of human authorship, truth, consent, or trusted provenance. `agent_derived` is included because it is explicitly associated with the configured owner; it is not a claim that the content was written by a human.

A unique object outside the scope (missing owner link, mixed ownership, unsupported or missing origin, foreign group, another label, or absent UUID) is not deleted and is reported as `not_found` by the HTTP endpoint. Imported data in the reserved `imports` group, imports marked `untrusted`, system-origin episodes, and legacy episodes without sufficient owner/origin metadata are intentionally not inferred to be safe. No automatic migration or ownership guess is performed.

Soft delete sets `deleted=true` and `deleted_at`; repeating it is a no-op. Hard delete uses `DETACH DELETE`, so relationships attached to that episode are also removed. Hard delete is disabled unless `FRACTAL_ALLOW_HARD_DELETE=1` is set.

## Clear-all is bounded episode deletion, not a graph wipe

`POST /clear_memory` and MCP `memory.clear_all` require `FRACTAL_ALLOW_CLEAR_ALL=1` **and** the exact confirmation `CLEAR_ALL_MEMORY` (HTTP header `X-Fractal-Confirm`; MCP argument `confirmation`). The operation physically removes only episodes that meet the same configured-group, owner-link, exclusive-owner, and origin checks. It returns the count of episodes reported deleted. It does not mean that all memory or the graph has been erased.

Before mutation, the bulk query checks candidate UUIDs against nodes of any label. A null or observed ambiguous candidate UUID rejects the whole bulk request rather than intentionally deleting a partial set. Out-of-scope episodes and non-episode objects are not candidates. This is an observed-query ambiguity guard, not protection against a duplicate UUID concurrently introduced or moved while the query runs.

Episode deletion is not lineage cascade or derived-memory erasure. It does not rebuild or scrub entities, entity-to-entity facts, communities, summaries, other episodes, or downstream copies. Hard deletion may remove relationships attached to each episode, but it does not claim to erase their other endpoints or all derived representations.

## HTTP and MCP behavior

The HTTP and MCP paths share the namespace validation, feature gates, confirmation constant, and deletion functions. HTTP maps ambiguous UUIDs to `409 Conflict`, invalid destructive configuration to `503`, disabled gates to `403`, and invalid clear confirmation to `400`. MCP returns the corresponding failure through its JSON-RPC tool error envelope; successful delete responses carry the same `status`, `deleted`, and `mode`, while clear-all carries `status`, `deleted_nodes`, and `scope`.

Both `memory.delete` and `memory.clear_all` are discoverable MCP tools. Clear-all is still disabled by default and requires explicit confirmation. These controls are guardrails, not authentication or transaction-isolation guarantees.

## Concurrency and UUID constraints

The single-delete operation now combines UUID counting, scope predicates, and mutation in one Cypher statement, reducing the former application-level preflight/mutation window. The bulk operation likewise combines candidate selection, ambiguity checking, and mutation in one statement. These changes **do not prove** serializable behavior under concurrent graph writes.

The reviewed repository migrations contain label-specific UUID constraints for selected experience node labels and a unique ingest-claim key. The reviewed Graphiti package uses an `Episodic.uuid` index, not a global uniqueness constraint. Neo4j uniqueness constraints are scoped to a node label or relationship type; they do not enforce UUID uniqueness across every label. The reviewed sources therefore do not establish a graph-wide UUID invariant.

Neo4j documents default `READ COMMITTED` isolation and explains that reads do not generally lock the matched entity against a concurrent writer for the whole transaction. A concurrent duplicate creation, group reassignment, or `AUTHORED` change can therefore race with predicate evaluation; repeating the predicate in a statement is not a sufficient proof. Simultaneous destructive operations are also not covered by a global serialization protocol. The real-database race tests exercise selected synchronized schedules only; they cannot certify all interleavings.

Official references: [Neo4j concurrent data access and locks](https://neo4j.com/docs/operations-manual/current/database-internals/concurrent-data-access/) and [Neo4j constraints](https://neo4j.com/docs/cypher-manual/current/schema/constraints/).

To resolve BLOCKED status, a separately authorized design must establish a graph-wide identity contract for UUIDs and a transaction/locking protocol followed by every writer that can create or mutate UUID, group, origin, or ownership data. This PR must not add a global migration or a new locking subsystem without that authorization.

## Backend and validation limits

This contract covers only the active Graphiti/Neo4j `:Episodic` path. It does not change research backend adapters, perform D2 admission, lineage cascade, derived graph rebuild, or ingest recovery. No behavior is inferred for the Ladybug, SQLite, Kùzu, PostgreSQL, or DuckDB research paths.

Integration tests are admitted only through the marker-verified disposable Neo4j fixture in `tests/integration/conftest.py` and its isolation guard. Tests must use synthetic data. A missing or unverifiable disposable database is `NOT_TESTED`/a failure according to the test invocation; it is never a reason to fall back to a working database.
