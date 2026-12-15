//! Compaction history and summary overlays.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::text::{Line, Span};
use ratatui::widgets::{Clear, Widget};

use crate::ui::Theme;
use crate::ui::widgets::render_lines;
use crate::viewmodel::{TuiState, compaction};

pub fn compactions_lines(state: &TuiState, theme: &Theme) -> Vec<Line<'static>> {
    let history = &state.compaction.history;
    let mut lines = vec![Line::from(Span::styled(
        "compaction history — Enter opens a summary, Esc closes",
        theme.muted,
    ))];
    if history.loading {
        lines.push(Line::from(Span::styled("loading…", theme.muted)));
        return lines;
    }
    if let Some(error) = &history.error {
        lines.push(Line::from(Span::styled(
            format!("{}: {}", error.code, error.message),
            theme.danger,
        )));
        return lines;
    }
    if history.items.is_empty() {
        lines.push(Line::from(Span::styled(
            "no compaction records",
            theme.muted,
        )));
    }
    for (index, record) in history.items.iter().enumerate() {
        let selected = index == history.selected;
        let marker = if selected { "> " } else { "  " };
        let range = match (record.from_index, record.to_index) {
            (Some(from), Some(to)) if from >= 0 && to > from => format!("{from}..{to}"),
            _ => "—".to_owned(),
        };
        let mut text = format!(
            "{marker}{} [{range}) {}",
            record.request_id,
            record.reason.as_deref().unwrap_or("unknown")
        );
        if let Some(count) = record.message_count {
            text.push_str(&format!(" · {count} messages"));
        }
        if let Some(freed) = record.freed_tokens {
            text.push_str(&format!(" · freed {freed}"));
        }
        if record.summary_artifact.is_some() {
            text.push_str(" · artifact");
        } else if record.summary.is_some() {
            text.push_str(" · inline");
        }
        let style = if selected {
            theme.selection
        } else {
            theme.text
        };
        lines.push(Line::from(Span::styled(text, style)));
    }
    if let Some(inflight) = &history.inflight {
        lines.push(Line::from(Span::styled(
            format!("inflight: {inflight}"),
            theme.warning,
        )));
    }
    lines
}

pub fn render_compactions(area: Rect, buf: &mut Buffer, state: &TuiState, theme: &Theme) {
    // The overlay is modal: clear the page first so a short list cannot leave
    // the transcript visible underneath it.
    Clear.render(area, buf);
    render_lines(area, buf, &compactions_lines(state, theme));
}

pub fn compaction_undo_lines(state: &TuiState, theme: &Theme) -> Vec<Line<'static>> {
    let target = state.compaction.undo_target.as_deref().unwrap_or("latest");
    vec![
        Line::from(Span::styled("Undo latest compaction?", theme.text)),
        Line::from(Span::styled(
            "Summary is removed from future requests; past replies and trimmed tool output stay.",
            theme.muted,
        )),
        Line::from(Span::styled(format!("target: {target}"), theme.muted)),
        Line::from(vec![
            Span::styled("[y] confirm  ", theme.success),
            Span::styled("[n] cancel", theme.muted),
        ]),
    ]
}

pub fn render_compaction_undo(area: Rect, buf: &mut Buffer, state: &TuiState, theme: &Theme) {
    Clear.render(area, buf);
    render_lines(area, buf, &compaction_undo_lines(state, theme));
}

pub fn compaction_summary_lines(state: &TuiState, theme: &Theme) -> Vec<Line<'static>> {
    let Some(summary) = state.compaction.summary.as_ref() else {
        return Vec::new();
    };
    let mut lines = vec![Line::from(Span::styled(
        format!("compaction summary · {}", summary.request_id),
        theme.muted,
    ))];
    if let Some(error) = &summary.error {
        lines.push(Line::from(Span::styled(
            format!("{}: {}", error.code, error.message),
            theme.danger,
        )));
    }
    if summary.loading {
        lines.push(Line::from(Span::styled("loading summary…", theme.muted)));
        return lines;
    }
    match compaction::summary_text(state) {
        Some(text) if !text.is_empty() => {
            lines.extend(
                text.lines()
                    .map(|line| Line::from(Span::styled(line.to_owned(), theme.text))),
            );
            if summary
                .artifact
                .as_ref()
                .is_some_and(|artifact| artifact.eof)
            {
                lines.push(Line::from(Span::styled("(end of summary)", theme.muted)));
            }
        }
        _ => lines.push(Line::from(Span::styled(
            "no summary available",
            theme.muted,
        ))),
    }
    lines
}

pub fn render_compaction_summary(area: Rect, buf: &mut Buffer, state: &TuiState, theme: &Theme) {
    Clear.render(area, buf);
    let Some(summary) = state.compaction.summary.as_ref() else {
        return;
    };
    let lines = summary_render_lines(state, theme, area.width);
    // Keep the viewport full: never scroll past the last screenful.
    let max_scroll = lines.len().saturating_sub(area.height as usize);
    let offset = (summary.scroll as usize).min(max_scroll);
    let visible: Vec<Line<'static>> = lines.into_iter().skip(offset).collect();
    render_lines(area, buf, &visible);
}

/// Rendered line count and viewport for the summary overlay at `width x height`.
///
/// Theme styles do not affect the line count, so the UI layer can measure
/// before the next draw with the mono theme.
pub fn compaction_summary_scroll_metrics(
    state: &TuiState,
    width: u16,
    height: u16,
) -> (usize, usize) {
    let lines = summary_render_lines(state, &Theme::mono(), width);
    (lines.len(), usize::from(height))
}

/// Largest useful scroll offset for the summary overlay at `width x height`.
pub fn compaction_summary_scroll_limit(state: &TuiState, width: u16, height: u16) -> usize {
    let (total_lines, viewport) = compaction_summary_scroll_metrics(state, width, height);
    total_lines.saturating_sub(viewport)
}

fn summary_render_lines(state: &TuiState, theme: &Theme, width: u16) -> Vec<Line<'static>> {
    let Some(summary) = state.compaction.summary.as_ref() else {
        return Vec::new();
    };
    let mut lines = vec![Line::from(Span::styled(
        format!("compaction summary · {}", summary.request_id),
        theme.muted,
    ))];
    if let Some(error) = &summary.error {
        lines.push(Line::from(Span::styled(
            format!("{}: {}", error.code, error.message),
            theme.danger,
        )));
    }
    if summary.loading {
        lines.push(Line::from(Span::styled("loading summary…", theme.muted)));
    } else if let Some(text) = compaction::summary_text(state) {
        if text.is_empty() {
            lines.push(Line::from(Span::styled(
                "no summary available",
                theme.muted,
            )));
        } else {
            // Summary bodies are Markdown; use the same renderer as assistant
            // messages so headings/lists/code keep their layout.
            lines.extend(crate::render::markdown::render_markdown(text, width, theme));
            if summary.truncated && summary.artifact.is_none() {
                lines.push(Line::from(Span::styled(
                    "summary preview truncated; the full text is unavailable",
                    theme.warning,
                )));
            }
        }
    } else {
        lines.push(Line::from(Span::styled(
            "no summary available",
            theme.muted,
        )));
    }
    lines
}
