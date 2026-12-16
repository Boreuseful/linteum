use linteum_tui::protocol::{CommandResult, Frame};
use linteum_tui::viewmodel::{
    CompactionStatus, Effect, Input, Item, Overlay, SessionView, TuiState, UiAction, apply_frame,
    compaction, reduce,
};

fn frame(name: &str, seq: u64, payload: serde_json::Value) -> Frame {
    Frame {
        v: 1,
        id: format!("f-{seq}"),
        frame: name.into(),
        payload,
        session_id: Some("s1".into()),
        seq: Some(seq),
        ephemeral: false,
        replay: false,
        ordinal: 0,
    }
}

fn apply(state: &mut TuiState, frame: &Frame) {
    apply_frame(state, frame, false);
}

fn initial_state() -> TuiState {
    TuiState {
        session: Some(SessionView {
            id: "s1".into(),
            phase: "idle".into(),
            ..Default::default()
        }),
        features: vec!["context.compact".into()],
        ..Default::default()
    }
}

fn card(state: &TuiState) -> &linteum_tui::viewmodel::CompactionCard {
    state
        .transcript
        .items
        .iter()
        .find_map(|item| match item {
            Item::Compaction(card) => Some(card),
            _ => None,
        })
        .expect("compaction card")
}

#[test]
fn started_and_applied_merge_by_request_id() {
    let mut state = initial_state();
    apply(
        &mut state,
        &frame(
            "compaction.started",
            2,
            serde_json::json!({
                "request_id": "req-1", "from_index": 12, "to_index": 28,
                "message_count": 16, "target_tokens": 4000,
                "range_tokens": 9000, "reason": "manual", "stability": "range",
            }),
        ),
    );
    apply(
        &mut state,
        &frame(
            "compaction.applied",
            3,
            serde_json::json!({
                "request_id": "req-1", "from_index": 12, "to_index": 28,
                "message_count": 16, "summary": "## Summary",
                "summary_artifact": "art:full", "tokens": 800,
                "range_tokens": 9000, "checkpoint_tokens": 900,
                "freed_tokens": 8100, "summarizer": "fake", "fallback": false,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    let card = card(&state);
    assert_eq!(card.status, CompactionStatus::Applied);
    assert_eq!(card.request_id, "req-1");
    assert_eq!(card.message_count, Some(16));
    assert_eq!(card.summary.as_deref(), Some("## Summary"));
    assert_eq!(card.summary_artifact.as_deref(), Some("art:full"));
    assert_eq!(card.freed_tokens, Some(8100));
    assert_eq!(state.transcript.items.len(), 1);
}

#[test]
fn a_late_started_does_not_revert_a_terminal() {
    let mut state = initial_state();
    apply(
        &mut state,
        &frame(
            "compaction.failed",
            2,
            serde_json::json!({
                "request_id": "req-1", "from_index": 12, "to_index": 28,
                "stage": "summarize", "code": "E_X",
                "retryable": false, "view_changed": false,
            }),
        ),
    );
    apply(
        &mut state,
        &frame(
            "compaction.started",
            3,
            serde_json::json!({
                "request_id": "req-1", "from_index": 12, "to_index": 28,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    assert_eq!(card(&state).status, CompactionStatus::Failed);
    assert_eq!(card(&state).code.as_deref(), Some("E_X"));
}

#[test]
fn frames_without_a_request_id_are_ignored() {
    let mut state = initial_state();
    apply(
        &mut state,
        &frame(
            "compaction.applied",
            2,
            serde_json::json!({"from_index": 0, "to_index": 2, "summary": "S"}),
        ),
    );
    assert!(state.transcript.items.is_empty());
}

#[test]
fn reduction_frames_become_activity_and_idle_marks_interrupted() {
    let mut state = initial_state();
    apply(
        &mut state,
        &frame(
            "compaction.started",
            2,
            serde_json::json!({
                "request_id": "req-1", "from_index": 0, "to_index": 2,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    apply(
        &mut state,
        &frame(
            "reduction.started",
            3,
            serde_json::json!({
                "request_id": "red-1", "message_index": 7,
                "original_tokens": 6000, "target_tokens": 2000,
            }),
        ),
    );
    apply(
        &mut state,
        &frame(
            "reduction.applied",
            4,
            serde_json::json!({
                "request_id": "red-1", "message_index": 7,
                "tokens": 1800, "original_tokens": 6000,
            }),
        ),
    );
    assert_eq!(state.activity.entries.len(), 2);
    apply(
        &mut state,
        &frame("phase.changed", 5, serde_json::json!({"to": "idle"})),
    );
    assert_eq!(card(&state).status, CompactionStatus::Interrupted);
}

#[test]
fn manual_command_result_drives_the_status_and_rejections_are_visible() {
    let mut state = initial_state();
    let effects = reduce(&mut state, Input::Action(UiAction::Compact));
    assert!(
        matches!(&effects[0], Effect::SendCommand(command) if command.name == "session.compact")
    );
    assert!(state.compaction.active());
    apply(
        &mut state,
        &frame(
            "compaction.started",
            2,
            serde_json::json!({
                "request_id": "req-1", "from_index": 0, "to_index": 2,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    assert!(
        state
            .compaction
            .status_text()
            .unwrap_or_default()
            .contains("summarizing")
    );

    let mut rejected = initial_state();
    rejected.compaction.command = Some(compaction::CompactionCommand::Sending);
    let result = CommandResult {
        v: 1,
        id: "c-1".into(),
        reply_to: "c-1".into(),
        ok: true,
        result: serde_json::json!({"requested": false, "reason": "nothing_to_compact"}),
        error: None,
        name: Some("session.compact".into()),
    };
    reduce(&mut rejected, Input::CommandResult(result));
    assert!(matches!(
        rejected.compaction.command,
        Some(compaction::CompactionCommand::Rejected { .. })
    ));
}

#[test]
fn an_accepted_command_becomes_not_started_after_the_watchdog() {
    let mut state = initial_state();
    reduce(&mut state, Input::Action(UiAction::Compact));
    let start = std::time::Instant::now();
    reduce(&mut state, Input::Tick(start));
    let result = CommandResult {
        v: 1,
        id: "c-1".into(),
        reply_to: "c-1".into(),
        ok: true,
        result: serde_json::json!({"requested": true, "stage": "compaction"}),
        error: None,
        name: Some("session.compact".into()),
    };
    reduce(&mut state, Input::CommandResult(result));
    assert!(matches!(
        state.compaction.command,
        Some(compaction::CompactionCommand::Accepted { .. })
    ));
    reduce(
        &mut state,
        Input::Tick(start + std::time::Duration::from_secs(31)),
    );
    assert!(matches!(
        state.compaction.command,
        Some(compaction::CompactionCommand::NotStarted { .. })
    ));
}

#[test]
fn a_stale_command_can_be_dismissed_and_retried() {
    let mut state = initial_state();
    state.compaction.command = Some(compaction::CompactionCommand::NotStarted {
        request_id: Some("req-1".into()),
    });
    reduce(&mut state, Input::Action(UiAction::DismissCompaction));
    assert!(state.compaction.command.is_none());
    let effects = reduce(&mut state, Input::Action(UiAction::Compact));
    assert!(matches!(
        &effects[0],
        Effect::SendCommand(command) if command.name == "session.compact"
    ));

    state.compaction.command = Some(compaction::CompactionCommand::Rejected {
        reason: "busy".into(),
        code: None,
    });
    reduce(&mut state, Input::Action(UiAction::CloseOverlay));
    assert!(state.compaction.command.is_none());
}

#[test]
fn a_known_disabled_policy_blocks_the_command() {
    let mut state = initial_state();
    state.compaction.policy = Some(compaction::CompactionPolicy {
        enabled: false,
        policy: "passthrough".into(),
        ..Default::default()
    });
    let effects = reduce(&mut state, Input::Action(UiAction::Compact));
    assert!(matches!(&effects[0], Effect::ShowToast(_)));
    assert!(!state.compaction.active());
}

#[test]
fn history_result_populates_the_overlay_and_enter_opens_a_summary() {
    let mut state = initial_state();
    state.overlay = Some(Overlay::Compactions);
    let result = CommandResult {
        v: 1,
        id: "c-1".into(),
        reply_to: "c-1".into(),
        ok: true,
        result: serde_json::json!({
            "compactions": [{
                "request_id": "req-1", "from_index": 0, "to_index": 2,
                "message_count": 2, "reason": "manual", "freed_tokens": 100,
                "summary": "inline body", "summary_truncated": false,
            }],
        }),
        error: None,
        name: Some("session.compactions".into()),
    };
    reduce(&mut state, Input::CommandResult(result));
    assert_eq!(state.compaction.history.items.len(), 1);
    let effects = reduce(&mut state, Input::Action(UiAction::Send));
    assert!(effects.is_empty());
    assert_eq!(state.overlay, Some(Overlay::CompactionSummary));
    assert_eq!(compaction::summary_text(&state), Some("inline body"));
}

#[test]
fn summary_artifact_reads_continue_until_eof() {
    let mut state = initial_state();
    apply(
        &mut state,
        &frame(
            "compaction.applied",
            2,
            serde_json::json!({
                "request_id": "req-1", "from_index": 0, "to_index": 2,
                "summary": "preview", "summary_artifact": "art:big",
                "tokens": 10, "range_tokens": 100,
                "checkpoint_tokens": 20, "freed_tokens": 80,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    let _ = compaction::open_summary(&mut state, "req-1");
    let effects = reduce(
        &mut state,
        Input::Frame(frame(
            "artifact.chunk",
            3,
            serde_json::json!({
                "ref": "art:big", "offset": 0, "size": 8,
                "data": "YWFhYQ==", "eof": false,
                "encoding": "base64",
            }),
        )),
    );
    assert!(matches!(
        &effects[0],
        Effect::SendCommand(command)
            if command.name == "artifact.read"
                && command.args.get("offset").and_then(serde_json::Value::as_u64)
                    == Some(4)
    ));
    let effects = reduce(
        &mut state,
        Input::Frame(frame(
            "artifact.chunk",
            4,
            serde_json::json!({
                "ref": "art:big", "offset": 4, "size": 8,
                "data": "YmJiYg==", "eof": true,
                "encoding": "base64",
            }),
        )),
    );
    assert!(effects.is_empty());
    assert_eq!(compaction::summary_text(&state), Some("aaaabbbb"));
}

#[test]
fn summary_artifact_chunks_fill_the_overlay() {
    let mut state = initial_state();
    apply(
        &mut state,
        &frame(
            "compaction.applied",
            2,
            serde_json::json!({
                "request_id": "req-1", "from_index": 0, "to_index": 2,
                "summary": "preview", "summary_artifact": "art:full",
                "tokens": 10, "range_tokens": 100,
                "checkpoint_tokens": 20, "freed_tokens": 80,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    let effects = compaction::open_summary(&mut state, "req-1");
    assert!(matches!(&effects[0], Effect::SendCommand(command) if command.name == "artifact.read"));
    reduce(
        &mut state,
        Input::Frame(frame(
            "artifact.chunk",
            3,
            serde_json::json!({
                "ref": "art:full", "offset": 0, "size": 11,
                "data": "IyMgRnVsbA==", "eof": true,
                "encoding": "base64",
            }),
        )),
    );
    assert_eq!(state.overlay, Some(Overlay::CompactionSummary));
    assert_eq!(compaction::summary_text(&state), Some("## Full"));
}

// ---------------------------------------------------------------------------
// Phase 3: compaction removal
// ---------------------------------------------------------------------------

fn managed_state() -> TuiState {
    let mut state = initial_state();
    state.features.push("context.compact.manage".into());
    state
}

fn applied_state(request_id: &str) -> TuiState {
    let mut state = managed_state();
    apply(
        &mut state,
        &frame(
            "compaction.applied",
            2,
            serde_json::json!({
                "request_id": request_id, "from_index": 0, "to_index": 2,
                "summary": "S", "tokens": 10, "range_tokens": 100,
                "checkpoint_tokens": 20, "freed_tokens": 80,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    state
}

fn remove_result(result: serde_json::Value) -> CommandResult {
    CommandResult {
        v: 1,
        id: "c-removal".into(),
        reply_to: "c-removal".into(),
        ok: true,
        result,
        error: None,
        name: Some("session.compaction.delete_last".into()),
    }
}

#[test]
fn removed_frame_removes_the_card_and_keeps_the_reduction_notice() {
    let mut state = applied_state("req-1");
    apply(
        &mut state,
        &frame(
            "compaction.removed",
            3,
            serde_json::json!({
                "request_id": "req-1", "from_index": 0, "to_index": 2,
                "reason": "user",
            }),
        ),
    );
    assert!(
        state
            .transcript
            .items
            .iter()
            .all(|item| { !matches!(item, Item::Compaction(card) if card.request_id == "req-1") })
    );
    assert!(
        state
            .activity
            .entries
            .iter()
            .any(|entry| entry.text.contains("reductions remain"))
    );
}

#[test]
fn removed_frame_is_idempotent_and_blocks_late_cards() {
    let mut state = applied_state("req-1");
    let removed = frame(
        "compaction.removed",
        3,
        serde_json::json!({
            "request_id": "req-1", "from_index": 0, "to_index": 2,
            "reason": "user",
        }),
    );
    apply(&mut state, &removed);
    apply(&mut state, &removed);
    apply(
        &mut state,
        &frame(
            "compaction.started",
            4,
            serde_json::json!({
                "request_id": "req-1", "from_index": 0, "to_index": 2,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    assert!(
        state
            .transcript
            .items
            .iter()
            .all(|item| { !matches!(item, Item::Compaction(_)) })
    );
}

#[test]
fn replay_applied_then_removed_does_not_resurrect_the_card() {
    let mut state = managed_state();
    let mut started = frame(
        "compaction.started",
        2,
        serde_json::json!({
            "request_id": "req-1", "from_index": 0, "to_index": 2,
            "reason": "manual", "stability": "range",
        }),
    );
    started.replay = true;
    apply(&mut state, &started);
    let mut applied = frame(
        "compaction.applied",
        3,
        serde_json::json!({
            "request_id": "req-1", "from_index": 0, "to_index": 2,
            "summary": "S", "tokens": 10, "range_tokens": 100,
            "checkpoint_tokens": 20, "freed_tokens": 80,
            "reason": "manual", "stability": "range",
        }),
    );
    applied.replay = true;
    apply(&mut state, &applied);
    let mut removed = frame(
        "compaction.removed",
        4,
        serde_json::json!({
            "request_id": "req-1", "from_index": 0, "to_index": 2,
            "reason": "user",
        }),
    );
    removed.replay = true;
    apply(&mut state, &removed);
    assert!(
        state
            .transcript
            .items
            .iter()
            .all(|item| { !matches!(item, Item::Compaction(_)) })
    );
}

#[test]
fn begin_undo_requires_the_manage_feature_and_the_latest_card() {
    let mut core = applied_state("req-1");
    core.features
        .retain(|feature| feature != "context.compact.manage");
    let effects = compaction::begin_undo(&mut core, None);
    assert!(matches!(&effects[0], Effect::ShowToast(toast)
        if toast.text.contains("does not support compaction undo")));

    let mut state = applied_state("req-1");
    let effects = compaction::begin_undo(&mut state, None);
    assert!(effects.is_empty());
    assert_eq!(state.overlay, Some(Overlay::CompactionUndo));
    assert_eq!(state.compaction.undo_target.as_deref(), Some("req-1"));

    apply(
        &mut state,
        &frame(
            "compaction.applied",
            5,
            serde_json::json!({
                "request_id": "req-2", "from_index": 2, "to_index": 4,
                "summary": "S2", "tokens": 10, "range_tokens": 100,
                "checkpoint_tokens": 20, "freed_tokens": 80,
                "reason": "manual", "stability": "range",
            }),
        ),
    );
    let effects = compaction::begin_undo(&mut state, Some("req-1".to_owned()));
    assert!(matches!(&effects[0], Effect::ShowToast(toast)
        if toast.text.contains("not latest")));
}

#[test]
fn confirm_undo_sends_the_correlated_command() {
    let mut state = applied_state("req-1");
    let _ = compaction::begin_undo(&mut state, None);
    let effects = compaction::confirm_undo(&mut state);
    assert!(matches!(
        &effects[0],
        Effect::SendCommand(command)
            if command.name == "session.compaction.delete_last"
                && command.args.get("request_id").and_then(|v| v.as_str())
                    == Some("req-1")
    ));
    assert_eq!(state.overlay, None);
    assert_eq!(state.compaction.removing.as_deref(), Some("req-1"));

    let mut explicit = applied_state("req-1");
    let effects = compaction::begin_undo(&mut explicit, Some("req-1".to_owned()));
    assert!(matches!(
        &effects[0],
        Effect::SendCommand(command)
            if command.name == "session.compaction.delete_last"
                && command.args.get("request_id").and_then(|v| v.as_str())
                    == Some("req-1")
    ));
}

#[test]
fn cancel_undo_closes_the_confirmation_without_sending() {
    let mut state = applied_state("req-1");
    let _ = compaction::begin_undo(&mut state, None);
    compaction::cancel_undo(&mut state);
    assert_eq!(state.overlay, None);
    assert!(state.compaction.undo_target.is_none());
}

#[test]
fn removal_result_none_and_not_latest_are_reported_and_refresh_history() {
    for (reason, expected) in [
        ("none", "no compaction to undo"),
        ("not_latest", "not latest"),
        ("publish_failed", "failed to publish"),
    ] {
        let mut state = applied_state("req-1");
        state.compaction.removing = Some("req-1".into());
        let result = remove_result(serde_json::json!({
            "removed": false, "reason": reason, "latest": "req-2",
        }));
        let effects = compaction::apply_remove_result(&mut state, &result);
        assert!(
            state
                .activity
                .entries
                .iter()
                .any(|entry| { entry.text.to_ascii_lowercase().contains(expected) }),
            "missing {expected} for {reason}"
        );
        assert!(state.compaction.removing.is_none());
        if reason == "not_latest" {
            assert!(effects.iter().any(|effect| matches!(
                effect,
                Effect::SendCommand(command) if command.name == "session.compactions"
            )));
        }
    }
}

#[test]
fn removal_result_success_and_busy_are_reported() {
    let mut state = applied_state("req-1");
    state.compaction.removing = Some("req-1".into());
    let result = remove_result(serde_json::json!({
        "removed": true, "request_id": "req-1",
        "from_index": 0, "to_index": 2,
    }));
    let _ = compaction::apply_remove_result(&mut state, &result);
    assert!(
        state
            .activity
            .entries
            .iter()
            .any(|entry| { entry.text.contains("undo requested request_id=req-1") })
    );

    let mut busy = applied_state("req-1");
    busy.compaction.removing = Some("req-1".into());
    let mut result = remove_result(serde_json::json!({}));
    result.ok = false;
    result.error = Some(
        serde_json::from_value(serde_json::json!({
            "code": "E_BUSY", "message": "busy", "retryable": true,
        }))
        .unwrap(),
    );
    let _ = compaction::apply_remove_result(&mut busy, &result);
    assert!(
        busy.activity
            .entries
            .iter()
            .any(|entry| { entry.text.contains("session is busy") })
    );
}
