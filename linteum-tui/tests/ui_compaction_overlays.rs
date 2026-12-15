#![allow(clippy::field_reassign_with_default)]

use linteum_tui::ui::Theme;
use linteum_tui::ui::overlays::{
    render_compaction_summary, render_compaction_undo, render_compactions,
};
use linteum_tui::viewmodel::{CompactionRecord, CompactionSummary, TuiState};
use ratatui::buffer::Buffer;
use ratatui::layout::Rect;

const AREA: Rect = Rect::new(0, 0, 80, 24);

fn page_buffer() -> Buffer {
    let mut buf = Buffer::empty(AREA);
    for cell in &mut buf.content {
        cell.set_symbol("X");
    }
    buf
}

fn assert_page_cleared(buf: &Buffer) {
    for y in AREA.top()..AREA.bottom() {
        for x in AREA.left()..AREA.right() {
            assert_ne!(
                buf[(x, y)].symbol(),
                "X",
                "chat page glyph leaked into the overlay at ({x}, {y})"
            );
        }
    }
}

fn rendered_text(buf: &Buffer) -> String {
    buf.content.iter().map(|cell| cell.symbol()).collect()
}

#[test]
fn compaction_history_overlay_clears_the_page() {
    let mut state = TuiState::default();
    state.compaction.history.items.push(CompactionRecord {
        request_id: "req-1".into(),
        from_index: Some(0),
        to_index: Some(4),
        message_count: Some(4),
        reason: Some("manual".into()),
        freed_tokens: Some(1200),
        ..Default::default()
    });
    let mut buf = page_buffer();
    render_compactions(AREA, &mut buf, &state, &Theme::dark());

    assert_page_cleared(&buf);
    assert!(rendered_text(&buf).contains("req-1"));
}

#[test]
fn compaction_undo_overlay_clears_the_page() {
    let mut state = TuiState::default();
    state.compaction.undo_target = Some("req-1".into());
    let mut buf = page_buffer();
    render_compaction_undo(AREA, &mut buf, &state, &Theme::dark());

    assert_page_cleared(&buf);
    assert!(rendered_text(&buf).contains("Undo latest compaction?"));
}

#[test]
fn compaction_summary_overlay_clears_the_page() {
    let mut state = TuiState::default();
    state.compaction.summary = Some(CompactionSummary {
        request_id: "req-1".into(),
        inline: Some("short summary".into()),
        ..Default::default()
    });
    let mut buf = page_buffer();
    render_compaction_summary(AREA, &mut buf, &state, &Theme::dark());

    assert_page_cleared(&buf);
    assert!(rendered_text(&buf).contains("short summary"));
}
