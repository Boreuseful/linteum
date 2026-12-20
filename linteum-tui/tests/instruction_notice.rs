use linteum_tui::protocol::Frame;
use linteum_tui::ui::Theme;
use linteum_tui::ui::widgets::transcript::transcript_lines;
use linteum_tui::viewmodel::notices::{
    compact_instruction_path, instruction_files, instruction_labels,
};
use linteum_tui::viewmodel::{InstructionItem, Item, SessionView, TuiState, apply_frame};
use ratatui::text::Line;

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

fn state() -> TuiState {
    TuiState {
        session: Some(SessionView {
            id: "s1".into(),
            workspace: Some("/workspace".into()),
            phase: "idle".into(),
            ..Default::default()
        }),
        ..Default::default()
    }
}

fn notice(seq: u64, files: &[&str]) -> Frame {
    let mut f = frame(
        "notice",
        seq,
        serde_json::json!({
            "kind": "instructions_injected",
            "files": files,
        }),
    );
    f.replay = true;
    f
}

fn user(seq: u64, text: &str) -> Frame {
    frame("user.message", seq, serde_json::json!({"text": text}))
}

fn text(line: &Line<'_>) -> String {
    line.spans
        .iter()
        .map(|span| span.content.as_ref())
        .collect()
}

#[test]
fn baseline_notice_waits_for_first_user_message() {
    let mut s = state();
    let f = notice(1, &["~/.linteum/AGENTS.md", "AGENTS.md"]);
    apply_frame(&mut s, &f, true);
    assert!(s.transcript.items.is_empty());
    assert_eq!(s.pending_instructions.len(), 1);

    apply_frame(&mut s, &user(2, "hello"), false);
    assert_eq!(s.transcript.items.len(), 2);
    assert!(matches!(s.transcript.items[0], Item::User(_)));
    assert!(matches!(&s.transcript.items[1], Item::Instruction(i) if i.files.len() == 2));
    assert!(s.pending_instructions.is_empty());
    assert!(s.turn_active);
}

#[test]
fn between_turn_notice_is_shown_after_next_user_message() {
    let mut s = state();
    apply_frame(&mut s, &user(1, "first"), false);
    apply_frame(
        &mut s,
        &frame(
            "assistant.message",
            2,
            serde_json::json!({
                "message": {"role": "assistant", "content": "done"},
                "tool_calls": [],
                "usage": {},
                "cost": {},
            }),
        ),
        false,
    );
    apply_frame(
        &mut s,
        &frame("agent.completed", 3, serde_json::json!({"round": 1})),
        false,
    );
    assert!(!s.turn_active);
    let f = notice(4, &["AGENTS.md"]);
    apply_frame(&mut s, &f, true);
    assert_eq!(s.transcript.items.len(), 2);
    assert_eq!(s.pending_instructions.len(), 1);

    apply_frame(&mut s, &user(5, "second"), false);
    let kinds: Vec<&str> = s
        .transcript
        .items
        .iter()
        .map(|item| match item {
            Item::User(_) => "user",
            Item::Assistant(_) => "assistant",
            Item::Instruction(_) => "instruction",
            _ => "other",
        })
        .collect();
    assert_eq!(kinds, ["user", "assistant", "user", "instruction"]);
}

#[test]
fn mid_turn_notice_is_rendered_in_the_current_turn() {
    let mut s = state();
    apply_frame(&mut s, &user(1, "work"), false);
    let f = frame(
        "notice",
        2,
        serde_json::json!({
            "kind": "instructions_injected",
            "files": ["pkg/AGENTS.md"],
        }),
    );
    apply_frame(&mut s, &f, false);
    assert_eq!(s.transcript.items.len(), 2);
    assert!(matches!(&s.transcript.items[1], Item::Instruction(i) if i.files == ["pkg/AGENTS.md"]));
    assert!(s.pending_instructions.is_empty());
}

#[test]
fn instruction_paths_are_compacted_for_display() {
    assert_eq!(
        compact_instruction_path("~/.linteum/AGENTS.md", Some("/workspace")),
        "AGENTS.md"
    );
    assert_eq!(
        compact_instruction_path("packages/app/AGENTS.md", Some("/repo/packages/app")),
        "AGENTS.md"
    );
    assert_eq!(
        compact_instruction_path("packages/app/sub/AGENTS.md", Some("/repo/packages/app")),
        "sub/AGENTS.md"
    );
    assert_eq!(
        compact_instruction_path("packages/app/AGENTS.md", Some("/workspace")),
        "packages/app/AGENTS.md"
    );
    assert_eq!(
        instruction_labels(
            &[
                "~/.linteum/AGENTS.md".into(),
                "packages/app/CLAUDE.md".into(),
                "packages/app/sub/AGENTS.md".into(),
                "~/.linteum/AGENTS.md".into(),
            ],
            Some("/repo/packages/app"),
        ),
        ["AGENTS.md", "CLAUDE.md", "sub/AGENTS.md"]
    );
    assert_eq!(
        instruction_files(&serde_json::json!({"files": ["a", "a", "", 1]})),
        ["a"]
    );
}

#[test]
fn injected_notice_renders_like_a_reasoning_line() {
    let mut s = state();
    s.session.as_mut().unwrap().workspace = Some("/repo/packages/app".into());
    s.transcript.items.push(Item::Instruction(InstructionItem {
        files: vec![
            "~/.linteum/AGENTS.md".into(),
            "packages/app/CLAUDE.md".into(),
            "packages/app/sub/AGENTS.md".into(),
        ],
    }));
    let theme = Theme::dark();
    let lines = transcript_lines(&s, 120, &theme);
    let injected = lines
        .iter()
        .find(|line| text(line).contains("Injected"))
        .expect("injected line");
    assert_eq!(
        text(injected),
        "Injected AGENTS.md / CLAUDE.md / sub/AGENTS.md"
    );
    assert_eq!(injected.spans[0].style, theme.reasoning);
}
