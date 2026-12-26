"""AgentState + Budget: the pure, replayable state of one session (§17, §20.1).

``AgentState`` holds **only final results** — never ``delta`` streams (I4).  Every
field is JSON-serialisable so a checkpoint is just ``json.dumps(state.to_dict())``
and recovery is ``reduce`` replayed over the WAL (§47).

Two invariants are checked here so they can be asserted in tests and at
checkpoint boundaries:

* **I2** — ``phase == "idle"`` implies ``pending`` is empty.
* **I15** — no single ``messages`` entry exceeds ``INLINE_LIMIT`` (oversized
  payloads must already have been externalised to ``art:`` references).

``Budget`` deliberately contains **no clock call**: elapsed wall-time is derived
from ``state.last_ts`` (set from ``ev.ts``), keeping the reducer free of
``time.time()`` so it stays replayable (§18.1).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

from ...bus.event import INLINE_LIMIT, Event
from ..instructions.payload import (
    is_instruction_message,
    validate_instruction_message,
)
from ..context import (
    CHECKPOINT_VERSION,
    COMPACTION_REASONS,
    COMPACTION_STABILITIES,
    checkpoint_estimate,
    checkpoint_text,
    content_hash,
    estimate_content_tokens,
)
from . import phases

#: Checkpoint envelope version.  The current code writes 3 and accepts older
#: envelopes; a schema-1 compaction record inside any envelope is rejected by
#: :func:`validate_compaction_records_for_restore`.
STATE_SCHEMA_VERSION = 3

#: Compaction-record schema is a separate compatibility gate from the envelope.
COMPACTION_RECORD_SCHEMA = 2


class LegacyCompactionStateError(ValueError):
    """The checkpoint carries unsupported compaction records."""

    def __init__(self, session_id: str, record_index: int, schema):
        self.session_id = session_id
        self.record_index = record_index
        self.schema = schema
        super().__init__(
            "session contains unsupported context-compaction state "
            f"(record[{record_index}] schema={schema!r}); "
            "start a new session or delete this session"
        )


class InvalidCompactionStateError(ValueError):
    """The checkpoint carries a damaged / unsupported compaction record."""

    def __init__(self, session_id: str, record_index: int, detail: str):
        self.session_id = session_id
        self.record_index = record_index
        self.detail = detail
        super().__init__(
            "session contains invalid context-compaction state "
            f"(record[{record_index}]): {detail}"
        )


class UnsupportedStateVersionError(ValueError):
    """The checkpoint envelope version is newer than this code."""

    def __init__(self, version):
        self.version = version
        super().__init__(
            f"unsupported checkpoint schema_version: {version!r}"
        )


def validate_compaction_records_for_restore(
    records: list, messages: list, *, session_id: str,
) -> None:
    """Structural/contract restore check for ``AgentState.compactions``.

    Token prices and the checkpoint text are deliberately **not** recomputed:
    a current schema=2 snapshot must stay loadable even if the estimator or
    the frame template changes later.  ``invariant_violations()`` keeps the
    full arithmetic check for tests and health probes.
    """
    last_to = 0
    seen: set[str] = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise InvalidCompactionStateError(
                session_id, index, "record is not a mapping",
            )
        schema = record.get("schema")
        if schema is None or schema == 1:
            raise LegacyCompactionStateError(session_id, index, schema)
        if schema != COMPACTION_RECORD_SCHEMA:
            raise InvalidCompactionStateError(
                session_id, index, f"unsupported schema {schema!r}",
            )
        request_id = record.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise InvalidCompactionStateError(
                session_id, index, "request_id is invalid",
            )
        if request_id in seen:
            raise InvalidCompactionStateError(
                session_id, index, "duplicate request_id",
            )
        seen.add(request_id)
        try:
            start = int(record["from_index"])
            end = int(record["to_index"])
        except (KeyError, TypeError, ValueError):
            raise InvalidCompactionStateError(
                session_id, index, "range is invalid",
            ) from None
        if not 0 <= start < end <= len(messages) or start != last_to:
            raise InvalidCompactionStateError(
                session_id, index,
                f"range [{start},{end}) is not contiguous",
            )
        last_to = end
        if not isinstance(record.get("summary"), str) \
                or not record["summary"].strip():
            raise InvalidCompactionStateError(
                session_id, index, "summary must be non-empty text",
            )
        if record.get("checkpoint_version") != CHECKPOINT_VERSION:
            raise InvalidCompactionStateError(
                session_id, index, "checkpoint_version is unsupported",
            )
        if not isinstance(record.get("prompt_version"), str) \
                or not record["prompt_version"]:
            raise InvalidCompactionStateError(
                session_id, index, "prompt_version is invalid",
            )
        if record.get("reason") not in COMPACTION_REASONS:
            raise InvalidCompactionStateError(
                session_id, index, "reason is invalid",
            )
        if record.get("stability") not in COMPACTION_STABILITIES:
            raise InvalidCompactionStateError(
                session_id, index, "stability is invalid",
            )
        for name in ("source_digest", "range_digest"):
            if not isinstance(record.get(name), str) or not record[name]:
                raise InvalidCompactionStateError(
                    session_id, index, f"{name} is invalid",
                )
        for name in ("tokens", "range_tokens", "checkpoint_tokens", "freed_tokens"):
            if not isinstance(record.get(name), int) \
                    or isinstance(record.get(name), bool):
                raise InvalidCompactionStateError(
                    session_id, index, f"{name} is invalid",
                )
        if not isinstance(record.get("summarizer"), str) \
                or not record["summarizer"]:
            raise InvalidCompactionStateError(
                session_id, index, "summarizer is invalid",
            )
        if not isinstance(record.get("fallback"), bool):
            raise InvalidCompactionStateError(
                session_id, index, "fallback must be bool",
            )
        chunks = record.get("chunks")
        if not isinstance(chunks, int) or isinstance(chunks, bool) or chunks < 1:
            raise InvalidCompactionStateError(
                session_id, index, "chunks is invalid",
            )
        usage = record.get("usage")
        if not isinstance(usage, dict) or any(
            key not in ("input_tokens", "output_tokens", "cache_read_tokens")
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            for key, value in usage.items()
        ):
            raise InvalidCompactionStateError(
                session_id, index, "usage is invalid",
            )


#: Fixed reducer-side retention for terminal background tasks.  This is a
#: **constant**, not host configuration, so replay is identical regardless of
#: the process's current ``agent.background.max_terminal_tasks`` (§7.1 / R7).
BACKGROUND_TERMINAL_RETAIN = 32

#: Bounded projection of compaction transaction outcomes (spec §4.1).  It is
#: not a view source; it only lets "failed before a late applied" win across a
#: checkpoint boundary, where the earlier ``failed`` fact is no longer replayed.
COMPACTION_TERMINAL_RETAIN = 64

#: Task states the background manager may publish.  ``terminal`` is an internal
#: manager state only; the reducer sees one of the concrete terminal statuses.
BACKGROUND_STATUSES = frozenset({
    "queued", "running", "stopping", "completed", "failed", "stopped", "lost",
})
BACKGROUND_TERMINAL_STATUSES = frozenset({
    "completed", "failed", "stopped", "lost",
})

_COMPACTION_USAGE_KEYS = frozenset({
    "input_tokens", "output_tokens", "cache_read_tokens",
})


def _compaction_record_problems(
    record: dict, index: int, start: int, end: int,
) -> list:
    """Validate the full compaction record shape (spec §4.5 / §6.7)."""
    problems: list = []
    prefix = f"COMPACTION: record[{index}]"
    request_id = record.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        problems.append(f"{prefix} request_id is invalid")
    summary = record.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        problems.append(f"{prefix} summary must be non-empty text")
        summary = ""
    version = record.get("checkpoint_version")
    version_ok = version == CHECKPOINT_VERSION
    if not version_ok:
        problems.append(f"{prefix} checkpoint_version is unsupported")
    tokens = record.get("tokens")
    expected_tokens = estimate_content_tokens(summary)
    if not isinstance(tokens, int) or isinstance(tokens, bool) \
            or tokens != expected_tokens:
        problems.append(f"{prefix} tokens do not match the summary")
    try:
        range_tokens = int(record["range_tokens"])
        checkpoint_tokens = int(record["checkpoint_tokens"])
        freed_tokens = int(record["freed_tokens"])
    except (KeyError, TypeError, ValueError):
        problems.append(f"{prefix} token prices are invalid")
    else:
        if version_ok:
            expected_checkpoint = estimate_content_tokens(
                checkpoint_text(version, start, end, summary)
            )
            if checkpoint_tokens != expected_checkpoint:
                problems.append(
                    f"{prefix} checkpoint_tokens do not match the checkpoint"
                )
        if checkpoint_tokens >= range_tokens:
            problems.append(f"{prefix} checkpoint is not smaller than the range")
        if freed_tokens != range_tokens - checkpoint_tokens:
            problems.append(f"{prefix} freed_tokens is inconsistent")
        if freed_tokens <= 0:
            problems.append(f"{prefix} frees no tokens")
    for name in ("source_digest", "range_digest"):
        if not isinstance(record.get(name), str) or not record.get(name):
            problems.append(f"{prefix} {name} is invalid")
    if record.get("reason") not in (
        "pressure", "overflow", "manual", "model_switch",
    ):
        problems.append(f"{prefix} reason is invalid")
    if record.get("stability") not in ("view", "range"):
        problems.append(f"{prefix} stability is invalid")
    if not isinstance(record.get("summarizer"), str) \
            or not record.get("summarizer"):
        problems.append(f"{prefix} summarizer is invalid")
    if not isinstance(record.get("fallback"), bool):
        problems.append(f"{prefix} fallback must be a bool")
    chunks = record.get("chunks")
    if not isinstance(chunks, int) or isinstance(chunks, bool) or chunks < 1:
        problems.append(f"{prefix} chunks must be >= 1")
    usage = record.get("usage")
    if not isinstance(usage, dict) or any(
        key not in _COMPACTION_USAGE_KEYS
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
        for key, value in usage.items()
    ):
        problems.append(f"{prefix} usage must be canonical numeric fields")
    if not isinstance(record.get("prompt_version"), str) \
            or not record.get("prompt_version"):
        problems.append(f"{prefix} prompt_version is invalid")
    if "summary_ref" in record:
        problems.append(f"{prefix} records must not carry summary_ref")
    return problems


@dataclass
class Budget:
    """Session budget limits (0 = unlimited) plus usage counters.

    Limits cover token spend (``tokens``), cost (``usd``), wall-clock
    (``wall_ms``) and loop count (``rounds``).  ``rounds`` caps the number of
    LLM requests the agent may issue: because ``state.round`` is the index of the
    upcoming request, ``round >= rounds`` pauses the session once ``rounds``
    requests have already gone out.

    ``started_ms`` is a wall-clock start supplied by the host; the reducer never
    reads the clock — :meth:`check` uses ``state.last_ts`` (from ``ev.ts``).
    """

    tokens: int = 0
    usd: float = 0.0
    wall_ms: int = 0
    started_ms: float = 0.0
    rounds: int = 0

    def check(self, state: "AgentState") -> Optional[str]:
        """Return a human-readable overrun reason, or ``None`` if within budget."""
        if self.tokens and state.tokens_used > self.tokens:
            return f"tokens {state.tokens_used} > {self.tokens}"
        if self.usd and state.usd_used > self.usd:
            return f"usd {state.usd_used:.6f} > {self.usd:.6f}"
        if self.wall_ms and self.started_ms and state.last_ts:
            elapsed_ms = (state.last_ts - self.started_ms) * 1000.0
            if elapsed_ms > self.wall_ms:
                return f"wall {elapsed_ms:.0f}ms > {self.wall_ms}ms"
        if self.rounds and state.round >= self.rounds:
            return f"rounds {state.round} >= {self.rounds}"
        return None

    def to_dict(self) -> dict:
        return {
            "tokens": self.tokens,
            "usd": self.usd,
            "wall_ms": self.wall_ms,
            "started_ms": self.started_ms,
            "rounds": self.rounds,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Budget":
        return cls(
            tokens=int(data.get("tokens", 0)),
            usd=float(data.get("usd", 0.0)),
            wall_ms=int(data.get("wall_ms", 0)),
            started_ms=float(data.get("started_ms", 0.0)),
            rounds=int(data.get("rounds", 0)),
        )


@dataclass
class AgentState:
    """The replayable state of a single agent session (§17)."""

    session_id: str
    trace_id: str
    phase: str = phases.IDLE
    messages: list = field(default_factory=list)      # final results only (I4)
    pending: set = field(default_factory=set)          # unfinished call_ids
    #: ``call_id`` subset of ``pending`` routed to ``subagent.*`` instead of
    #: ``tool.call.*`` (subagent design §6.3).  It is only a routing marker; the
    #: convergence barrier still uses ``pending``.
    pending_subagents: set = field(default_factory=set)
    #: Terminal ``call_id`` values whose child usage was already added to the
    #: parent budget.  Monotone: guarantees at-most-once accounting on replay or
    #: duplicate terminals (subagent design §6.4 / S13).
    subagent_usage_accounted: set = field(default_factory=set)
    #: ``call_id`` subset of ``pending`` routed to ``background.*`` (the
    #: ``start`` / ``stop`` / ``list_tasks`` calls).  Task ids never enter
    #: ``pending`` (async ReAct design v0.1 T3).
    pending_background: set = field(default_factory=set)
    #: Foreground calls for which ``background.adopt.requested`` was published
    #: and no outcome has arrived yet.  Bookkeeping only: pairing an adopted
    #: call is gated by ``call_id in pending`` + ``adopted:true``, because the
    #: real terminal may win the race and remove the id first (steering §6.1).
    promote_pending: set = field(default_factory=set)
    #: ``task_id -> {task_id,name,kind,status,start_call_id,started_seq,
    #: finished_seq,output_ref,code,error}``.  Only references/summaries are
    #: stored — never the full task output (§7.1 / I11).
    background: dict = field(default_factory=dict)
    #: Background task ids whose subagent usage was added to the parent budget.
    #: Monotone, so duplicate/replayed terminals are counted at most once.
    background_usage_accounted: set = field(default_factory=set)
    #: Messages that arrived while a reasoning step was in flight.  They are
    #: flushed into ``messages`` immediately before the next request so provider
    #: message ordering stays ``assistant(tool_calls) → tool → user`` (D7).
    step_inbox: list = field(default_factory=list)
    cancelled: set = field(default_factory=set)        # call_ids voided by an interrupt (§16.3)
    interrupt_pending: bool = False                    # awaiting an interrupted LLM completion to tag
    plan: list = field(default_factory=list)
    round: int = 0
    budget: Budget = field(default_factory=Budget)
    seq: int = 0
    version: int = 0
    config_digest: str = ""
    plugin_versions: dict = field(default_factory=dict)
    bound_model: Optional[str] = None                  # session-pinned provider/model (I25)
    inflight_request_id: Optional[str] = None          # event id of the live ``llm.request`` (correlation)
    # ── budget accounting (updated from llm.completed usage) ──
    tokens_used: int = 0
    usd_used: float = 0.0
    # ── last observed event time (drives budget wall check; no clock in reducer) ──
    last_ts: float = 0.0
    # ── last applied bus event seq: the WAL replay anchor (checkpoint.seq) ──
    last_event_seq: int = 0
    # ── derived-context compaction records (summary text is inline; artifacts
    #    are only transport for oversized WAL payloads) ──
    compactions: list = field(default_factory=list)
    pending_compaction: Optional[dict] = None
    #: ``request_id -> "applied" | "failed"`` terminal projection (spec §4.1).
    compaction_terminals: dict = field(default_factory=dict)
    #: Persistent tool-output reductions (compaction design §3.2).  Each record
    #: replaces one ``tool`` message's content in every later derived view; the
    #: original stays in ``messages`` / the WAL for audit.
    reductions: list = field(default_factory=list)
    pending_reduction: Optional[dict] = None
    last_context_digest: str = ""

    # -- transitions --------------------------------------------------------
    def set_phase(self, new: str) -> None:
        """Move to ``new``, enforcing the static transition table (§17)."""
        phases.assert_transition(self.phase, new)
        self.phase = new

    def note_compaction_terminal(self, request_id: str, status: str) -> None:
        """Project one compaction outcome into the bounded terminal map."""
        self.compaction_terminals[str(request_id)] = status
        while len(self.compaction_terminals) > COMPACTION_TERMINAL_RETAIN:
            self.compaction_terminals.pop(next(iter(self.compaction_terminals)))

    @staticmethod
    def _image_content_problems(message: dict, prefix: str) -> list:
        """Validate Phase-1 image blocks inside one message's content list."""
        content = message.get("content")
        if not isinstance(content, list):
            return []
        from ..images.model import validate_image_block

        problems: list = []
        role = message.get("role")
        for index, part in enumerate(content):
            if not isinstance(part, dict) or part.get("type") != "image":
                continue
            if role not in ("user", "tool"):
                problems.append(
                    f"IMAGE: {prefix} content[{index}] image is only allowed "
                    "in user or tool messages"
                )
                continue
            if role == "user" and is_instruction_message(message):
                problems.append(
                    f"IMAGE: {prefix} content[{index}] instruction message "
                    "may not carry images"
                )
                continue
            problem = validate_image_block(
                part, require_metadata=False, strict_ref=False,
            )
            if problem is not None:
                problems.append(f"IMAGE: {prefix} content[{index}] {problem}")
        return problems

    # -- invariant checks ---------------------------------------------------
    def invariant_violations(self) -> list:
        """Return the list of broken invariants (empty == healthy)."""
        problems: list = []
        if self.phase == phases.IDLE and self.pending:  # I2
            problems.append(f"I2: idle with non-empty pending {sorted(self.pending)}")
        if self.phase == phases.IDLE and self.pending_subagents:  # S3
            problems.append(
                "I2: idle with non-empty pending_subagents "
                f"{sorted(self.pending_subagents)}"
            )
        if not self.pending_subagents <= self.pending:  # S3
            problems.append(
                "S3: pending_subagents is not a subset of pending "
                f"{sorted(self.pending_subagents - self.pending)}"
            )
        if not self.pending_background <= self.pending:  # B1 (§7.1)
            problems.append(
                "B1: pending_background is not a subset of pending "
                f"{sorted(self.pending_background - self.pending)}"
            )
        if not self.promote_pending <= self.pending:  # S3 (steering v0.1)
            problems.append(
                "S3: promote_pending is not a subset of pending "
                f"{sorted(self.promote_pending - self.pending)}"
            )
        overlap = self.promote_pending & self.cancelled
        if overlap:  # S3
            problems.append(
                f"S3: promote_pending overlaps cancelled {sorted(overlap)}"
            )
        if self.phase == phases.IDLE:
            if self.pending_background:  # T5
                problems.append(
                    "T5: idle with non-empty pending_background "
                    f"{sorted(self.pending_background)}"
                )
            if self.promote_pending:  # S3
                problems.append(
                    "S3: idle with non-empty promote_pending "
                    f"{sorted(self.promote_pending)}"
                )
            if self.step_inbox:  # T5
                problems.append(
                    f"T5: idle with non-empty step_inbox ({len(self.step_inbox)})"
                )
        for task_id, meta in self.background.items():
            if not isinstance(meta, dict):
                problems.append(f"B2: background[{task_id!r}] is not a mapping")
                continue
            if meta.get("task_id") != task_id:
                problems.append(
                    f"B2: background[{task_id!r}].task_id is "
                    f"{meta.get('task_id')!r}"
                )
            status = meta.get("status")
            if status not in BACKGROUND_STATUSES:
                problems.append(
                    f"B2: background[{task_id!r}] has status {status!r}"
                )
            if status in BACKGROUND_TERMINAL_STATUSES:
                started = meta.get("started_seq")
                finished = meta.get("finished_seq")
                try:
                    if int(finished) < int(started):
                        problems.append(
                            f"B2: background[{task_id!r}] finished_seq "
                            f"{finished} < started_seq {started}"
                        )
                except (TypeError, ValueError):
                    problems.append(
                        f"B2: background[{task_id!r}] has invalid seq metadata"
                    )
        for index, msg in enumerate(self.messages):
            size = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
            if size > INLINE_LIMIT:  # I15
                problems.append(f"I15: message[{index}] is {size}B > {INLINE_LIMIT}B")
            if is_instruction_message(msg):
                problem = validate_instruction_message(msg)
                if problem is not None:
                    problems.append(
                        f"INSTR: messages[{index}] {problem}"
                    )
            if isinstance(msg, dict):
                problems.extend(self._image_content_problems(
                    msg, f"messages[{index}]",
                ))
        for index, msg in enumerate(self.step_inbox):
            size = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
            if size > INLINE_LIMIT:  # I15 / T5
                problems.append(
                    f"I15: step_inbox[{index}] is {size}B > {INLINE_LIMIT}B"
                )
            if is_instruction_message(msg):
                problem = validate_instruction_message(msg)
                if problem is not None:
                    problems.append(
                        f"INSTR: step_inbox[{index}] {problem}"
                    )
            if isinstance(msg, dict):
                problems.extend(self._image_content_problems(
                    msg, f"step_inbox[{index}]",
                ))
        last_to = 0
        compaction_requests: set = set()
        for index, record in enumerate(self.compactions):
            if not isinstance(record, dict):
                problems.append(f"COMPACTION: record[{index}] is malformed")
                continue
            try:
                start = int(record["from_index"])
                end = int(record["to_index"])
            except (KeyError, TypeError, ValueError):
                problems.append(f"COMPACTION: record[{index}] is malformed")
                continue
            if start != last_to:
                problems.append(
                    f"COMPACTION: record[{index}] starts at {start}, expected {last_to}"
                )
            if end <= start or end > len(self.messages):
                problems.append(
                    f"COMPACTION: record[{index}] range [{start},{end}) is invalid"
                )
            last_to = end
            if record.get("schema") != COMPACTION_RECORD_SCHEMA:
                problems.append(
                    f"COMPACTION: record[{index}] schema is unsupported"
                )
                continue
            problems.extend(
                _compaction_record_problems(record, index, start, end)
            )
            request_id = record.get("request_id")
            if isinstance(request_id, str) and request_id:
                if request_id in compaction_requests:
                    problems.append(
                        f"COMPACTION: duplicate request_id {request_id!r}"
                    )
                compaction_requests.add(request_id)
        if self.pending_compaction is not None:
            if self.phase != phases.THINKING:
                problems.append(
                    f"COMPACTION: pending compaction while phase={self.phase!r}"
                )
            pending = self.pending_compaction
            if not isinstance(pending, dict):
                problems.append("COMPACTION: pending_compaction is not a mapping")
            else:
                required = (
                    "request_id", "from_index", "to_index", "source_digest",
                    "range_digest", "reason", "stability", "target_tokens",
                    "range_tokens",
                )
                missing = [key for key in required if key not in pending]
                if missing:
                    problems.append(
                        "COMPACTION: pending_compaction missing "
                        + ", ".join(missing)
                    )
                if not isinstance(pending.get("request_id"), str) \
                        or not pending.get("request_id"):
                    problems.append(
                        "COMPACTION: pending_compaction request_id is invalid"
                    )
                for name in ("source_digest", "range_digest"):
                    if not isinstance(pending.get(name), str) \
                            or not pending.get(name):
                        problems.append(
                            f"COMPACTION: pending_compaction {name} is invalid"
                        )
                if pending.get("reason") not in (
                    "pressure", "overflow", "manual", "model_switch",
                ):
                    problems.append(
                        "COMPACTION: pending_compaction reason is invalid"
                    )
                if pending.get("stability") not in ("view", "range"):
                    problems.append(
                        "COMPACTION: pending_compaction stability is invalid"
                    )
                try:
                    start = int(pending.get("from_index"))
                    end = int(pending.get("to_index"))
                    target = int(pending.get("target_tokens"))
                    range_tokens = int(pending.get("range_tokens"))
                except (TypeError, ValueError):
                    problems.append(
                        "COMPACTION: pending_compaction range/prices are invalid"
                    )
                else:
                    if not 0 <= start < end <= len(self.messages):
                        problems.append(
                            "COMPACTION: pending_compaction range "
                            f"[{start},{end}) is invalid"
                        )
                    if target < 1 or range_tokens < 0:
                        problems.append(
                            "COMPACTION: pending_compaction prices are invalid"
                        )
                    elif 0 <= start < end <= len(self.messages):
                        if range_tokens <= checkpoint_estimate(
                            target, CHECKPOINT_VERSION, start, end,
                        ):
                            problems.append(
                                "COMPACTION: pending_compaction range is not "
                                "strictly larger than the checkpoint estimate"
                            )
        for request_id, status in self.compaction_terminals.items():
            if not isinstance(request_id, str) or not request_id:
                problems.append(
                    "COMPACTION: compaction_terminals has an invalid request_id"
                )
            if status not in ("applied", "failed"):
                problems.append(
                    f"COMPACTION: compaction_terminals[{request_id!r}] has "
                    f"status {status!r}"
                )
        if len(self.compaction_terminals) > COMPACTION_TERMINAL_RETAIN:
            problems.append(
                "COMPACTION: compaction_terminals exceeds "
                f"{COMPACTION_TERMINAL_RETAIN} entries"
            )
        reduction_indices: set = set()
        for index, record in enumerate(self.reductions):
            if not isinstance(record, dict):
                problems.append(f"REDUCTION: record[{index}] is not a mapping")
                continue
            try:
                message_index = int(record["message_index"])
                original_tokens = int(record["original_tokens"])
                tokens = int(record["tokens"])
            except (KeyError, TypeError, ValueError):
                problems.append(f"REDUCTION: record[{index}] is malformed")
                continue
            if message_index in reduction_indices:
                problems.append(
                    f"REDUCTION: duplicate record for message_index {message_index}"
                )
            reduction_indices.add(message_index)
            for name in ("request_id", "original_hash", "reducer", "source_digest"):
                value = record.get(name)
                if not isinstance(value, str) or not value:
                    problems.append(
                        f"REDUCTION: record[{index}] {name} must be a non-empty string"
                    )
            if not 0 <= message_index < len(self.messages):
                problems.append(
                    f"REDUCTION: record[{index}] index {message_index} is out of range"
                )
            else:
                message = self.messages[message_index]
                if not isinstance(message, dict):
                    problems.append(
                        f"REDUCTION: record[{index}] targets a malformed message"
                    )
                else:
                    if message.get("role") != "tool":
                        problems.append(
                            f"REDUCTION: record[{index}] targets a non-tool message"
                        )
                    if message.get("tool_call_id") != record.get("tool_call_id"):
                        problems.append(
                            f"REDUCTION: record[{index}] tool_call_id mismatch"
                        )
                    try:
                        actual_hash = content_hash(message.get("content"))
                    except Exception:  # noqa: BLE001 - state must stay JSON
                        problems.append(
                            f"REDUCTION: record[{index}] original content is not JSON"
                        )
                    else:
                        if record.get("original_hash") != actual_hash:
                            problems.append(
                                f"REDUCTION: record[{index}] original_hash mismatch"
                            )
            content = record.get("content")
            if not content:
                problems.append(f"REDUCTION: record[{index}] has empty content")
            if tokens >= original_tokens:
                problems.append(
                    f"REDUCTION: record[{index}] tokens {tokens} >= "
                    f"original_tokens {original_tokens}"
                )
            try:
                content_tokens = estimate_content_tokens(content)
            except Exception:  # noqa: BLE001 - state must stay JSON
                problems.append(
                    f"REDUCTION: record[{index}] content is not JSON"
                )
            else:
                if content_tokens != tokens:
                    problems.append(
                        f"REDUCTION: record[{index}] tokens do not match content"
                    )
        if self.pending_reduction is not None:
            pending = self.pending_reduction
            if not isinstance(pending, dict):
                problems.append("REDUCTION: pending_reduction is not a mapping")
            else:
                required = (
                    "request_id", "message_index", "tool_call_id",
                    "original_hash", "original_tokens", "source_digest", "reason",
                )
                missing = [key for key in required if key not in pending]
                if missing:
                    problems.append(
                        "REDUCTION: pending_reduction missing "
                        + ", ".join(missing)
                    )
                if not isinstance(pending.get("request_id"), str) \
                        or not pending.get("request_id"):
                    problems.append(
                        "REDUCTION: pending_reduction request_id is invalid"
                    )
                try:
                    int(pending.get("message_index"))
                except (TypeError, ValueError):
                    problems.append(
                        "REDUCTION: pending_reduction message_index is invalid"
                    )
                if not isinstance(pending.get("source_digest"), str):
                    problems.append(
                        "REDUCTION: pending_reduction source_digest is invalid"
                    )
                if pending.get("reason") not in (
                    "pressure", "overflow", "manual", "model_switch",
                ):
                    problems.append(
                        "REDUCTION: pending_reduction reason is invalid"
                    )
                if self.phase != phases.THINKING:
                    problems.append(
                        f"REDUCTION: pending reduction while phase={self.phase!r}"
                    )
            if self.pending_compaction is not None:
                problems.append(
                    "REDUCTION: pending reduction and compaction coexist"
                )
        return problems

    def assert_invariants(self) -> None:
        problems = self.invariant_violations()
        if problems:
            raise AssertionError("; ".join(problems))

    # -- accounting ---------------------------------------------------------
    def observe(self, ev: Event) -> None:
        """Record the event clock and replay anchor (reducer-safe; no clock)."""
        self.last_ts = ev.ts
        self.last_event_seq = max(self.last_event_seq, int(ev.seq or 0))

    def add_usage(self, *, input_tokens: int = 0, output_tokens: int = 0, usd: float = 0.0) -> None:
        self.tokens_used += int(input_tokens) + int(output_tokens)
        self.usd_used += float(usd)

    # -- background helpers -------------------------------------------------
    def background_running_ids(self) -> list:
        """Outstanding task ids (queued/running/stopping), in sorted order."""
        return sorted(
            task_id for task_id, meta in self.background.items()
            if meta.get("status") in ("queued", "running", "stopping")
        )

    def prune_background(self, *, keep_task_id: Optional[str] = None) -> None:
        """Keep at most :data:`BACKGROUND_TERMINAL_RETAIN` terminal tasks.

        Running/stopping tasks are never pruned.  ``keep_task_id`` exempts the
        task this reducer step is processing so its notification can still read
        the metadata (§7.5).
        """
        terminal = [
            (int(meta.get("finished_seq") or 0), task_id)
            for task_id, meta in self.background.items()
            if meta.get("status") in BACKGROUND_TERMINAL_STATUSES
            and task_id != keep_task_id
        ]
        overflow = len(terminal) - BACKGROUND_TERMINAL_RETAIN
        if overflow <= 0:
            return
        for _, task_id in sorted(terminal)[:overflow]:
            self.background.pop(task_id, None)

    # -- (de)serialisation --------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "session_id": self.session_id,
            "trace_id": self.trace_id,
            "phase": self.phase,
            "messages": self.messages,
            "pending": sorted(self.pending),
            "pending_subagents": sorted(self.pending_subagents),
            "subagent_usage_accounted": sorted(self.subagent_usage_accounted),
            "pending_background": sorted(self.pending_background),
            "promote_pending": sorted(self.promote_pending),
            "background": {task_id: dict(meta) for task_id, meta in self.background.items()},
            "background_usage_accounted": sorted(self.background_usage_accounted),
            "step_inbox": [dict(message) for message in self.step_inbox],
            "cancelled": sorted(self.cancelled),
            "interrupt_pending": self.interrupt_pending,
            "plan": self.plan,
            "round": self.round,
            "budget": self.budget.to_dict(),
            "seq": self.seq,
            "version": self.version,
            "config_digest": self.config_digest,
            "plugin_versions": self.plugin_versions,
            "bound_model": self.bound_model,
            "inflight_request_id": self.inflight_request_id,
            "tokens_used": self.tokens_used,
            "usd_used": self.usd_used,
            "last_ts": self.last_ts,
            "last_event_seq": self.last_event_seq,
            "compactions": [dict(record) for record in self.compactions],
            "pending_compaction": dict(self.pending_compaction)
            if self.pending_compaction is not None else None,
            "compaction_terminals": dict(self.compaction_terminals),
            "reductions": [dict(record) for record in self.reductions],
            "pending_reduction": dict(self.pending_reduction)
            if self.pending_reduction is not None else None,
            "last_context_digest": self.last_context_digest,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AgentState":
        envelope = data.get("schema_version")
        if envelope is not None:
            try:
                envelope_version = int(envelope)
            except (TypeError, ValueError):
                raise UnsupportedStateVersionError(envelope) from None
            if envelope_version > STATE_SCHEMA_VERSION:
                raise UnsupportedStateVersionError(envelope)
        messages = list(data.get("messages", []))
        raw_compactions = data.get("compactions", []) or []
        validate_compaction_records_for_restore(
            list(raw_compactions), messages,
            session_id=str(data["session_id"]),
        )
        compactions = [dict(record) for record in raw_compactions]
        terminals = data.get("compaction_terminals")
        if not isinstance(terminals, dict):
            terminals = {}
        return cls(
            session_id=data["session_id"],
            trace_id=data["trace_id"],
            phase=data.get("phase", phases.IDLE),
            messages=messages,
            pending=set(data.get("pending", [])),
            pending_subagents=set(data.get("pending_subagents", [])),
            subagent_usage_accounted=set(data.get("subagent_usage_accounted", [])),
            pending_background=set(data.get("pending_background", [])),
            promote_pending=set(data.get("promote_pending", [])),
            background={
                str(task_id): dict(meta)
                for task_id, meta in (data.get("background") or {}).items()
            },
            background_usage_accounted=set(
                data.get("background_usage_accounted", [])
            ),
            step_inbox=[dict(message) for message in data.get("step_inbox", [])],
            cancelled=set(data.get("cancelled", [])),
            interrupt_pending=bool(data.get("interrupt_pending", False)),
            plan=list(data.get("plan", [])),
            round=int(data.get("round", 0)),
            budget=Budget.from_dict(data.get("budget", {})),
            seq=int(data.get("seq", 0)),
            version=int(data.get("version", 0)),
            config_digest=data.get("config_digest", ""),
            plugin_versions=dict(data.get("plugin_versions", {})),
            bound_model=data.get("bound_model"),
            inflight_request_id=data.get("inflight_request_id"),
            tokens_used=int(data.get("tokens_used", 0)),
            usd_used=float(data.get("usd_used", 0.0)),
            last_ts=float(data.get("last_ts", 0.0)),
            last_event_seq=int(data.get("last_event_seq", 0)),
            compactions=compactions,
            pending_compaction=dict(data["pending_compaction"])
            if data.get("pending_compaction") is not None else None,
            compaction_terminals={
                str(request_id): str(status)
                for request_id, status in terminals.items()
            },
            reductions=[dict(record) for record in data.get("reductions", [])],
            pending_reduction=dict(data["pending_reduction"])
            if data.get("pending_reduction") is not None else None,
            last_context_digest=data.get("last_context_digest", ""),
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)
