//! Manual context compaction: command state, cards, policy and history.
//!
//! The reducer is pure: frames update cards by `request_id`, the command result
//! only updates the local banner, and the policy block comes from the read-only
//! `session.context` command.

use serde_json::{Map, Value};

use super::artifacts::ArtifactViewerState;
use super::state::{Overlay, TuiState};
use super::transcript::{CompactionCard, CompactionStatus, Item};
use super::{CommandSpec, Effect, UiAction};
use crate::protocol::{CommandResult, ErrorInfo, Frame};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompactionCommand {
    Sending,
    Accepted {
        stage: Option<String>,
        request_id: Option<String>,
    },
    Rejected {
        reason: String,
        code: Option<String>,
    },
    NotStarted {
        request_id: Option<String>,
    },
}

#[derive(Debug, Clone, Default)]
pub struct CompactionPolicy {
    pub enabled: bool,
    pub policy: String,
    pub window_tokens: u64,
    pub trigger_tokens: u64,
    pub hard_limit_tokens: u64,
    pub compact_to_tokens: u64,
    pub keep_last_messages: u64,
    pub tool_output_max_tokens: u64,
    pub summary_profile: Option<String>,
    pub count: u64,
    pub reductions: u64,
    pub pending: String,
    pub latest_request_id: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct CompactionRecord {
    pub request_id: String,
    pub from_index: Option<i64>,
    pub to_index: Option<i64>,
    pub message_count: Option<u64>,
    pub reason: Option<String>,
    pub freed_tokens: Option<u64>,
    pub summary: Option<String>,
    pub summary_artifact: Option<String>,
    pub summary_truncated: bool,
}

#[derive(Debug, Clone, Default)]
pub struct CompactionHistory {
    pub items: Vec<CompactionRecord>,
    pub selected: usize,
    pub loading: bool,
    pub error: Option<ErrorInfo>,
    pub inflight: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct CompactionSummary {
    pub request_id: String,
    pub inline: Option<String>,
    pub artifact: Option<ArtifactViewerState>,
    pub loading: bool,
    pub error: Option<ErrorInfo>,
    pub scroll: u16,
    /// The inline body is a truncated preview (no readable artifact).
    pub truncated: bool,
}

#[derive(Debug, Clone, Default)]
pub struct CompactionState {
    pub command: Option<CompactionCommand>,
    pub policy: Option<CompactionPolicy>,
    pub summary: Option<CompactionSummary>,
    pub history: CompactionHistory,
    /// When the manual command entered ``Sending``; drives the not-started
    /// watchdog without reading a clock inside the reducer.
    pub started_at: Option<std::time::Instant>,
    /// Target of the open ``/compactions undo`` confirmation, if any.
    pub undo_target: Option<String>,
    /// Request id of an in-flight `session.compaction.delete_last`.
    pub removing: Option<String>,
    /// Transient tombstones: a late/replayed frame must not resurrect a card.
    pub removed: std::collections::HashSet<String>,
}

/// The accepted banner becomes ``not_started`` after this idle window.
pub const NOT_STARTED_AFTER: std::time::Duration = std::time::Duration::from_secs(30);

pub fn tick(state: &mut TuiState, now: std::time::Instant) {
    if state.compaction.command.is_none() {
        state.compaction.started_at = None;
        return;
    }
    let Some(started) = state.compaction.started_at else {
        // Start the watchdog from the first reducer tick; the reducer never
        // reads a clock itself.
        state.compaction.started_at = Some(now);
        return;
    };
    if !matches!(
        state.compaction.command,
        Some(CompactionCommand::Accepted { .. })
    ) {
        return;
    }
    if now.saturating_duration_since(started) >= NOT_STARTED_AFTER {
        let request_id = match state.compaction.command.as_ref() {
            Some(CompactionCommand::Accepted { request_id, .. }) => request_id.clone(),
            _ => None,
        };
        state.compaction.command = Some(CompactionCommand::NotStarted { request_id });
        state.compaction.started_at = None;
    }
}

impl CompactionState {
    pub fn active(&self) -> bool {
        self.removing.is_some()
            || matches!(
                self.command,
                Some(
                    CompactionCommand::Sending
                        | CompactionCommand::Accepted { .. }
                        | CompactionCommand::NotStarted { .. }
                )
            )
    }

