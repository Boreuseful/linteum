#![allow(clippy::field_reassign_with_default)]

use linteum_tui::protocol::Frame;
use linteum_tui::ui::Theme;
use linteum_tui::ui::widgets::transcript::transcript_lines;
use linteum_tui::viewmodel::{
    ConnectionState, Effect, Input, Item, SessionView, TuiState, UiAction, reduce,
};

fn state() -> TuiState {
    let mut state = TuiState::default();
    state.connection = ConnectionState::Live;
    state.features = vec!["attachments.user".into()];
    state.session = Some(SessionView {
        id: "s1".into(),
        workspace: Some("/tmp/ws".into()),
        ..Default::default()
    });
    state
}

#[test]
fn slash_image_emits_local_upload_command() {
    let mut s = state();
    s.composer.text = "/image chart.png describe this".into();
    let effects = reduce(&mut s, Input::Action(UiAction::ExecuteSlashCommand));
    assert!(s.composer.text.is_empty());
    assert_eq!(s.queue.entries.len(), 1);
    let Effect::SendCommand(spec) = &effects[0] else {
        panic!("expected SendCommand");
    };
    assert_eq!(spec.name, "__attachment_local");
    assert_eq!(spec.args["path"], "/tmp/ws/chart.png");
    assert_eq!(spec.args["text"], "describe this");
    assert_eq!(spec.session_id.as_deref(), Some("s1"));
}

#[test]
fn slash_image_requires_feature_and_arguments() {
    let mut s = state();
    s.features.clear();
    s.composer.text = "/image chart.png".into();
    let effects = reduce(&mut s, Input::Action(UiAction::ExecuteSlashCommand));
    assert!(matches!(
        &effects[0],
        Effect::ShowToast(toast) if toast.text.contains("does not support")
    ));

    let mut s = state();
    s.composer.text = "/image".into();
    let effects = reduce(&mut s, Input::Action(UiAction::ExecuteSlashCommand));
    assert!(matches!(
        &effects[0],
        Effect::ShowToast(toast) if toast.text.contains("usage:")
    ));
}

#[test]
fn user_message_frame_keeps_image_labels_in_transcript() {
    let mut s = state();
    s.connection = ConnectionState::Live;
    let frame = Frame {
        v: 1,
        id: "f-1".into(),
        frame: "user.message".into(),
        payload: serde_json::json!({
            "text": "look",
            "client_message_id": "m1",
            "content": [
                {"type": "text", "text": "look"},
                {
                    "type": "image", "ref": "art:abc", "mime": "image/png",
                    "bytes": 10, "width": 1, "height": 1, "name": "chart.png"
                }
            ]
        }),
        session_id: Some("s1".into()),
        seq: Some(1),
        ephemeral: false,
        replay: false,
        ordinal: 0,
    };
    reduce(&mut s, Input::Frame(frame));
    let user = s
        .transcript
        .items
        .iter()
        .find_map(|item| match item {
            Item::User(user) => Some(user),
            _ => None,
        })
        .expect("user item");
    assert_eq!(user.text, "look");
    assert_eq!(user.images, vec!["chart.png".to_owned()]);
    let text: String = transcript_lines(&s, 80, &Theme::dark())
        .iter()
        .flat_map(|line| line.spans.iter().map(|span| span.content.to_string()))
        .collect();
    assert!(text.contains("[image: chart.png]"));
}
