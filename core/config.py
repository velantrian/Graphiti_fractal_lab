"""
Centralized Configuration Module

All application settings in one place with validation.
"""

import os
from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings

from core.model_policy import (
    DEFAULT_CHAT_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_GRAPHITI_MODEL,
    DEFAULT_GRAPHITI_SMALL_MODEL,
    DEFAULT_OPENAI_REASONING_EFFORT,
)

IMPORT_GROUP_ID = "imports"


def _env_flag(name: str, default: str = "0") -> bool:
    """Parse boolean from environment variable."""
    val = (os.getenv(name, default) or "").strip().lower()
    return val in {"1", "true", "yes", "y", "on"}


class DatabaseSettings(BaseSettings):
    """Neo4j database configuration."""

    neo4j_uri: str = Field(default="bolt://localhost:7687", alias="NEO4J_URI")
    neo4j_user: str = Field(default="neo4j", alias="NEO4J_USER")
    neo4j_password: str = Field(default="", alias="NEO4J_PASSWORD")
    neo4j_database: str = Field(default="neo4j", alias="NEO4J_DATABASE")

    model_config = {"env_file": ".env", "extra": "ignore"}


class LLMSettings(BaseSettings):
    """LLM and embedding configuration."""

    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    openai_model: str = Field(default=DEFAULT_CHAT_MODEL, alias="OPENAI_MODEL")
    graphiti_openai_model: str = Field(
        default=DEFAULT_GRAPHITI_MODEL,
        alias="GRAPHITI_OPENAI_MODEL",
    )
    graphiti_openai_small_model: str = Field(
        default=DEFAULT_GRAPHITI_SMALL_MODEL,
        alias="GRAPHITI_OPENAI_SMALL_MODEL",
    )
    graphiti_openai_reasoning_effort: str = Field(
        default=DEFAULT_OPENAI_REASONING_EFFORT,
        alias="GRAPHITI_OPENAI_REASONING_EFFORT",
    )
    embedding_model: str = Field(default=DEFAULT_EMBEDDING_MODEL, alias="EMBEDDING_MODEL")

    model_config = {"env_file": ".env", "extra": "ignore"}


class CacheSettings(BaseSettings):
    """Cache configuration."""

    embedding_cache_max_size: int = Field(default=10000, alias="EMBEDDING_CACHE_MAX_SIZE")
    embedding_cache_ttl_hours: int = Field(default=168, alias="EMBEDDING_CACHE_TTL_HOURS")

    model_config = {"env_file": ".env", "extra": "ignore"}


class MemorySettings(BaseSettings):
    """Memory layer configuration."""

    personal_group_id: str = Field(default="personal", alias="PERSONAL_GROUP_ID")
    project_group_id: str = Field(default="project", alias="PROJECT_GROUP_ID")
    knowledge_group_id: str = Field(default="knowledge", alias="KNOWLEDGE_GROUP_ID")
    experience_group_id: str = Field(default="experience", alias="EXPERIENCE_GROUP_ID")

    # Pre-reply retrieval policy. AUTO skips only clearly trivial turns.
    recall_mode: Literal["off", "auto", "always"] = Field(
        default="auto",
        alias="FRACTAL_MEMORY_RECALL",
    )
    # Hard fail-soft budget for pre-reply memory retrieval. A timeout degrades
    # recall only; it must never block the model reply path.
    recall_timeout_seconds: float = Field(
        default=2.5,
        gt=0.0,
        le=30.0,
        alias="FRACTAL_RECALL_TIMEOUT_SECONDS",
    )

    model_config = {"env_file": ".env", "extra": "ignore"}


_MEMORY_GROUP_FIELDS = (
    ("personal", "PERSONAL_GROUP_ID"),
    ("project", "PROJECT_GROUP_ID"),
    ("knowledge", "KNOWLEDGE_GROUP_ID"),
    ("experience", "EXPERIENCE_GROUP_ID"),
)


class MemoryNamespaceConfigurationError(ValueError):
    """Configured memory namespaces are invalid or collide with reserved data."""


def validate_group_id(
    value: object,
    *,
    label: str = "group_id",
    allow_reserved: bool = True,
) -> str:
    """Validate a canonical opaque group ID without trimming or rewriting it.

    IDs are case-sensitive, printable, non-whitespace strings of at most 128
    characters. Custom IDs remain supported; ``imports`` is reserved from the
    configured owner-memory namespace set but remains available to the importer.
    """
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    if value != value.strip() or any(char.isspace() for char in value):
        raise ValueError(f"{label} must not contain whitespace")
    if len(value) > 128:
        raise ValueError(f"{label} must be at most 128 characters")
    if not value.isprintable():
        raise ValueError(f"{label} must contain printable characters only")
    if not allow_reserved and value.casefold() == IMPORT_GROUP_ID.casefold():
        raise ValueError(f"{label} conflicts with reserved namespace '{IMPORT_GROUP_ID}'")
    return value


