"""Configuration migrations (design §3.2).

Version 2 makes ``agent.profiles`` the only LLM configuration surface: the
former ``agent.llm`` block moves to ``agent.profiles.default`` and
``agent.default_profile`` is a plain pointer into that map.  Migration is
in-memory only; the next write persists the upgraded file.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .schema import (
    CONFIG_VERSION,
    DEFAULT_MODEL,
    DEFAULT_PROVIDER,
    ConfigError,
)


def migrate_config(raw: Mapping[str, Any]) -> tuple[dict, bool]:
    """Return ``(v2 raw mapping, migrated)``; raise on an unresolvable conflict.

    ``version`` is required to stay compatible with the pre-versioned files:
    a missing version is treated as the current version (the historical
    ``app_from_dict`` behavior), so a v2-shaped file with ``agent.llm`` fails
    with :data:`E_CONFIG_LEGACY` rather than being silently migrated.
    """
    if not isinstance(raw, Mapping):
        raise ConfigError(
            "config root must be a mapping", key="", code="E_CONFIG_PARSE",
        )
    data = copy.deepcopy(dict(raw))
    version = data.get("version", CONFIG_VERSION)
    if isinstance(version, bool) or not isinstance(version, int):
        raise ConfigError(
            "config version must be an integer", key="version",
            code="E_CONFIG_VERSION",
        )
    if version > CONFIG_VERSION:
        raise ConfigError(
            f"unsupported config version {version}; expected {CONFIG_VERSION}",
            key="version", code="E_CONFIG_VERSION",
            hint=f"rewrite the file with version: {CONFIG_VERSION} or upgrade linteum",
        )

    agent = data.get("agent")
    if version == CONFIG_VERSION:
        if isinstance(agent, Mapping) and "llm" in agent:
            raise ConfigError(
                "agent.llm is no longer supported; use agent.profiles",
                key="agent.llm", code="E_CONFIG_LEGACY",
                hint=(
                    "move the block to agent.profiles.<name> and point "
                    "agent.default_profile at it"
                ),
            )
        return data, False
    if version != 1:
        raise ConfigError(
            f"unsupported config version {version}; expected {CONFIG_VERSION}",
            key="version", code="E_CONFIG_VERSION",
            hint=f"rewrite the file with version: {CONFIG_VERSION}",
        )

    # -- v1 -> v2 -----------------------------------------------------------
    if agent is None:
        agent = {}
    elif not isinstance(agent, Mapping):
        # Leave the section untouched; app_from_dict reports the type error.
        data["version"] = CONFIG_VERSION
        return data, True
    else:
        agent = dict(agent)

    llm = agent.get("llm")
    profiles = agent.get("profiles")
    if profiles is None:
        profiles = {}
    if not isinstance(profiles, Mapping):
        raise ConfigError(
            "agent.profiles must be a mapping",
            key="agent.profiles", code="E_CONFIG_TYPE",
        )
    profiles = dict(profiles)
    if llm is not None and "default" in profiles:
        raise ConfigError(
            "agent.llm and agent.profiles.default are both defined",
            key="agent.llm", code="E_CONFIG_MIGRATION_CONFLICT",
            hint=(
                "merge the two blocks manually into one "
                "agent.profiles.default entry, then delete agent.llm"
            ),
        )
    if llm is not None:
        profiles["default"] = llm
        agent.pop("llm", None)

    default_name = agent.get("default_profile", "default")
    if not isinstance(default_name, str) or not default_name:
        default_name = "default"
    if llm is None and "default" not in profiles:
        # Preserve v1's in-memory default: an absent agent.llm still resolved
        # to the built-in provider/model, and v1 always synthesized a
        # ``default`` profile name, so subagent references (whose schema
        # defaults point at ``default``) remain valid regardless of
        # ``default_profile``.
        profiles["default"] = {
            "provider": DEFAULT_PROVIDER,
            "model": DEFAULT_MODEL,
        }

    agent["profiles"] = profiles
    if "default_profile" not in agent:
        agent["default_profile"] = "default"
    data["agent"] = agent
    data["version"] = CONFIG_VERSION
    return data, True


__all__ = ["migrate_config"]
