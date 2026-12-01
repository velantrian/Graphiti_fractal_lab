# Erasure scope safety (GFL-ERASURE-SAFETY-01)

## Security boundary

The API bearer token authenticates a caller; it does not prove ownership of a graph node. `FRACTAL_USER_ID` is the configured owner of this local single-owner service, not a multi-tenant authorization system. Canonical application ingest records ownership on an episode with `(:User {user_id})-[:AUTHORED]->(:Episodic)` in `core/ingest_atomicity.py::finalize_episode_identity`.

`POST /delete` and MCP `memory.delete` now share `core/memory_erasure.py::delete_owned_episode`. A request can change only one node when all of these are true:

1. The input is a canonical, hyphenated UUID string. Values are not trimmed or coerced.
2. Exactly one node in the graph has that UUID. The check is capped at two matches; two or more are ambiguous and cause HTTP 409 / MCP error before mutation.
3. The node is `:Episodic`.
4. Its `group_id` is one of the configured personal, project, knowledge, or experience memory groups.
5. A matching configured owner has an outgoing `:AUTHORED` relationship to that exact episode.

The mutation repeats the group, owner, and UUID-uniqueness predicates. If the target is missing, belongs to another owner/group, is a different node type, or ceases to satisfy the scope before mutation, the operation reports `not_found` and changes nothing. Repeating a soft-delete is safe: after the first mutation, a later request is a no-op and reports `not_found` / `deleted: false`. Hard deletion remains disabled unless `FRACTAL_ALLOW_HARD_DELETE=1` is set explicitly.

Legacy or externally created episodes without an `AUTHORED` relationship are intentionally not deletable through these endpoints. Their history is not migrated or guessed. A service that cannot prove ownership fails closed.

## Clear-all is not a graph wipe

`POST /clear_memory` still requires both `FRACTAL_ALLOW_CLEAR_ALL=1` and the exact `X-Fractal-Confirm: CLEAR_ALL_MEMORY` header. It now physically removes only `:Episodic` nodes that are both authored by the configured owner and in a configured memory group. The feature remains off by default.

Despite the route's legacy name, this operation does **not** clear the whole database. It leaves `:Entity`, `:RELATES_TO`, communities, `TaskRun`/experience nodes, unowned episodes, and all foreign-group/foreign-owner nodes untouched. It performs no graph-wide migration or lineage rebuild. The response's `deleted_nodes` count is the number of scoped episodes removed.

## Upstream comparison

The main Graphiti Fractal repository's PRs [#56](https://github.com/velantrian/Graphiti_fractal/pull/56), [#58](https://github.com/velantrian/Graphiti_fractal/pull/58), and [#64](https://github.com/velantrian/Graphiti_fractal/pull/64) were reviewed against `velantrian/Graphiti_fractal` main at `961deea82d8dfa691933698bf86389752baae732`.

The upstream erasure path rejects an ambiguous UUID by requiring one target match and implements a much broader tombstone/lineage/rebuild lifecycle. Its `erase_node` helper does not itself accept an owner or group argument; the upstream HTTP caller resolves the single configured owner, while the helper relies on that application boundary. Lab adapts the exact-one-target principle, but adds a database-enforced owner relationship and configured-group predicate because Lab has group namespaces and its reported risk is inter-group deletion. This change does not copy upstream tombstones, derived-graph quarantine/rebuild, read receipts, ingest fences, or ingest-recovery machinery.

## Backend limits

This guard applies only to the active Graphiti/Neo4j path that owns the `:Episodic` and `:AUTHORED` contract. No shared `GraphBackend` delete method or backend architecture change was introduced. The Ladybug smoke adapter retains its existing disposable-file gate and label-specific cleanup; SQLite metadata is not a graph authority; Kùzu, PostgreSQL, and DuckDB research adapters remain unimplemented stubs. No deletion behavior is inferred for those adapters.

No production database was used and no automatic migration was run. See [the test database isolation contract](TEST_DATABASE_ISOLATION.md) for the disposable Neo4j admission process.
