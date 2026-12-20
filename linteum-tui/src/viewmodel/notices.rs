//! Notice routing into activity, banners, and paused state.

use serde_json::Value;

use crate::protocol::ErrorInfo;

use super::state::TuiState;
use super::transcript::{InstructionItem, Item, ToolState};

/// A routed notice. The view-model currently keeps the kind/text and lets the
/// UI decide how much detail to render.
#[derive(Debug, Clone)]
pub struct Notice {
    pub kind: String,
    pub text: String,
    pub error_info: Option<ErrorInfo>,
}

pub fn route_notice(state: &mut TuiState, payload: &Value) {
    let kind = payload
        .get("kind")
        .and_then(Value::as_str)
        .unwrap_or("notice");
    let text = payload
        .get("message")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .unwrap_or_else(|| payload.to_string());

    if kind == "budget"
        && let Some(session) = state.session.as_mut()
    {
        session.phase = "paused".to_owned();
    }

    if kind == "interrupt" {
        for item in state.transcript.items.iter_mut() {
            if let Item::Tool(card) = item
                && matches!(
                    card.state,
                    ToolState::Requested | ToolState::Started | ToolState::Streaming
                )
            {
                card.state = ToolState::Cancelled;
            }
        }
        for card in state.pending_tools.values_mut() {
            if matches!(
                card.state,
                ToolState::Requested | ToolState::Started | ToolState::Streaming
            ) {
                card.state = ToolState::Cancelled;
            }
        }
    }

    state.activity.push(kind, text);
}

/// Extract the deduplicated file paths from an `instructions_injected` notice.
pub fn instruction_files(payload: &Value) -> Vec<String> {
    let Some(items) = payload.get("files").and_then(Value::as_array) else {
        return Vec::new();
    };
    let mut seen = std::collections::HashSet::new();
    let mut files = Vec::new();
    for item in items {
        if let Some(path) = item.as_str()
            && !path.is_empty()
            && seen.insert(path.to_owned())
        {
            files.push(path.to_owned());
        }
    }
    files
}

/// Compact a displayed instruction path to `AGENTS.md` or `subdir/AGENTS.md`.
pub fn compact_instruction_path(path: &str, workspace: Option<&str>) -> String {
    let value = path.trim();
    if value.is_empty() {
        return String::new();
    }
    let basename = value.rsplit('/').next().unwrap_or(value);
    if value.starts_with("~/") || value.starts_with('$') {
        return basename.to_owned();
    }
    let mut relative = value.to_owned();
    if value.starts_with('/') {
        let Some(workspace) = workspace else {
            return basename.to_owned();
        };
        let root = workspace.trim_end_matches('/');
        if value == root {
            return basename.to_owned();
        }
        if let Some(rest) = value.strip_prefix(&format!("{root}/")) {
            relative = rest.to_owned();
        } else {
            return basename.to_owned();
        }
    }
    if !relative.contains('/') {
        return relative;
    }
    let Some(workspace) = workspace else {
        return relative;
    };
    let parts: Vec<&str> = workspace
        .trim_matches('/')
        .split('/')
        .filter(|part| !part.is_empty())
        .collect();
    for index in 0..parts.len() {
        let prefix = parts[index..].join("/");
        if let Some(rest) = relative.strip_prefix(&format!("{prefix}/")) {
            return if rest.is_empty() {
                basename.to_owned()
            } else {
                rest.to_owned()
            };
        }
    }
    relative
}

/// Compact and deduplicate the file labels in transcript order.
pub fn instruction_labels(files: &[String], workspace: Option<&str>) -> Vec<String> {
    let mut seen = std::collections::HashSet::new();
    let mut labels = Vec::new();
    for file in files {
        let label = compact_instruction_path(file, workspace);
        if !label.is_empty() && seen.insert(label.clone()) {
            labels.push(label);
        }
    }
    labels
}

/// Route an instruction-injection notice into the transcript (or wait for the
/// next user message when it was produced outside an active turn).
pub fn apply_instructions_injected(state: &mut TuiState, payload: &Value) {
    let files = instruction_files(payload);
    if files.is_empty() {
        return;
    }
    let item = InstructionItem { files };
    let has_user = state
        .transcript
        .items
        .iter()
        .any(|entry| matches!(entry, Item::User(_)));
    if state.turn_active && has_user {
        state.transcript.items.push(Item::Instruction(item));
    } else {
        state.pending_instructions.push(item);
    }
}
