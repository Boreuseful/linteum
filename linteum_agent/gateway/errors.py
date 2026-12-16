"""Gateway error codes and the ``error_info`` bridge (§5.5).

The gateway is a host layer, but its failures are still *data*: every command
error is reported with the same structured ``error_info`` shape the bus uses,
with ``source = "gateway"``.  Keeping this in one tiny module lets ``protocol``
stay free of bus imports for everything except this dependency-free helper.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from ..bus.error_info import ErrorSource, error_info

#: Protocol-level errors (§5.5).
E_PROTOCOL = "E_PROTOCOL"
E_PROTOCOL_VERSION = "E_PROTOCOL_VERSION"
E_BAD_FRAME = "E_BAD_FRAME"
E_UNKNOWN_COMMAND = "E_UNKNOWN_COMMAND"
E_PAYLOAD_TOO_LARGE = "E_PAYLOAD_TOO_LARGE"

#: Session / lifecycle errors.
E_SESSION_NOT_FOUND = "E_SESSION_NOT_FOUND"
E_SESSION_LOCKED = "E_SESSION_LOCKED"
E_SESSION_WORKSPACE = "E_SESSION_WORKSPACE"

#: Context-compaction state compatibility (P1).
E_CONTEXT_COMPACTION_LEGACY_STATE = "E_CONTEXT_COMPACTION_LEGACY_STATE"
E_CONTEXT_COMPACTION_STATE_INVALID = "E_CONTEXT_COMPACTION_STATE_INVALID"

#: Command semantics.
E_BUSY = "E_BUSY"
E_SLOW_CONSUMER = "E_SLOW_CONSUMER"
E_APPROVAL_GONE = "E_APPROVAL_GONE"
E_REQUEST_TIMEOUT = "E_REQUEST_TIMEOUT"
E_UNKNOWN_REF = "E_UNKNOWN_REF"
E_MODE_BUSY = "E_MODE_BUSY"

#: Explicit session-level model switching (§3.7).
E_PROFILE_BUSY = "E_PROFILE_BUSY"
E_PROFILE_UNAVAILABLE = "E_PROFILE_UNAVAILABLE"

#: Plugin management (plugin-design v0.3 §11.5.4).
E_PLUGIN_MANAGE_DISABLED = "E_PLUGIN_MANAGE_DISABLED"
E_PLUGIN_CONFIG = "E_PLUGIN_CONFIG"

#: Configuration management (web-config design §5.5).
E_CONFIG_MANAGE_DISABLED = "E_CONFIG_MANAGE_DISABLED"
E_CONFIG_LOCAL_ONLY = "E_CONFIG_LOCAL_ONLY"
E_CONFIG_IO = "E_CONFIG_IO"
E_CONFIG_UNAVAILABLE = "E_CONFIG_UNAVAILABLE"
E_CONFIG_READONLY = "E_CONFIG_READONLY"
E_CONFIG_RANGE = "E_CONFIG_RANGE"
E_CONFIG_COMPOSITE_UNSUPPORTED = "E_CONFIG_COMPOSITE_UNSUPPORTED"

#: Named LLM profile / fallback management (web-llm-profiles design §5.8).
E_CONFIG_PROFILE_EXISTS = "E_CONFIG_PROFILE_EXISTS"
E_CONFIG_PROFILE_INCOMPLETE = "E_CONFIG_PROFILE_INCOMPLETE"
E_CONFIG_PROFILE_IN_USE = "E_CONFIG_PROFILE_IN_USE"
E_CONFIG_PROFILE_NAME = "E_CONFIG_PROFILE_NAME"
E_CONFIG_PROFILE_NOT_FOUND = "E_CONFIG_PROFILE_NOT_FOUND"
E_CONFIG_PROFILE_RESERVED = "E_CONFIG_PROFILE_RESERVED"
E_CONFIG_LEGACY = "E_CONFIG_LEGACY"

#: Background task commands are only meaningful when the feature is enabled.
E_BACKGROUND_DISABLED = "E_BACKGROUND_DISABLED"

#: Internal fallback.
E_INTERNAL = "E_INTERNAL"

#: Stable location strings embedded in ``error_info``.
LOCATION_PROTOCOL = "linteum_agent.gateway.protocol"
LOCATION_SERVER = "linteum_agent.gateway.server.GatewayServer"
LOCATION_SESSION = "linteum_agent.gateway.session.SessionGateway"


class GatewayError(Exception):
    """A command/frame failure carrying a structured ``error_info`` payload."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        retryable: bool = False,
        context: Optional[Mapping[str, Any]] = None,
        location: Optional[str] = None,
        exc: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retryable = retryable
        self.context = dict(context or {})
        self.location = location
        self.info = error_info(
            code,
            source=ErrorSource.GATEWAY.value,
            location=location or LOCATION_PROTOCOL,
            message=self.message,
            exc=exc,
            retryable=retryable,
            enters_history=False,
            context=self.context,
        )

    def to_dict(self) -> dict:
        return self.info.to_dict()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"GatewayError({self.code!r}, {self.message!r})"


__all__ = [
    "E_APPROVAL_GONE",
    "E_BACKGROUND_DISABLED",
    "E_BAD_FRAME",
    "E_BUSY",
    "E_CONFIG_COMPOSITE_UNSUPPORTED",
    "E_CONFIG_IO",
    "E_CONFIG_LOCAL_ONLY",
    "E_CONFIG_MANAGE_DISABLED",
    "E_CONFIG_PROFILE_EXISTS",
    "E_CONFIG_PROFILE_INCOMPLETE",
    "E_CONFIG_PROFILE_IN_USE",
    "E_CONFIG_PROFILE_NAME",
    "E_CONFIG_PROFILE_NOT_FOUND",
    "E_CONFIG_PROFILE_RESERVED",
    "E_CONFIG_RANGE",
    "E_CONFIG_READONLY",
    "E_CONFIG_UNAVAILABLE",
    "E_CONTEXT_COMPACTION_LEGACY_STATE",
    "E_CONTEXT_COMPACTION_STATE_INVALID",
    "E_INTERNAL",
    "E_PAYLOAD_TOO_LARGE",
    "E_PLUGIN_CONFIG",
    "E_PLUGIN_MANAGE_DISABLED",
    "E_PROTOCOL",
    "E_PROTOCOL_VERSION",
    "E_REQUEST_TIMEOUT",
    "E_SESSION_LOCKED",
    "E_SESSION_NOT_FOUND",
    "E_SESSION_WORKSPACE",
    "E_SLOW_CONSUMER",
    "E_UNKNOWN_COMMAND",
    "E_UNKNOWN_REF",
    "GatewayError",
    "LOCATION_PROTOCOL",
    "LOCATION_SERVER",
    "LOCATION_SESSION",
]