    pub fn status_text(&self) -> Option<String> {
        match self.command.as_ref()? {
            CompactionCommand::Sending => Some("compaction: sending…".to_owned()),
            CompactionCommand::Accepted { stage, .. } => Some(match stage.as_deref() {
                Some("reduction") => "compaction: reducing tool output…".to_owned(),
                _ => "compaction: summarizing…".to_owned(),
            }),
            CompactionCommand::Rejected { reason, code } => Some(match code {
                Some(code) => format!("compaction rejected: {code}"),
                None => format!("compaction rejected: {reason}"),
            }),
            CompactionCommand::NotStarted { .. } => {
                Some("compaction: waiting for start…".to_owned())
            }
        }
    }
}

// ---------------------------------------------------------------------------
// frame reduction
// ---------------------------------------------------------------------------

/// Apply a compaction/reduction frame; returns true when it was handled.
pub fn apply_frame(state: &mut TuiState, frame: &Frame) -> bool {
    match frame.frame.as_str() {
        "compaction.started" => {
            let Some(request_id) = str_field(&frame.payload, "request_id") else {
                return true; // uncorrelated frames never produce a card
            };
            if state.compaction.removed.contains(request_id) {
                return true;
            }
            let mut card = parse_card(frame, request_id, CompactionStatus::Started);
            card.message_count = u64_field(&frame.payload, "message_count");
            card.target_tokens = u64_field(&frame.payload, "target_tokens");
            card.range_tokens = u64_field(&frame.payload, "range_tokens");
            card.estimated_tokens = u64_field(&frame.payload, "estimated_tokens");
            upsert_card(state, card);
            if state.compaction.command.is_some() {
                state.compaction.command = Some(CompactionCommand::Accepted {
                    stage: Some("compaction".to_owned()),
                    request_id: Some(request_id.to_owned()),
                });
            }
            true
        }
        "compaction.applied" => {
            let Some(request_id) = str_field(&frame.payload, "request_id") else {
                return true;
            };
            if state.compaction.removed.contains(request_id) {
                return true;
            }
            let mut card = parse_card(frame, request_id, CompactionStatus::Applied);
            card.message_count = u64_field(&frame.payload, "message_count");
            card.target_tokens = u64_field(&frame.payload, "target_tokens");
            card.range_tokens = u64_field(&frame.payload, "range_tokens");
            card.summary = str_field(&frame.payload, "summary").map(str::to_owned);
            card.summary_artifact =
                str_field(&frame.payload, "summary_artifact").map(str::to_owned);
            card.summary_truncated = bool_field(&frame.payload, "summary_truncated");
            card.summary_tokens = u64_field(&frame.payload, "tokens");
            card.checkpoint_tokens = u64_field(&frame.payload, "checkpoint_tokens");
            card.freed_tokens = u64_field(&frame.payload, "freed_tokens");
            card.summarizer = str_field(&frame.payload, "summarizer").map(str::to_owned);
            card.fallback = bool_field(&frame.payload, "fallback");
            card.chunks = u64_field(&frame.payload, "chunks");
            card.usage = frame.payload.get("usage").cloned();
            card.prompt_version = str_field(&frame.payload, "prompt_version").map(str::to_owned);
            card.checkpoint_version =
                str_field(&frame.payload, "checkpoint_version").map(str::to_owned);
            card.error = parse_error(&frame.payload);
            upsert_card(state, card);
            state.compaction.command = None;
            true
        }
        "compaction.failed" => {
            let Some(request_id) = str_field(&frame.payload, "request_id") else {
                return true;
            };
            if state.compaction.removed.contains(request_id) {
                return true;
            }
            let mut card = parse_card(frame, request_id, CompactionStatus::Failed);
            card.message_count = u64_field(&frame.payload, "message_count");
            card.stage = str_field(&frame.payload, "stage").map(str::to_owned);
            card.code = str_field(&frame.payload, "code").map(str::to_owned);
            card.retryable = bool_field(&frame.payload, "retryable");
            card.view_changed = bool_field(&frame.payload, "view_changed");
            card.error = parse_error(&frame.payload);
            upsert_card(state, card);
            state.compaction.command = None;
            true
        }
        "compaction.removed" => {
            let Some(request_id) = str_field(&frame.payload, "request_id") else {
                return true;
            };
            let already = state.compaction.removed.contains(request_id);
            let had_card = state.transcript.items.iter().any(
                |item| matches!(item, Item::Compaction(card) if card.request_id == request_id),
            );
            state.transcript.items.retain(
                |item| !matches!(item, Item::Compaction(card) if card.request_id == request_id),
            );
            state.compaction.removed.insert(request_id.to_owned());
            if state.compaction.removing.as_deref() == Some(request_id) {
                state.compaction.removing = None;
            }
            if state.compaction.undo_target.as_deref() == Some(request_id) {
                state.compaction.undo_target = None;
            }
            if !already || had_card {
                state
                    .activity
                    .push("context", "compaction removed; reductions remain");
            }
            true
        }
        "reduction.started" => {
            let index = frame
                .payload
                .get("message_index")
                .and_then(Value::as_u64)
                .unwrap_or(0);
            state.activity.push(
                "context",
                format!("reducing tool output at message {index}"),
            );
            true
        }
        "reduction.applied" => {
            let index = frame
                .payload
                .get("message_index")
                .and_then(Value::as_u64)
                .unwrap_or(0);
            let tokens = frame
                .payload
                .get("tokens")
                .and_then(Value::as_u64)
                .unwrap_or(0);
            state.activity.push(
                "context",
                format!("reduced message {index} to {tokens} tokens"),
            );
            true
        }
        "reduction.failed" => {
            let info = parse_error(&frame.payload);
            let detail = info
                .as_ref()
                .map(|info| format!("{}: {}", info.code, info.message))
                .unwrap_or_else(|| "reduction failed".to_owned());
            state.activity.push("context", detail);
            true
        }
        _ => false,
    }
}

pub fn mark_started_interrupted(state: &mut TuiState) {
    for item in state.transcript.items.iter_mut() {
        if let Item::Compaction(card) = item
            && card.status == CompactionStatus::Started
        {
            card.status = CompactionStatus::Interrupted;
        }
    }
}

fn parse_card(frame: &Frame, request_id: &str, status: CompactionStatus) -> CompactionCard {
    CompactionCard {
        request_id: request_id.to_owned(),
        status,
        seq: frame.seq.unwrap_or(0),
        from_index: i64_field(&frame.payload, "from_index"),
        to_index: i64_field(&frame.payload, "to_index"),
        reason: str_field(&frame.payload, "reason").map(str::to_owned),
        stability: str_field(&frame.payload, "stability").map(str::to_owned),
        ..Default::default()
    }
}

fn upsert_card(state: &mut TuiState, incoming: CompactionCard) {
    for item in state.transcript.items.iter_mut() {
        if let Item::Compaction(card) = item
            && card.request_id == incoming.request_id
        {
            merge_card(card, incoming);
            return;
        }
    }
    state.transcript.items.push(Item::Compaction(incoming));
}

fn merge_card(current: &mut CompactionCard, incoming: CompactionCard) {
    if matches!(
        current.status,
        CompactionStatus::Applied | CompactionStatus::Failed
    ) {
        return;
    }
    if incoming.status == CompactionStatus::Started
        && current.status == CompactionStatus::Interrupted
    {
        return;
    }
    let from = incoming
        .from_index
        .filter(|value| *value >= 0)
        .or(current.from_index);
    let to = incoming
        .to_index
        .filter(|value| *value >= 0)
        .or(current.to_index);
    *current = CompactionCard {
        request_id: current.request_id.clone(),
        status: incoming.status,
        seq: incoming.seq,
        from_index: from,
        to_index: to,
        summary: incoming.summary.or_else(|| current.summary.clone()),
        summary_artifact: incoming
            .summary_artifact
            .or_else(|| current.summary_artifact.clone()),
        summary_truncated: incoming.summary_truncated || current.summary_truncated,
        summary_tokens: incoming.summary_tokens.or(current.summary_tokens),
        range_tokens: incoming.range_tokens.or(current.range_tokens),
        checkpoint_tokens: incoming.checkpoint_tokens.or(current.checkpoint_tokens),
        freed_tokens: incoming.freed_tokens.or(current.freed_tokens),
        target_tokens: incoming.target_tokens.or(current.target_tokens),
        estimated_tokens: incoming.estimated_tokens.or(current.estimated_tokens),
        message_count: incoming.message_count.or(current.message_count),
        reason: incoming.reason.or_else(|| current.reason.clone()),
        stability: incoming.stability.or_else(|| current.stability.clone()),
        summarizer: incoming.summarizer.or_else(|| current.summarizer.clone()),
        fallback: incoming.fallback || current.fallback,
        chunks: incoming.chunks.or(current.chunks),
        usage: incoming.usage.or_else(|| current.usage.clone()),
        prompt_version: incoming
            .prompt_version
            .or_else(|| current.prompt_version.clone()),
        checkpoint_version: incoming
            .checkpoint_version
            .or_else(|| current.checkpoint_version.clone()),
        stage: incoming.stage.or_else(|| current.stage.clone()),
        code: incoming.code.or_else(|| current.code.clone()),
        retryable: incoming.retryable || current.retryable,
        view_changed: incoming.view_changed || current.view_changed,
        error: incoming.error.or_else(|| current.error.clone()),
        ..current.clone()
    };
}

// ---------------------------------------------------------------------------
// command result / policy
// ---------------------------------------------------------------------------

pub fn apply_compact_result(state: &mut TuiState, result: &CommandResult) -> bool {
    if result.name.as_deref() != Some("session.compact") {
        return false;
    }
    // A frame may arrive before the result; a terminal/started frame wins.
    if !matches!(state.compaction.command, Some(CompactionCommand::Sending)) {
        return true;
    }
    if !result.ok {
        state.compaction.command = Some(CompactionCommand::Rejected {
            reason: "error".to_owned(),
            code: result.error.as_ref().map(|error| error.code.clone()),
        });
        return true;
    }
    let requested = result
        .result
        .get("requested")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    state.compaction.command = Some(if requested {
        CompactionCommand::Accepted {
            stage: str_field(&result.result, "stage").map(str::to_owned),
            request_id: str_field(&result.result, "request_id").map(str::to_owned),
        }
    } else {
        CompactionCommand::Rejected {
            reason: str_field(&result.result, "reason")
                .unwrap_or("unknown")
                .to_owned(),
            code: None,
        }
    });
    true
}

pub fn apply_compactions_result(state: &mut TuiState, result: &CommandResult) -> bool {
    if result.name.as_deref() != Some("session.compactions") {
        return false;
    }
    if !result.ok {
        state.compaction.history.loading = false;
        state.compaction.history.error = result.error.clone();
        return true;
    }
    let mut items = Vec::new();
    for entry in result
        .result
        .get("compactions")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[])
    {
        items.push(CompactionRecord {
            request_id: str_field(entry, "request_id").unwrap_or("").to_owned(),
            from_index: i64_field(entry, "from_index"),
            to_index: i64_field(entry, "to_index"),
            message_count: u64_field(entry, "message_count"),
            reason: str_field(entry, "reason").map(str::to_owned),
            freed_tokens: u64_field(entry, "freed_tokens"),
            summary: str_field(entry, "summary").map(str::to_owned),
            summary_artifact: str_field(entry, "summary_artifact").map(str::to_owned),
            summary_truncated: bool_field(entry, "summary_truncated"),
        });
    }
    let inflight = result
        .result
        .get("inflight")
        .and_then(Value::as_object)
        .and_then(|inflight| {
            inflight
                .get("compaction")
                .or_else(|| inflight.get("reduction"))
                .and_then(|entry| str_field(entry, "request_id"))
                .map(|id| format!("inflight: {id}"))
        });
    state.compaction.history = CompactionHistory {
        items,
        selected: 0,
        loading: false,
        error: None,
        inflight,
    };
    true
}

// ---------------------------------------------------------------------------
// phase 3: undo the latest compaction
// ---------------------------------------------------------------------------

/// `/compactions undo [request_id]`; plain `/compactions` stays on the menu.
pub fn execute_slash(state: &mut TuiState) -> Option<Vec<Effect>> {
    let text = state.composer.text.trim().to_owned();
    let mut parts = text.split_whitespace();
    if parts.next() != Some("/compactions") {
        return None;
    }
    let args: Vec<&str> = parts.collect();
    if args.first() != Some(&"undo") {
        return None;
    }
    state.composer.text.clear();
    state.composer.cursor = 0;
    state.slash = Default::default();
    Some(match args.as_slice() {
        ["undo"] => begin_undo(state, None),
        ["undo", id] => begin_undo(state, Some((*id).to_owned())),
        _ => toast("usage: /compactions undo [request_id]"),
    })
}

/// Open the confirmation overlay, or send directly when an id was given.
pub fn begin_undo(state: &mut TuiState, request_id: Option<String>) -> Vec<Effect> {
    let supported = state.features.iter().any(|f| f == "context.compact")
        && state.features.iter().any(|f| f == "context.compact.manage");
    if !supported {
        return toast("server does not support compaction undo");
    }
    let Some(session) = state.session.as_ref() else {
        return toast("open a session first");
    };
    if session.phase != "idle" {
        return toast("the session is not idle");
    }
    if !state.pending_tools.is_empty() || !state.approvals.pending.is_empty() {
        return toast("the session is busy");
    }
    if state.compaction.command.is_some() || state.compaction.removing.is_some() {
        return toast("a compaction request is already in progress");
    }
    let latest = state
        .transcript
        .items
        .iter()
        .rev()
        .find_map(|item| match item {
            Item::Compaction(card) if card.status == CompactionStatus::Applied => {
                Some(card.request_id.clone())
            }
            _ => None,
        });
    let Some(latest) = latest else {
        return toast("no compaction to undo");
    };
    if let Some(id) = request_id {
        if id != latest {
            return toast("compaction not latest; run /compactions");
        }
        return send_undo(state, id);
    }
    state.compaction.undo_target = Some(latest);
    state.overlay = Some(Overlay::CompactionUndo);
    Vec::new()
}

fn send_undo(state: &mut TuiState, request_id: String) -> Vec<Effect> {
    state.compaction.undo_target = None;
    state.compaction.removing = Some(request_id.clone());
    state.compaction.started_at = None;
    state.overlay = None;
    let mut args = Map::new();
    args.insert("request_id".into(), Value::String(request_id));
    vec![Effect::SendCommand(CommandSpec {
        name: "session.compaction.delete_last".to_owned(),
        args,
        session_id: state.session.as_ref().map(|session| session.id.clone()),
    })]
}

/// `y`: send the confirmed undo.
pub fn confirm_undo(state: &mut TuiState) -> Vec<Effect> {
    let Some(request_id) = state.compaction.undo_target.take() else {
        return Vec::new();
    };
    send_undo(state, request_id)
}

/// `n` / Esc: close the confirmation without sending.
pub fn cancel_undo(state: &mut TuiState) {
    state.compaction.undo_target = None;
    state.overlay = None;
}

/// Reduce one `session.compaction.delete_last` command result.
pub fn apply_remove_result(state: &mut TuiState, result: &CommandResult) -> Vec<Effect> {
    if result.name.as_deref() != Some("session.compaction.delete_last") {
        return Vec::new();
    }
    if !result.ok {
        let code = result
            .error
            .as_ref()
            .map(|error| error.code.as_str())
            .unwrap_or("unknown");
        let text = if code == "E_BUSY" {
            "session is busy".to_owned()
        } else {
            format!("compaction removal failed: {code}")
        };
        state.compaction.removing = None;
        state.compaction.undo_target = None;
        state.activity.push("context", text);
        return Vec::new();
    }
    let removed = result
        .result
        .get("removed")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if removed {
        let request_id = str_field(&result.result, "request_id")
            .map(str::to_owned)
            .or_else(|| state.compaction.removing.clone())
            .unwrap_or_default();
        state.compaction.removing = None;
        state.compaction.undo_target = None;
        state
            .activity
            .push("context", format!("undo requested request_id={request_id}"));
        return Vec::new();
    }
    let reason = str_field(&result.result, "reason").unwrap_or("unknown");
    let text = match reason {
        "none" => "no compaction to undo".to_owned(),
        "not_latest" => {
            let latest = str_field(&result.result, "latest").unwrap_or("unknown");
            format!("compaction not latest (latest={latest}); run /compactions")
        }
        "publish_failed" => "compaction removal failed to publish; nothing changed".to_owned(),
        other => format!("compaction removal failed: {other}"),
    };
    state.compaction.removing = None;
    state.compaction.undo_target = None;
    state.activity.push("context", text);
    if reason == "not_latest" {
        let mut args = Map::new();
        args.insert("limit".into(), Value::from(50_u64));
        args.insert("include_summary".into(), Value::Bool(true));
        args.insert("include_inflight".into(), Value::Bool(true));
        return vec![Effect::SendCommand(CommandSpec {
            name: "session.compactions".to_owned(),
            args,
            session_id: state.session.as_ref().map(|session| session.id.clone()),
        })];
    }
    Vec::new()
}

pub fn apply_policy(state: &mut TuiState, context: &Value) {
    let Some(block) = context.get("compaction") else {
        return;
    };
    let latest_request_id = block
        .get("latest")
        .and_then(|latest| str_field(latest, "request_id"))
        .map(str::to_owned);
    state.compaction.policy = Some(CompactionPolicy {
        enabled: bool_field(block, "enabled"),
        policy: str_field(block, "policy")
            .unwrap_or("passthrough")
            .to_owned(),
        window_tokens: u64_field(block, "window_tokens").unwrap_or(0),
        trigger_tokens: u64_field(block, "trigger_tokens").unwrap_or(0),
        hard_limit_tokens: u64_field(block, "hard_limit_tokens").unwrap_or(0),
        compact_to_tokens: u64_field(block, "compact_to_tokens").unwrap_or(0),
        keep_last_messages: u64_field(block, "keep_last_messages").unwrap_or(0),
        tool_output_max_tokens: u64_field(block, "tool_output_max_tokens").unwrap_or(0),
        summary_profile: str_field(block, "summary_profile")
            .filter(|value| !value.is_empty())
            .map(str::to_owned),
        count: u64_field(block, "count").unwrap_or(0),
        reductions: u64_field(block, "reductions").unwrap_or(0),
        pending: str_field(block, "pending").unwrap_or("idle").to_owned(),
        latest_request_id,
    });
}

// ---------------------------------------------------------------------------
// actions
// ---------------------------------------------------------------------------

pub fn compact(state: &mut TuiState) -> Vec<Effect> {
    if !state
        .features
        .iter()
        .any(|feature| feature == "context.compact")
    {
        return toast("this gateway does not support context compaction");
    }
    if state.compaction.active() {
        return toast("a compaction request is already in progress");
    }
    let Some(session) = state.session.as_ref() else {
        return toast("open a session first");
    };
    if session.phase != "idle" {
        return toast("the session is not idle");
    }
    if !state.pending_tools.is_empty() || !state.approvals.pending.is_empty() {
        return toast("the session is busy");
    }
    if state
        .compaction
        .policy
        .as_ref()
        .is_some_and(|policy| !policy.enabled)
    {
        return toast("context compaction is disabled by the session policy");
    }
    state.compaction.command = Some(CompactionCommand::Sending);
    state.compaction.started_at = None;
    let mut args = Map::new();
    args.insert("reason".into(), Value::String("manual".to_owned()));
    vec![Effect::SendCommand(CommandSpec {
        name: "session.compact".to_owned(),
        args,
        session_id: Some(session.id.clone()),
    })]
}

pub fn open_history(state: &mut TuiState) -> Vec<Effect> {
    if !state
        .features
        .iter()
        .any(|feature| feature == "context.compact")
    {
        return toast("this gateway does not expose compaction history");
    }
    let Some(session) = state.session.as_ref() else {
        return toast("open a session first");
    };
    state.overlay = Some(Overlay::Compactions);
    state.compaction.history.loading = true;
    state.compaction.history.error = None;
    let mut args = Map::new();
    args.insert("limit".into(), Value::from(50_u64));
    args.insert("include_summary".into(), Value::Bool(true));
    args.insert("include_inflight".into(), Value::Bool(true));
    vec![Effect::SendCommand(CommandSpec {
        name: "session.compactions".to_owned(),
        args,
        session_id: Some(session.id.clone()),
    })]
}

pub fn request_policy(state: &mut TuiState) -> Option<Effect> {
    if !state.features.iter().any(|feature| feature == "context") {
        return None;
    }
    let session = state.session.as_ref()?;
    let mut args = Map::new();
    args.insert("include_messages".into(), Value::Bool(false));
    Some(Effect::SendCommand(CommandSpec {
        name: "session.context".to_owned(),
        args,
        session_id: Some(session.id.clone()),
    }))
}

pub fn open_summary(state: &mut TuiState, request_id: &str) -> Vec<Effect> {
    let card = state.transcript.items.iter().find_map(|item| match item {
        Item::Compaction(card) if card.request_id == request_id => Some((
            card.summary.clone(),
            card.summary_artifact.clone(),
            card.summary_truncated,
        )),
        _ => None,
    });
    let record = state
        .compaction
        .history
        .items
        .iter()
        .find(|record| record.request_id == request_id)
        .map(|record| {
            (
                record.summary.clone(),
                record.summary_artifact.clone(),
                record.summary_truncated,
            )
        });
    let Some((inline, artifact, truncated)) = card.or(record) else {
        return Vec::new();
    };
    let mut summary = CompactionSummary {
        request_id: request_id.to_owned(),
        inline: inline.filter(|text| !text.trim().is_empty()),
        loading: false,
        truncated,
        ..Default::default()
    };
    let mut effects = Vec::new();
    if let Some(reference) = artifact {
        summary.artifact = Some(ArtifactViewerState {
            reference: reference.clone(),
            ..Default::default()
        });
        summary.loading = true;
        let mut args = Map::new();
        args.insert("ref".into(), Value::String(reference));
        args.insert("offset".into(), Value::from(0_u64));
        args.insert("limit".into(), Value::from(65_536_u64));
        effects.push(Effect::SendCommand(CommandSpec {
            name: "artifact.read".to_owned(),
            args,
            session_id: state.session.as_ref().map(|session| session.id.clone()),
        }));
    }
    state.compaction.summary = Some(summary);
    state.overlay = Some(Overlay::CompactionSummary);
    effects
}

pub fn apply_artifact_chunk(state: &mut TuiState, payload: &Value) -> Option<Vec<Effect>> {
    let summary = state.compaction.summary.as_mut()?;
    let artifact = summary.artifact.as_mut()?;
    let ref_matches = payload
        .get("ref")
        .and_then(Value::as_str)
        .map_or(true, |reference| reference == artifact.reference);
    if !ref_matches {
        return None;
    }
    match artifact.apply_chunk(payload) {
        Ok(()) => {
            summary.loading = false;
            summary.error = None;
        }
        Err(_) => {
            summary.loading = false;
            return Some(Vec::new());
        }
    }
    if artifact.eof {
        return Some(Vec::new());
    }
    let offset = artifact.offset.saturating_add(artifact.chunk_bytes as u64);
    if offset >= artifact.size && artifact.size > 0 {
        return Some(Vec::new());
    }
    let reference = artifact.reference.clone();
    let mut args = Map::new();
    args.insert("ref".into(), Value::String(reference));
    args.insert("offset".into(), Value::from(offset));
    args.insert("limit".into(), Value::from(65_536_u64));
    Some(vec![Effect::SendCommand(CommandSpec {
        name: "artifact.read".to_owned(),
        args,
        session_id: state.session.as_ref().map(|session| session.id.clone()),
    })])
}

/// Apply a viewport-dependent scroll action to the summary overlay.
///
/// The reducer cannot know how Markdown wraps, so the UI layer supplies the
/// rendered line count and terminal height. Returns false when the current
/// overlay is not the compaction summary.
pub fn apply_summary_scroll(
    state: &mut TuiState,
    action: UiAction,
    total_lines: usize,
    viewport: usize,
) -> bool {
    if state.overlay != Some(Overlay::CompactionSummary) {
        return false;
    }
    let Some(summary) = state.compaction.summary.as_mut() else {
        return true;
    };
    let max = total_lines.saturating_sub(viewport);
    let page = viewport.max(1);
    let current = (summary.scroll as usize).min(max);
    let next = match action {
        UiAction::ScrollUp => current.saturating_sub(1),
        UiAction::ScrollDown => current.saturating_add(1).min(max),
        UiAction::ScrollPageUp => current.saturating_sub(page),
        UiAction::ScrollPageDown => current.saturating_add(page).min(max),
        UiAction::ScrollTop => 0,
        UiAction::ScrollBottom => max,
        _ => return false,
    };
    summary.scroll = u16::try_from(next).unwrap_or(u16::MAX);
    true
}

/// Handle a scroll action for the compaction overlays. Returns true when the
/// overlay consumed it.
pub fn scroll(state: &mut TuiState, action: UiAction) -> bool {
    match state.overlay {
        Some(Overlay::CompactionSummary) => {
            let Some(summary) = state.compaction.summary.as_mut() else {
                return true;
            };
            match action {
                UiAction::ScrollUp => summary.scroll = summary.scroll.saturating_sub(1),
                UiAction::ScrollDown => summary.scroll = summary.scroll.saturating_add(1),
                UiAction::ScrollPageUp => {
                    summary.scroll = summary.scroll.saturating_sub(10);
                }
                UiAction::ScrollPageDown => {
                    summary.scroll = summary.scroll.saturating_add(10);
                }
                UiAction::ScrollTop => summary.scroll = 0,
                UiAction::ScrollBottom => summary.scroll = u16::MAX,
                _ => return false,
            }
            true
        }
        Some(Overlay::Compactions) => {
            let count = state.compaction.history.items.len();
            if count == 0 {
                return true;
            }
            let selected = &mut state.compaction.history.selected;
            match action {
                UiAction::ScrollUp => *selected = selected.saturating_sub(1),
                UiAction::ScrollDown => *selected = (*selected + 1).min(count - 1),
                UiAction::ScrollPageUp => *selected = selected.saturating_sub(5),
                UiAction::ScrollPageDown => *selected = (*selected + 5).min(count - 1),
                UiAction::ScrollTop => *selected = 0,
                UiAction::ScrollBottom => *selected = count - 1,
                _ => return false,
            }
            true
        }
        _ => false,
    }
}

pub fn open_selected(state: &mut TuiState) -> Vec<Effect> {
    let request_id = state
        .compaction
        .history
        .items
        .get(state.compaction.history.selected)
        .map(|record| record.request_id.clone());
    let Some(request_id) = request_id else {
        return Vec::new();
    };
    open_summary(state, &request_id)
}

pub fn summary_text(state: &TuiState) -> Option<&str> {
    let summary = state.compaction.summary.as_ref()?;
    if let Some(artifact) = summary.artifact.as_ref()
        && !artifact.text.is_empty()
    {
        return Some(artifact.text.as_str());
    }
    summary.inline.as_deref()
}

pub fn toast(text: &str) -> Vec<Effect> {
    vec![Effect::ShowToast(super::Toast {
        text: text.to_owned(),
    })]
}

// ---------------------------------------------------------------------------
// parsing helpers
// ---------------------------------------------------------------------------

fn str_field<'a>(value: &'a Value, key: &str) -> Option<&'a str> {
    value.get(key).and_then(Value::as_str)
}

