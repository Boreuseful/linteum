//! Inline context-compaction card.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::text::{Line, Span};

use crate::ui::Theme;
use crate::viewmodel::{CompactionCard, CompactionStatus};

use super::render_lines;

fn range(card: &CompactionCard) -> String {
    match (card.from_index, card.to_index) {
        (Some(from), Some(to)) if from >= 0 && to > from => {
            format!("messages {from}..{to}")
        }
        _ => "messages —".to_owned(),
    }
}

fn status_label(status: CompactionStatus) -> &'static str {
    match status {
        CompactionStatus::Started => "compacting…",
        CompactionStatus::Applied => "context compacted",
        CompactionStatus::Failed => "compaction failed",
        CompactionStatus::Interrupted => "result unknown",
    }
}

pub fn compaction_card_lines(card: &CompactionCard, theme: &Theme) -> Vec<Line<'static>> {
    let style = match card.status {
        CompactionStatus::Applied => theme.success,
        CompactionStatus::Failed => theme.danger,
        CompactionStatus::Interrupted => theme.warning,
        CompactionStatus::Started => theme.accent,
    };
    let mut header = format!("[{}] {}", status_label(card.status), range(card));
    if let Some(reason) = &card.reason {
        header.push_str(&format!(" · {reason}"));
    }
    if card.fallback {
        header.push_str(" · fallback");
    }
    let mut lines = vec![Line::from(Span::styled(header, style))];

    match card.status {
        CompactionStatus::Started => {
            if let Some(target) = card.target_tokens {
                lines.push(Line::from(Span::styled(
                    format!("target <= {target} tokens"),
                    theme.muted,
                )));
            }
        }
        CompactionStatus::Applied => {
            let mut parts = Vec::new();
            if let Some(count) = card.message_count {
                parts.push(format!("{count} messages"));
            }
            if let Some(range) = card.range_tokens {
                parts.push(format!("range {range}"));
            }
            if let Some(checkpoint) = card.checkpoint_tokens {
                parts.push(format!("checkpoint {checkpoint}"));
            }
            if let Some(freed) = card.freed_tokens {
                parts.push(format!("freed {freed}"));
            }
            if let Some(summary) = card.summary_tokens {
                parts.push(format!("summary {summary}"));
            }
            if !parts.is_empty() {
                lines.push(Line::from(Span::styled(
                    parts.join(" · ") + " tokens",
                    theme.muted,
                )));
            }
            if let Some(summary) = &card.summary {
                for line in summary.lines().take(6) {
                    lines.push(Line::from(Span::styled(line.to_owned(), theme.text)));
                }
                if card
                    .summary
                    .as_ref()
                    .is_some_and(|text| text.lines().count() > 6)
                {
                    lines.push(Line::from(Span::styled("…", theme.muted)));
                }
            }
            if card.summary_artifact.is_some() || card.summary.is_some() {
                lines.push(Line::from(Span::styled(
                    "summary available (palette: latest compaction summary)",
                    theme.muted,
                )));
            }
        }
        CompactionStatus::Failed => {
            let mut detail = String::from("stage ");
            detail.push_str(card.stage.as_deref().unwrap_or("unknown"));
            if let Some(code) = &card.code {
                detail.push_str(&format!(" · {code}"));
            }
            if card.retryable {
                detail.push_str(" · retryable");
            }
            if card.view_changed {
                detail.push_str(" · view changed");
            }
            lines.push(Line::from(Span::styled(detail, theme.danger)));
            if let Some(error) = &card.error {
                lines.push(Line::from(Span::styled(
                    format!("{}: {}", error.code, error.message),
                    theme.danger,
                )));
            }
        }
        CompactionStatus::Interrupted => {
            lines.push(Line::from(Span::styled(
                "the stream ended before a terminal fact arrived",
                theme.muted,
            )));
        }
    }
    lines
}

pub fn render_compaction_card(area: Rect, buf: &mut Buffer, card: &CompactionCard, theme: &Theme) {
    render_lines(area, buf, &compaction_card_lines(card, theme));
}