def memory_namespace_errors(memory: MemorySettings) -> list[str]:
    """Return actionable validation diagnostics for the four configured groups."""
    errors: list[str] = []
    seen: dict[str, str] = {}
    for field, env_name in _MEMORY_GROUP_FIELDS:
        try:
            value = validate_group_id(
                getattr(memory, f"{field}_group_id", None),
                label=env_name,
                allow_reserved=False,
            )
        except ValueError as exc:
            errors.append(str(exc))
            continue
        previous = seen.get(value)
        if previous is not None:
            errors.append(f"{env_name} duplicates {previous}; configured memory groups must be distinct")
        else:
            seen[value] = env_name
    return errors


def configured_memory_group_ids(memory: MemorySettings) -> dict[str, str]:
    """Return the canonical configured memory groups or fail closed with diagnostics."""
    errors = memory_namespace_errors(memory)
    if errors:
        raise MemoryNamespaceConfigurationError("invalid memory namespace configuration: " + "; ".join(errors))
    return {field: getattr(memory, f"{field}_group_id") for field, _ in _MEMORY_GROUP_FIELDS}


class AppSettings(BaseSettings):
    """Application-level settings."""

    max_chat_turn_chars: int = Field(default=12000, alias="MAX_CHAT_TURN_CHARS")
    max_context_tokens: int = Field(default=4000, alias="MAX_CONTEXT_TOKENS")
    max_embedding_chars: int = Field(default=12000, alias="MAX_EMBEDDING_CHARS")

    write_semaphore_limit: int = Field(default=2, alias="WRITE_SEMAPHORE_LIMIT")

    conversation_buffer_max_messages: int = Field(
        default=12,
        ge=1,
        alias="CONVERSATION_BUFFER_MAX_MESSAGES",
    )
    recent_memories_max_size: int = Field(default=20, alias="RECENT_MEMORIES_MAX_SIZE")

    rate_limit_max_attempts: int = Field(default=12, alias="RATE_LIMIT_MAX_ATTEMPTS")
    rate_limit_base_sleep: float = Field(default=2.0, alias="RATE_LIMIT_BASE_SLEEP")

    model_config = {"env_file": ".env", "extra": "ignore"}


class Config:
    """Main configuration class aggregating all settings."""

    def __init__(self):
        self.db = DatabaseSettings()
        self.llm = LLMSettings()
        self.cache = CacheSettings()
        self.memory = MemorySettings()
        self.app = AppSettings()

    def validate(self) -> list[str]:
        """Validate configuration and return list of errors."""
        errors = []

        if not self.db.neo4j_uri:
            errors.append("NEO4J_URI is required")
        if not self.db.neo4j_user:
            errors.append("NEO4J_USER is required")
        if not self.db.neo4j_password:
            errors.append("NEO4J_PASSWORD is required")
        if not self.llm.openai_api_key:
            errors.append("OPENAI_API_KEY is required")

        errors.extend(memory_namespace_errors(self.memory))
        return errors


@lru_cache(maxsize=1)
def get_config() -> Config:
    """Get singleton configuration instance."""
    return Config()


class Settings:
    """Legacy settings compatibility shim. Prefer get_config()."""

    def __init__(self):
        config = get_config()

        # Compatibility-only flags from the pre-SimpleChatAgent flow. Current
        # runtime chat persistence/retrieval does not consult these values, so
        # they stay out of active MemorySettings while preserving legacy attrs.
        self.CHAT_SAVE_EPISODES = _env_flag("CHAT_SAVE_EPISODES")
        self.CHAT_SAVE_BOT_EPISODES = _env_flag("CHAT_SAVE_BOT_EPISODES")
        self.CHAT_USE_GRAPHITI_SEARCH = _env_flag("CHAT_USE_GRAPHITI_SEARCH")

        self.EXPERIENCE_GROUP_ID = config.memory.experience_group_id
        self.KNOWLEDGE_GROUP_ID = config.memory.knowledge_group_id
        self.PERSONAL_GROUP_ID = config.memory.personal_group_id
        self.PROJECT_GROUP_ID = config.memory.project_group_id


settings = Settings()
