"""Configuration from environment variables.

Each MCP client (e.g. ``desktop``, ``assistant``) has its own bearer token for this
server and its own SplitPro API key, so every client acts as a specific
SplitPro user and can be revoked on its own.

    SPLITPRO_URL=http://splitpro:3000
    MCP_CLIENTS=desktop,assistant
    MCP_CLIENT_DESKTOP_TOKEN=<random, >= 32 chars>
    MCP_CLIENT_DESKTOP_SPLITPRO_KEY=spro_...
    MCP_CLIENT_DESKTOP_WRITE=true         # may add and edit expenses (always preview + confirm)
    MCP_DEFAULT_GROUP=Household            # optional, name or id
    MCP_ALLOWED_HOSTS=splitpro-mcp.example.lan
    MCP_TIME_ZONE=UTC
    MCP_DIGEST_LANGUAGE=en                 # en or de
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping

MIN_TOKEN_LENGTH = 32


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class ClientConfig:
    name: str
    token: str = field(repr=False)
    splitpro_key: str = field(repr=False)
    write: bool = False


@dataclass(frozen=True)
class Settings:
    splitpro_url: str
    clients: tuple[ClientConfig, ...]
    default_group: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    time_zone: str = "UTC"
    host: str = "0.0.0.0"
    port: int = 3002
    audit_log: str | None = "/data/audit.jsonl"
    digest_language: str = "en"


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env

    url = (env.get("SPLITPRO_URL") or "").strip().rstrip("/")
    if not url:
        raise ConfigError("SPLITPRO_URL is required")

    names = [n.strip().lower() for n in (env.get("MCP_CLIENTS") or "").split(",") if n.strip()]
    if not names:
        raise ConfigError("MCP_CLIENTS must list at least one client name")

    clients: list[ClientConfig] = []
    seen_tokens: set[str] = set()
    for name in names:
        prefix = f"MCP_CLIENT_{name.upper().replace('-', '_')}_"
        token = (env.get(prefix + "TOKEN") or "").strip()
        key = (env.get(prefix + "SPLITPRO_KEY") or "").strip()
        if len(token) < MIN_TOKEN_LENGTH:
            raise ConfigError(f"{prefix}TOKEN must be at least {MIN_TOKEN_LENGTH} characters")
        if token in seen_tokens:
            raise ConfigError(f"{prefix}TOKEN is reused by another client")
        if not key.startswith("spro_"):
            raise ConfigError(f"{prefix}SPLITPRO_KEY must be a SplitPro API key (spro_...)")
        seen_tokens.add(token)
        clients.append(ClientConfig(name=name, token=token, splitpro_key=key, write=_truthy(env.get(prefix + "WRITE"))))

    allowed_hosts = tuple(h.strip() for h in (env.get("MCP_ALLOWED_HOSTS") or "").split(",") if h.strip())

    lang = (env.get("MCP_DIGEST_LANGUAGE") or "en").strip().lower()
    if lang not in ("en", "de"):
        raise ConfigError("MCP_DIGEST_LANGUAGE must be 'en' or 'de'")

    return Settings(
        splitpro_url=url,
        clients=tuple(clients),
        default_group=(env.get("MCP_DEFAULT_GROUP") or "").strip() or None,
        allowed_hosts=allowed_hosts,
        time_zone=(env.get("MCP_TIME_ZONE") or "UTC").strip(),
        host=(env.get("MCP_HOST") or "0.0.0.0").strip(),
        port=int(env.get("MCP_PORT") or 3002),
        digest_language=lang,
        audit_log=(env.get("MCP_AUDIT_LOG", "/data/audit.jsonl").strip() or None),
    )
