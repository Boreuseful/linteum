//! Modal panels.

pub mod activity;
pub mod approval;
pub mod artifact;
pub mod compaction;
pub mod help;
pub mod subagents;

pub use activity::{activity_lines, render_activity};
pub use approval::{approval_modal_lines, render_approval_modal};
pub use artifact::{artifact_lines, render_artifact};
pub use compaction::{
    compaction_summary_lines, compaction_summary_scroll_limit, compaction_summary_scroll_metrics,
    compaction_undo_lines, compactions_lines, render_compaction_summary, render_compaction_undo,
    render_compactions,
};
pub use help::{help_lines, render_help};
pub use subagents::{
    render_subagent_context, render_subagents, subagent_context_lines,
    subagent_context_scroll_limit, subagent_list_lines,
};
