# MemoryOps: High-Level Memory Operations

## Overview

MemoryOps provides a unified, high-level interface for working with Graphiti's memory system. It abstracts away the complexity of direct Graphiti operations while preserving all the intelligence of entity extraction, fact analysis, and temporal reasoning.

## Architecture

```
MemoryOps
├── remember_text() → knowledge.ingest.remember_text()
├── search_memory() → Graphiti search + node search
├── build_context_for_query() → search_memory() + formatting
└── remember_experience() → experience.ingest_experience()
```

## Quick Start

### Python Usage

```python
from core.graphiti_client import get_graphiti_client
from core.memory_ops import MemoryOps

# Initialize
graphiti = await get_graphiti_client().ensure_ready()
memory = MemoryOps(graphiti, user_id="your_user_id")

# Remember text with auto-classification
result = await memory.remember_text(
    "John works at OpenAI as a researcher",
    memory_type="personal"  # or None for auto-detection
)

# Search memory
results = await memory.search_memory("OpenAI", limit=5)
print(f"Found {results.total_episodes} episodes, {results.total_entities} entities")

# Build context for LLM
context = await memory.build_context_for_query(
    "What do you know about John?",
    max_tokens=2000
)
print(f"Context: {context.text[:200]}...")
```

### FastAPI Usage

```python
# POST /chat
{
  "message": "What projects is John working on?",
  "user_id": "user123"
}

# Response
{
  "reply": "Based on my memory, John is working at OpenAI as a researcher...",
  "duration_ms": 1250.5,
  "timing": {
    "answer_ms": 950.2,
    "total_ms": 1250.5
  }
}
```

### Bounded erasure over HTTP

Both routes require the configured bearer token. They do not erase the entire graph or all derived memory; see [Erasure scope safety](ERASURE_SCOPE_SAFETY.md).

`POST /delete` accepts `{"uuid":"<canonical UUID>","hard":false}`. It soft-deletes only one unambiguous `:Episodic` node in a configured memory group, with an exclusive `AUTHORED` link to the configured owner and `origin_class` equal to `owner` or `agent_derived`. `AUTHORED` is an owner-link only; it does not prove human authorship, truth, or trusted provenance. Set `hard` to `true` only when `FRACTAL_ALLOW_HARD_DELETE=1`; hard deletion detaches and deletes the episode.

`POST /clear_memory` requires both `FRACTAL_ALLOW_CLEAR_ALL=1` and the exact header `X-Fractal-Confirm: CLEAR_ALL_MEMORY`. It physically deletes only eligible, unambiguous episodes in configured groups and returns `{"status":"ok","deleted_nodes":<count>,"scope":"configured-owner-linked-episodes"}`. An observed ambiguous or missing UUID among eligible candidates rejects the entire bulk operation with HTTP 409; otherwise a zero-candidate run returns a count of zero. This is not a whole-graph wipe or a derived-memory rebuild.

HTTP maps invalid destructive namespace configuration to 503, disabled feature gates to 403, an invalid clear confirmation to 400, and UUID ambiguity to 409. An absent or out-of-scope single-delete target returns `status:"not_found"` with `deleted:false`.

### MCP destructive tools

The current MCP server exposes `memory.delete` with required `uuid` and optional boolean `hard`, and `memory.clear_all` with required `confirmation` exactly equal to `CLEAR_ALL_MEMORY`. These tools share the HTTP deletion functions, namespace validation, feature flags, and bounded scope. `memory.delete` returns `status`, `deleted`, and `mode`; `memory.clear_all` returns `status`, `deleted_nodes`, and `scope`. Errors use the MCP JSON-RPC tool error envelope rather than HTTP status codes.

The clear-all tool is still disabled by default and requires explicit confirmation. Neither the flag nor the confirmation supplies authentication or a concurrency guarantee. Neo4j's default `READ COMMITTED` isolation plus the absence of a graph-wide UUID uniqueness constraint means concurrent UUID, group, or ownership changes remain a documented BLOCKED safety limit; a single Cypher statement does not prove serializable erasure. See [Erasure scope safety](ERASURE_SCOPE_SAFETY.md) for the exact constraints and sources.

### Other MCP tools

The server also exposes `memory.search_knowledge` (`query`, optional `limit` and `group_id`), `memory.search_experience` (optional mode, task type, context hash, limit, and tool filters), `memory.remember` (owner text with optional source description and memory type), and `memory.upload` (owner document text with optional source description and memory type). The discoverable tool names and input schemas in `mcp_server/server.py` are authoritative.

## Memory Types

MemoryOps supports automatic classification of content:
- **personal**: Personal information (people, relationships, preferences)
- **project**: Project-related knowledge (code, architecture, tasks)
- **knowledge**: General knowledge and facts
- **experience**: Success patterns and lessons learned

If `memory_type` is not specified, the system automatically classifies the content.

## Context Building

The `build_context_for_query()` method creates formatted context for LLM queries:

```
## Эпизоды памяти:
- Episode content excerpt...
- Another relevant episode...

## Сущности:
- Entity Name: Summary...
- Another Entity: Summary...
```

Context is automatically truncated to fit token limits and includes metadata about sources.

## Error Handling

MemoryOps gracefully handles Graphiti failures:

- Search failures return empty results instead of crashing
- LLM failures in chat agent provide fallback responses
- All operations include proper error logging

## Performance

MemoryOps adds minimal overhead over direct Graphiti calls:

- remember_text: ~10-50ms (same as Graphiti)
- search_memory: ~100-500ms (Graphiti search + formatting)
- build_context_for_query: ~200-800ms (search + formatting)
- chat: ~1000-3000ms (context + LLM call + storage)

## Integration

MemoryOps is designed to work seamlessly with:

- **FastAPI**: Direct API endpoints
- **MCP Server**: Standardized tool interface
- **Custom Agents**: Easy integration via MemoryOps interface
- **Existing Code**: Drop-in replacement for direct Graphiti calls

The layer preserves all Graphiti intelligence while providing a cleaner, more maintainable API.