fn bool_field(value: &Value, key: &str) -> bool {
    value.get(key).and_then(Value::as_bool).unwrap_or(false)
}

fn u64_field(value: &Value, key: &str) -> Option<u64> {
    value.get(key).and_then(Value::as_u64)
}

fn i64_field(value: &Value, key: &str) -> Option<i64> {
    value.get(key).and_then(Value::as_i64)
}

fn parse_error(payload: &Value) -> Option<ErrorInfo> {
    payload
        .get("error_info")
        .and_then(|value| serde_json::from_value(value.clone()).ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn terminal_status_is_not_reverted() {
        let mut card = CompactionCard {
            request_id: "r".into(),
            status: CompactionStatus::Applied,
            ..Default::default()
        };
        merge_card(
            &mut card,
            CompactionCard {
                request_id: "r".into(),
                status: CompactionStatus::Started,
                ..Default::default()
            },
        );
        assert_eq!(card.status, CompactionStatus::Applied);
    }

    #[test]
    fn unknown_range_keeps_the_last_known_endpoints() {
        let mut card = CompactionCard {
            request_id: "r".into(),
            status: CompactionStatus::Started,
            from_index: Some(12),
            to_index: Some(28),
            ..Default::default()
        };
        merge_card(
            &mut card,
            CompactionCard {
                request_id: "r".into(),
                status: CompactionStatus::Failed,
                from_index: Some(-1),
                to_index: Some(-1),
                ..Default::default()
            },
        );
        assert_eq!((card.from_index, card.to_index), (Some(12), Some(28)));
    }
}
