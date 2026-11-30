"""Adapter registry and route definitions (§43).

``AdapterRegistry`` maps an **adapter key** to its adapter; an alias maps to an
ordered fallback :class:`Route` of ``(adapter_key, model)`` candidates.  A key
is the provider name for provider-keyed registries (tests/embedders) and
``profile:<name>`` / ``fallback:<index>`` for host-built registries, where the
same provider may expose several services with different endpoints or
credentials.  Route resolution (pinning, capability filtering) lives in
:mod:`linteum_agent.runtime.llm.router`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .canonical import Capabilities
from .errors import DuplicateAdapter, NoAdapter


def profile_adapter_key(name: str) -> str:
    """Adapter identity for one ``agent.profiles.<name>`` entry."""
    return f"profile:{name}"


def fallback_adapter_key(index: int) -> str:
    """Adapter identity for one ``agent.fallbacks[index]`` entry."""
    return f"fallback:{index}"


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict = {}
        self._aliases: dict = {}

    # -- adapters -----------------------------------------------------------
    def register(self, adapter, *, key: Optional[str] = None) -> None:
        adapter_key = key or adapter.provider
        if adapter_key in self._adapters:
            raise DuplicateAdapter(adapter_key)
        self._adapters[adapter_key] = adapter

    def get(self, key: str):
        try:
            return self._adapters[key]
        except KeyError as exc:
            raise NoAdapter(f"no adapter registered for {key!r}") from exc

    def has(self, key: str) -> bool:
        return key in self._adapters

    def providers(self) -> tuple:
        """Registered adapter keys (provider names for provider-keyed use)."""
        return tuple(self._adapters.keys())

    # -- aliases ------------------------------------------------------------
    def alias(
        self,
        name: str,
        chain,
        *,
        pin_per_session: bool = True,
        require: frozenset = frozenset(),
    ) -> "Route":
        route = Route(name, tuple(tuple(c) for c in chain), pin_per_session, require)
        self._aliases[name] = route
        return route

    def route(self, alias: str) -> Optional["Route"]:
        return self._aliases.get(alias)


@dataclass(frozen=True)
class Route:
    alias: str
    chain: tuple                     # ((adapter_key, model), ...) preferred first
    pin_per_session: bool = True     # lock adapter/model within a session (I25)
    require: frozenset = field(default_factory=frozenset)  # required capabilities (§43)


#: Which Capabilities attribute each requirement name maps to (§43).
_REQUIREMENTS = {
    "tools": "tools",
    "reasoning": "reasoning",
    "json_mode": "json_mode",
    "strict_schema": "strict_schema",
}


def satisfies(cap: Capabilities, require: frozenset) -> bool:
    for name in require:
        attr = _REQUIREMENTS.get(name, name)
        if not getattr(cap, attr, False):
            return False
    return True
