#![allow(clippy::field_reassign_with_default)]

use linteum_tui::ui::Theme;
use linteum_tui::ui::overlays::{
    render_compaction_summary, render_compaction_undo, render_compactions,
};
use linteum_tui::viewmodel::{
    CompactionRecord, CompactionSummary, Input, Overlay, TuiState, UiAction, reduce,
};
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

fn summary_with_lines(count: usize) -> CompactionSummary {
    CompactionSummary {
        request_id: "req-1".into(),
        inline: Some(
            (0..count)
                .map(|index| format!("line {index}"))
                .collect::<Vec<_>>()
                .join("\n"),
        ),
        ..Default::default()
    }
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

#[test]
fn compaction_summary_scroll_clamps_to_the_last_screenful() {
    let mut state = TuiState::default();
    state.overlay = Some(Overlay::CompactionSummary);
    state.compaction.summary = Some(summary_with_lines(40));

    for _ in 0..10 {
        reduce(
            &mut state,
            Input::Scroll {
                action: UiAction::ScrollPageDown,
                total_lines: 50,
                viewport: 10,
            },
        );
    }
    assert_eq!(state.compaction.summary.as_ref().unwrap().scroll, 40);
    reduce(
        &mut state,
        Input::Scroll {
            action: UiAction::ScrollDown,
            total_lines: 50,
            viewport: 10,
        },
    );
    assert_eq!(state.compaction.summary.as_ref().unwrap().scroll, 40);
    reduce(
        &mut state,
        Input::Scroll {
            action: UiAction::ScrollBottom,
            total_lines: 50,
            viewport: 10,
        },
    );
    assert_eq!(state.compaction.summary.as_ref().unwrap().scroll, 40);
    reduce(
        &mut state,
        Input::Scroll {
            action: UiAction::ScrollUp,
            total_lines: 50,
            viewport: 10,
        },
    );
    assert_eq!(state.compaction.summary.as_ref().unwrap().scroll, 39);
    assert_eq!(state.transcript.scroll.offset, 0);
}

#[test]
fn short_compaction_summary_does_not_scroll() {
    let mut state = TuiState::default();
    state.overlay = Some(Overlay::CompactionSummary);
    state.compaction.summary = Some(summary_with_lines(4));
    reduce(
        &mut state,
        Input::Scroll {
            action: UiAction::ScrollPageDown,
            total_lines: 5,
            viewport: 24,
        },
    );
    assert_eq!(state.compaction.summary.as_ref().unwrap().scroll, 0);
}

#[test]
fn compaction_summary_renderer_clamps_an_over_large_scroll() {
    let mut state = TuiState::default();
    state.compaction.summary = Some(summary_with_lines(40));
    state.compaction.summary.as_mut().unwrap().scroll = u16::MAX;
    let area = Rect::new(0, 0, 40, 10);
    let mut buf = Buffer::empty(area);
    render_compaction_summary(area, &mut buf, &state, &Theme::dark());
    let rendered = rendered_text(&buf);
    assert!(
        rendered.contains("line 39"),
        "the bottom of the summary should remain visible: {rendered:?}"
    );
    assert!(
        !rendered.contains("line 0"),
        "the top should be scrolled out at the bottom: {rendered:?}"
    );
}
