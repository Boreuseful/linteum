"""Schema metadata for config CLIs and UIs.

The config layer is the single source of truth for *what* can be configured.
This module turns the dataclasses in :mod:`linteum_agent.config.schema` into a
transport-friendly description so future CLI/TUI/Web settings pages can
render forms without hard-coding field lists:

    {"version": 2, "sections": [
        {"key": "agent.profiles", "title": "模型 Profiles", "fields": [
            {"key": "agent.profiles", "type": "map", "default": {...},
             "item_fields": [{"key": "model", "type": "str", ...}],
             "apply_scope": "new_session", ...}
        ]}
    ]}

Metadata is intentionally descriptive, not authoritative: defaults and types
come from the dataclasses; this module only adds titles, enums, ranges,
secret markers and the apply scope.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any, Mapping

from ..runtime.llm.config import LLMConfig, PROVIDER_DEFAULTS
from .schema import (
    CONFIG_VERSION,
    DEFAULT_MODEL,
    DEFAULT_PROVIDER,
    AppConfig,
    ConfigError,
    _coerce,
    default_config,
)

#: Display title for each section (dotted prefix).
SECTION_TITLES: dict[str, str] = {
    "agent.profiles": "模型 Profiles",
    "agent.context": "上下文",
    "agent.instructions": "上下文指令",
    "agent.tools": "工具与审批",
    "agent.images": "图像输入",
    "agent.background": "后台任务 (Async ReAct)",
    "agent.skills": "Skills",
    "agent.subagents": "子代理",
    "agent.steering": "轮次引导",
    "agent.budget": "预算",
    "agent.session": "会话默认值",
    "agent.modes": "模式",
    "agent.plugins": "插件",
    "gateway": "网关",
    "gateway.websocket": "WebSocket",
    "gateway.limits": "网关限制",
    "gateway.delta": "流式增量",
    "gateway.history": "历史分页",
    "gateway.backpressure": "背压",
    "gateway.plugins": "插件管理",
    "gateway.config": "配置管理",
    "storage": "存储",
    "storage.checkpoints": "Checkpoint",
    "logging": "日志",
    "ui": "界面",
}

#: Preferred section order for UIs; unknown sections are appended alphabetically.
SECTION_ORDER: tuple[str, ...] = (
    "agent.profiles",
    "agent.context",
    "agent.instructions",
    "agent.tools",
    "agent.images",
    "agent.background",
    "agent.skills",
    "agent.subagents",
    "agent.steering",
    "agent.budget",
    "agent.session",
    "agent.modes",
    "agent.plugins",
    "gateway",
    "gateway.websocket",
    "gateway.limits",
    "gateway.delta",
    "gateway.history",
    "gateway.backpressure",
    "gateway.plugins",
    "gateway.config",
    "storage",
    "storage.checkpoints",
    "logging",
    "ui",
)

#: Localized section titles.  ``title`` above stays the canonical Chinese
#: value; clients fall back to it when a locale is absent.
SECTION_TITLES_I18N: dict[str, dict[str, str]] = {
    "agent.profiles": {"en": "Model Profiles"},
    "agent.context": {"en": "Context"},
    "agent.instructions": {"en": "Workspace Instructions"},
    "agent.tools": {"en": "Tools & Approval"},
    "agent.images": {"en": "Image Input"},
    "agent.background": {"en": "Background Tasks"},
    "agent.skills": {"en": "Skills"},
    "agent.subagents": {"en": "Subagents"},
    "agent.steering": {"en": "Turn Steering"},
    "agent.budget": {"en": "Budget"},
    "agent.session": {"en": "Session Defaults"},
    "agent.modes": {"en": "Modes"},
    "agent.plugins": {"en": "Plugins"},
    "gateway": {"en": "Gateway"},
    "gateway.websocket": {"en": "WebSocket"},
    "gateway.limits": {"en": "Gateway Limits"},
    "gateway.delta": {"en": "Streaming Deltas"},
    "gateway.history": {"en": "History Paging"},
    "gateway.backpressure": {"en": "Backpressure"},
    "gateway.plugins": {"en": "Plugin Management"},
    "gateway.config": {"en": "Config Management"},
    "storage": {"en": "Storage"},
    "storage.checkpoints": {"en": "Checkpoints"},
    "logging": {"en": "Logging"},
    "ui": {"en": "Interface"},
}

#: Localized field text.  Shape: ``{key: {locale: {title?, description?}}}``.
#: Phase 3 fills this incrementally; missing entries fall back to FIELD_META.
FIELD_I18N: dict[str, dict[str, dict[str, str]]] = {
    "agent.context.max_tokens": {
        "en": {
            "title": "Context budget (tokens)",
            "description": "Maximum context tokens kept for a request.",
        },
    },
    "agent.instructions.enabled": {
        "en": {"title": "Enable workspace instructions"},
    },
    "agent.instructions.max_bytes": {
        "en": {"title": "Per-chain byte budget"},
    },
    "agent.instructions.max_source_bytes": {
        "en": {"title": "Max bytes per source file"},
    },
    "agent.instructions.project_root_markers": {
        "en": {"title": "Project root markers"},
    },
    "agent.instructions.instruction_file_candidates": {
        "en": {"title": "Instruction file candidates"},
    },
    "agent.instructions.local_instruction_file_candidates": {
        "en": {"title": "Local instruction file candidates"},
    },
}

#: Per-field metadata for one ``LLMConfig``, keyed by the bare field name.
#: Dynamic ``agent.profiles.<name>.<field>`` specs and the ``item_fields``
#: template on the ``agent.profiles`` / ``agent.fallbacks`` leaves both use it.
LLM_FIELD_META: dict[str, dict[str, Any]] = {
    "provider": {
        "title": "Provider",
        "type": "enum",
        "enum": tuple(sorted(PROVIDER_DEFAULTS)),
        "allow_custom": True,
        "description": "模型厂商；未知厂商需要同时设置 base_url。",
    },
    "model": {
        "title": "模型 ID",
        "description": "厂商使用的模型名，例如 deepseek-chat 或 gpt-4o-mini。",
    },
    "openai_mode": {
        "title": "OpenAI 模式",
        "type": "enum",
        "enum": ("responses", "chat_completions"),
        "nullable": True,
        "description": "仅 OpenAI 系 provider 使用；null 表示沿用厂商默认。",
    },
    "api_key": {
        "title": "API Key",
        "secret": True,
        "description": "可写字面值（文件权限 0600）或 ${ENV_VAR}。",
    },
    "base_url": {
        "title": "Base URL",
        "nullable": True,
        "description": "自定义/兼容端点；null 表示使用厂商默认地址。",
    },
    "timeout": {
        "title": "请求超时（秒）",
        "type": "float",
        "minimum": 1,
    },
    "temperature": {
        "title": "Temperature",
        "type": "float",
        "minimum": 0,
        "maximum": 2,
        "nullable": True,
    },
    "max_tokens": {
        "title": "最大输出 tokens",
        "type": "int",
        "minimum": 1,
    },
    "context_window": {
        "title": "模型上下文窗口 tokens",
        "type": "int",
        "minimum": 0,
        "description": "0 表示未知；压缩策略会按此窗口计算触发阈值。",
    },
    "top_p": {
        "title": "Top P",
        "type": "float",
        "minimum": 0,
        "maximum": 1,
        "nullable": True,
    },
    "reasoning_effort": {
        "title": "Reasoning effort",
        "nullable": True,
        "advanced": True,
    },
    "thinking": {
        "title": "Thinking",
        "type": "bool",
        "nullable": True,
        "advanced": True,
    },
    "input_modalities": {
        "title": "输入模态",
        "type": "list",
        "item_type": "str",
        "description": "空=未声明；[text]=显式纯文本；[text, image]=显式支持图像。",
    },
}

#: Per-field overrides.  Anything omitted is inferred from the dataclass.
FIELD_META: dict[str, dict[str, Any]] = {
    # -- agent profiles -------------------------------------------------
    "agent.default_profile": {
        "title": "默认 Profile",
        "section": "agent.profiles",
        "description": "未显式指定 profile 的会话使用它；必须是 agent.profiles 的键。",
    },
    "agent.profiles": {
        "title": "Profiles",
        "type": "map",
        "item_type": "object",
        "item_section": "agent.profiles",
        "section": "agent.profiles",
        "advanced": True,
        "description": "唯一的 LLM 配置来源；会话通过 session.create {profile} 选择。",
    },
    "agent.fallbacks": {
        "title": "Fallback 链",
        "type": "list",
        "item_type": "object",
        "item_section": "agent.profiles",
        "section": "agent.profiles",
        "advanced": True,
        "description": "选中 profile 失败后按顺序尝试的 provider/model 候选。",
    },
    # -- agent.context --------------------------------------------------
    "agent.context.policy": {
        "title": "上下文策略",
        "type": "enum",
        "enum": ("passthrough", "compacting"),
    },
    "agent.context.max_tokens": {
        "title": "上下文预算 tokens",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.compact_to_tokens": {
        "title": "压缩后目标 tokens",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.keep_last_messages": {
        "title": "保留最近消息数",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.max_summary_tokens": {
        "title": "摘要 tokens 上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.context.window_tokens": {
        "title": "模型窗口 tokens",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.trigger_ratio": {
        "title": "触发窗口比例",
        "type": "float",
        "minimum": 0.0,
        "maximum": 1.0,
    },
    "agent.context.output_reserve_tokens": {
        "title": "回答预留 tokens",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.safety_margin_tokens": {
        "title": "硬上限安全余量 tokens",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.tool_output_max_tokens": {
        "title": "工具输出削减预算 tokens",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.tail_budget_tokens": {
        "title": "尾部保留预算 tokens",
        "type": "int",
        "minimum": 0,
    },
    "agent.context.summary_input_ratio": {
        "title": "摘要输入窗口比例",
        "type": "float",
        "minimum": 0.0,
        "maximum": 1.0,
    },
    "agent.context.chunk_input_ratio": {
        "title": "摘要分块窗口比例",
        "type": "float",
        "minimum": 0.0,
        "maximum": 1.0,
    },
    "agent.context.max_summary_chunks": {
        "title": "摘要最大分段数",
        "type": "int",
        "minimum": 1,
    },
    "agent.context.allow_fallback": {
        "title": "允许确定性兜底",
        "type": "bool",
    },
    "agent.context.summary_profile": {
        "title": "摘要模型 Profile",
        "type": "str",
    },
    # -- agent.instructions ---------------------------------------------
    "agent.instructions.enabled": {
        "title": "启用工作区指令",
        "type": "bool",
        "description": "激活会话时读取 AGENTS.md / CLAUDE.md 并注入基线消息。",
    },
    "agent.instructions.max_bytes": {
        "title": "单链指令预算（字节）",
        "type": "int",
        "minimum": 1,
        "maximum": 64 * 1024,
    },
    "agent.instructions.max_source_bytes": {
        "title": "单文件读取上限（字节）",
        "type": "int",
        "minimum": 1,
    },
    "agent.instructions.project_root_markers": {
        "title": "项目根标记",
        "type": "list",
        "item_type": "str",
    },
    "agent.instructions.instruction_file_candidates": {
        "title": "指令文件名候选",
        "type": "list",
        "item_type": "str",
    },
    "agent.instructions.local_instruction_file_candidates": {
        "title": "本地叠加指令文件名",
        "type": "list",
        "item_type": "str",
    },
    # -- agent.tools ----------------------------------------------------
    "agent.tools.approval": {
        "title": "审批策略",
        "type": "enum",
        "enum": ("ask", "allow", "deny"),
        "description": "ask=人工审批；allow=自动放行；deny=自动拒绝。",
    },
    "agent.tools.auto_approve": {
        "title": "免审批工具",
        "type": "list",
        "item_type": "str",
        "description": "approval=ask 时这些工具直接执行；deny 仍会拒绝。",
    },
    "agent.tools.bash_timeout": {
        "title": "Bash 超时（秒）",
        "type": "float",
        "minimum": 0.1,
    },
    # -- agent.images ---------------------------------------------------
    "agent.images.enabled": {
        "title": "启用图像读取",
        "type": "bool",
        "description": "注册 read_image 工具；仍需附件存储可用且当前路由声明 image。",
    },
    "agent.images.max_bytes": {
        "title": "单图字节上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.images.max_pixels": {
        "title": "单图总像素上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.images.max_side": {
        "title": "单图单边像素上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.images.max_images_per_tool_result": {
        "title": "单次工具结果图片数上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.images.max_images_per_user_message": {
        "title": "单条用户消息图片数上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.images.max_user_message_image_bytes": {
        "title": "单条用户消息图片总字节上限",
        "type": "int",
        "minimum": 1,
    },
    # -- agent.background (async ReAct) ---------------------------------
    "agent.background.enabled": {
        "title": "启用后台任务",
        "type": "bool",
        "description": (
            "开启后根会话注入 start/stop/list_tasks；默认关闭，现有行为不变。"
        ),
    },
    "agent.background.auto_continue": {
        "title": "空闲自动续跑",
        "type": "bool",
        "description": (
            "后台任务 completed/failed 且会话空闲时自动发起下一步推理。"
        ),
    },
    "agent.background.allow": {
        "title": "允许后台执行的工具",
        "type": "list",
        "item_type": "str",
        "description": (
            "唯一授权边界；空列表表示不允许任何后台任务。子代理工具名必须"
            "显式写入（仅启用 subagents 不会自动授权）。"
        ),
    },
    "agent.background.max_running_per_session": {
        "title": "单会话并发任务上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.background.max_running_total": {
        "title": "进程级并发任务上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.background.max_queued_per_session": {
        "title": "单会话待命任务上限",
        "type": "int",
        "minimum": 0,
        "description": (
            "并发已满时新 start 进入 queued 待命；超过此上限才返回 "
            "E_BACKGROUND_LIMIT。0 表示不排队（旧行为）。"
        ),
    },
    "agent.background.max_terminal_tasks": {
        "title": "终态任务保留数",
        "type": "int",
        "minimum": 1,
        "description": "manager/UI 保留的终态元数据上限；reducer 使用固定 32。",
    },
    "agent.background.default_timeout_s": {
        "title": "后台默认超时（秒）",
        "type": "float",
        "minimum": 0.0,
    },
    "agent.background.max_timeout_s": {
        "title": "后台超时上限（秒）",
        "type": "float",
        "minimum": 0.0,
    },
    "agent.background.stop_grace_ms": {
        "title": "停止宽限期（毫秒）",
        "type": "int",
        "minimum": 0,
        "description": "发出取消后等待底层终态的时间；超时强制 stopped。",
    },
    "agent.background.cancel_on_interrupt": {
        "title": "中断时取消后台任务",
        "type": "bool",
        "description": "默认 false：用户中断只停前台，后台任务继续运行。",
    },
    "agent.background.max_output_bytes": {
        "title": "单任务输出上限（字节）",
        "type": "int",
        "minimum": 1,
    },
    # -- agent.steering -------------------------------------------------
    "agent.steering.enabled": {
        "title": "Turn 边界插话",
        "type": "bool",
        "description": (
            "用户消息在 LLM/前台工具执行期间到达时，把可后台化的前台调用 "
            "adoption 为后台任务，使消息在当前 Turn 边界注入。默认开启；"
            "显式 start 仍需 agent.background.enabled。"
        ),
    },
    # -- agent.subagents ------------------------------------------------
    "agent.subagents.enabled": {
        "title": "启用子代理",
        "type": "bool",
        "description": "开启后根会话注入 spawn_subagent 工具；默认关闭。",
    },
    "agent.subagents.tool_name": {
        "title": "子代理工具名",
        "type": "str",
        "description": "保留的工具名；子会话不会注册同名工具（max_depth=1）。",
    },
    "agent.subagents.max_depth": {
        "title": "最大委托深度",
        "type": "int",
        "minimum": 1,
        "description": "当前实现只支持 1：子会话不再委托。",
    },
    "agent.subagents.max_concurrent_per_session": {
        "title": "单会话子代理并发上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.subagents.max_queued_per_session": {
        "title": "单会话子代理排队上限",
        "type": "int",
        "minimum": 0,
    },
    "agent.subagents.default_timeout_ms": {
        "title": "子代理默认超时 ms",
        "type": "int",
        "minimum": 0,
    },
    "agent.subagents.max_timeout_ms": {
        "title": "子代理超时上限 ms",
        "type": "int",
        "minimum": 0,
    },
    "agent.subagents.cancel_grace_ms": {
        "title": "子代理取消宽限 ms",
        "type": "int",
        "minimum": 0,
        "advanced": True,
    },
    "agent.subagents.max_prompt_bytes": {
        "title": "子代理 prompt 上限字节",
        "type": "int",
        "minimum": 0,
        "advanced": True,
    },
    "agent.subagents.max_summary_bytes": {
        "title": "子代理摘要上限字节",
        "type": "int",
        "minimum": 0,
        "advanced": True,
    },
    "agent.subagents.progress_interval_ms": {
        "title": "子代理进度间隔 ms",
        "type": "int",
        "minimum": 0,
        "advanced": True,
    },
    "agent.subagents.default_tools": {
        "title": "子代理默认工具",
        "type": "list",
        "item_type": "str",
        "description": "父会话未显式指定 tools 时子会话使用的工具名列表。",
    },
    "agent.subagents.allowed_tools": {
        "title": "子代理允许工具",
        "type": "list",
        "item_type": "str",
        "description": "模型只能收窄到这些工具；不在列表中的请求会失败。",
    },
    "agent.subagents.default_model_profile": {
        "title": "子代理默认模型 Profile",
        "type": "str",
        "description": "父会话未显式指定 model_profile 时使用。",
    },
    "agent.subagents.allowed_model_profiles": {
        "title": "子代理允许模型 Profile",
        "type": "list",
        "item_type": "str",
        "description": "模型只能选择这些 profile；不在列表中的请求会失败。",
    },
    "agent.subagents.approval_policy": {
        "title": "子代理审批策略",
        "type": "enum",
        "enum": ("allow", "deny", "inherit"),
        "description": "allow=直接执行；deny=拒绝；inherit=跟随父会话。",
    },
    "agent.subagents.inherit_skills": {
        "title": "子代理继承 Skills",
        "type": "bool",
        "description": "子会话是否继承父会话的 skills 索引。",
    },
    "agent.subagents.max_tokens": {
        "title": "子代理 token 上限",
        "type": "int",
        "minimum": 0,
        "description": "0 表示不限制。",
        "advanced": True,
    },
    "agent.subagents.max_usd": {
        "title": "子代理费用上限 USD",
        "type": "float",
        "minimum": 0,
        "description": "0 表示不限制。",
        "advanced": True,
    },
    "agent.subagents.max_rounds": {
        "title": "子代理轮次上限",
        "type": "int",
        "minimum": 0,
        "description": "0 表示不限制。",
        "advanced": True,
    },
    "agent.subagents.max_wall_ms": {
        "title": "子代理墙钟上限 ms",
        "type": "int",
        "minimum": 0,
        "description": "0 表示不限制。",
        "advanced": True,
    },
    "agent.subagents.force_background": {
        "title": "子代理强制后台",
        "type": "bool",
        "description": (
            "开启后所有 spawn_subagent 调用直接作为后台任务启动，不阻塞当前 "
            "Turn；要求 agent.subagents.tool_name 已写入 agent.background.allow。"
        ),
    },
    # -- agent.skills ---------------------------------------------------
    "agent.skills.enabled": {
        "title": "启用 Skills",
        "type": "bool",
        "description": "关闭后不扫描技能目录、不注册加载工具、不注入索引。",
    },
    "agent.skills.allow_project": {
        "title": "允许项目技能",
        "type": "bool",
        "description": "允许 <workspace>/.linteum/skills；同名时项目级覆盖用户级。",
    },
    "agent.skills.system_dirs": {
        "title": "用户技能目录",
        "type": "list",
        "item_type": "path",
        "description": "默认 linteum_home()/skills，遵循 LINTEUM_HOME。",
    },
    "agent.skills.project_dir": {
        "title": "项目技能目录",
        "description": "相对 workspace 的路径，默认 .linteum/skills。",
    },
    "agent.skills.extra_dirs": {
        "title": "额外技能目录",
        "type": "list",
        "item_type": "path",
        "advanced": True,
    },
    "agent.skills.max_index_bytes": {
        "title": "索引预算字节", "type": "int", "minimum": 512,
    },
    "agent.skills.max_result_bytes": {
        "title": "单次工具结果字节", "type": "int", "minimum": 1, "maximum": 7679,
    },
    "agent.skills.max_skill_bytes": {
        "title": "SKILL.md 上限字节", "type": "int", "minimum": 1,
    },
    "agent.skills.max_resource_bytes": {
        "title": "单资源上限字节", "type": "int", "minimum": 1,
    },
    "agent.skills.max_resources_per_skill": {
        "title": "单技能资源数", "type": "int", "minimum": 1,
    },
    "agent.skills.max_skills": {
        "title": "技能数量上限", "type": "int", "minimum": 1,
    },
    "agent.skills.max_catalog_bytes": {
        "title": "Catalog 内存预算字节", "type": "int", "minimum": 1,
    },
    # -- agent.budget ---------------------------------------------------
    "agent.budget.tokens": {"title": "Token 上限（0=不限）", "type": "int", "minimum": 0},
    "agent.budget.usd": {"title": "费用上限 USD（0=不限）", "type": "float", "minimum": 0},
    "agent.budget.wall_ms": {"title": "时长上限 ms（0=不限）", "type": "int", "minimum": 0},
    "agent.budget.rounds": {"title": "轮数上限（0=不限）", "type": "int", "minimum": 0},
    # -- agent.session --------------------------------------------------
    "agent.session.input_policy": {
        "title": "忙碌输入策略",
        "type": "enum",
        "enum": ("queue", "steer", "interrupt", "reject"),
        "description": (
            "agent 忙碌时收到新消息的处理方式。steer：立即发布，由 Agent "
            "在 Turn 边界注入；queue：等 idle 再释放。"
        ),
    },
    "agent.session.idle_ttl_ms": {
        "title": "空闲回收 ms",
        "type": "int",
        "minimum": 0,
    },
    # -- agent.modes ----------------------------------------------------
    "agent.modes.default": {
        "title": "默认模式",
        "description": "session.create 未指定 mode 时使用；模式来源仅 builtin/plugin。",
    },
    "agent.modes.max_mode_bytes": {
        "title": "单模式文件上限 bytes",
        "type": "int",
        "minimum": 512,
        "maximum": 1048576,
    },
    "agent.modes.max_modes": {
        "title": "插件模式上限",
        "type": "int",
        "minimum": 1,
        "maximum": 1024,
    },
    # -- agent.plugins --------------------------------------------------
    "agent.plugins.enabled": {
        "title": "启用插件",
        "type": "bool",
        "description": "关闭后不发现、不加载插件，也不添加插件 skills/modes 来源。",
    },
    "agent.plugins.dirs": {
        "title": "插件目录",
        "type": "list",
        "item_type": "path",
        "description": "容器目录；每个直接子目录可包含 plugin.yaml。",
    },
    "agent.plugins.allow": {
        "title": "允许的插件 id",
        "type": "list",
        "item_type": "str",
        "description": "显式白名单；为空表示不 import 任何插件代码。",
    },
    "agent.plugins.max_plugins": {
        "title": "插件上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.plugins.max_tools_per_plugin": {
        "title": "单插件工具上限",
        "type": "int",
        "minimum": 1,
    },
    "agent.plugins.max_manifest_bytes": {
        "title": "manifest 最大字节",
        "type": "int",
        "minimum": 1024,
        "maximum": 1048576,
    },
    "agent.plugins.load_timeout_ms": {
        "title": "加载超时 ms",
        "type": "int",
        "minimum": 1,
    },
    "agent.plugins.drain_grace_ms": {
        "title": "卸载 drain 宽限 ms",
        "type": "int",
        "minimum": 0,
    },
    "agent.plugins.unload_timeout_ms": {
        "title": "卸载清理超时 ms",
        "type": "int",
        "minimum": 1,
    },
    # -- gateway --------------------------------------------------------
    "gateway.transport": {
        "title": "传输方式",
        "type": "enum",
        "enum": ("auto", "inproc", "stdio", "websocket"),
    },
    "gateway.websocket.host": {
        "title": "监听地址",
        "description": "默认只监听 loopback。",
    },
    "gateway.websocket.port": {
        "title": "监听端口",
        "type": "int",
        "minimum": 1,
        "maximum": 65535,
    },
    "gateway.limits.client_queue_frames": {"title": "客户端队列帧数", "type": "int", "minimum": 1},
    "gateway.limits.client_queue_bytes": {"title": "客户端队列字节", "type": "int", "minimum": 1},
    "gateway.limits.max_command_bytes": {"title": "命令最大字节", "type": "int", "minimum": 1},
    "gateway.limits.max_frame_bytes": {"title": "帧最大字节", "type": "int", "minimum": 1},
    "gateway.delta.coalesce_window_ms": {"title": "增量合并窗口 ms", "type": "int", "minimum": 0},
    "gateway.history.page_size": {"title": "历史每页条数", "type": "int", "minimum": 1},
    "gateway.history.max_page_bytes": {"title": "历史每页字节", "type": "int", "minimum": 1},
    "gateway.backpressure.drop_ephemeral": {"title": "压力时丢弃增量", "type": "bool"},
    "gateway.backpressure.ephemeral_high_watermark": {
        "title": "增量丢弃水位",
        "type": "float",
        "minimum": 0,
        "maximum": 1,
    },
    "gateway.plugins.manage": {
        "title": "允许客户端管理插件",
        "type": "bool",
        "description": (
            "允许本地客户端通过 plugin.enable/plugin.disable 修改 "
            "agent.plugins.allow；重启网关后生效。默认关闭。"
        ),
    },
    "gateway.config.manage": {
        "title": "允许客户端修改配置",
        "type": "bool",
        "description": (
            "允许本地客户端通过 config.set/config.unset 修改配置；"
            "重启网关后生效。默认关闭。"
        ),
    },
    # -- storage --------------------------------------------------------
    "storage.state_db": {"title": "SQLite 路径", "type": "path"},
    "storage.artifacts": {"title": "Artifact 目录", "type": "path"},
    "storage.checkpoints.keep": {"title": "保留 checkpoint 数", "type": "int", "minimum": 0},
    "storage.checkpoints.every_n_events": {
        "title": "每 N 个事件快照",
        "type": "int",
        "minimum": 0,
    },
    # -- logging --------------------------------------------------------
    "logging.level": {
        "title": "日志级别",
        "type": "enum",
        "enum": ("debug", "info", "warning", "error"),
    },
    "logging.format": {
        "title": "日志格式",
        "type": "enum",
        "enum": ("text", "json"),
    },
    "logging.dir": {"title": "日志目录", "type": "path"},
    "logging.file": {"title": "日志文件名"},
    "logging.path": {"title": "日志完整路径", "type": "path", "nullable": True},
    "logging.include_content": {"title": "记录 payload 内容", "type": "bool"},
    "logging.log_deltas": {"title": "记录增量事件", "type": "bool", "advanced": True},
    "logging.max_bytes": {"title": "日志轮转字节", "type": "int", "minimum": 0},
    "logging.backups": {"title": "日志备份数", "type": "int", "minimum": 0},
    "logging.console": {"title": "同时输出到 stderr", "type": "bool"},
    "logging.max_field_bytes": {"title": "单字段截断字节", "type": "int", "minimum": 0},
    # -- ui -------------------------------------------------------------
    "ui.language": {"title": "界面语言"},
    "ui.theme": {
        "title": "主题",
        "type": "enum",
        "enum": ("auto", "light", "dark"),
    },
    "ui.show_reasoning": {"title": "显示 reasoning", "type": "bool"},
}

#: Keys that live only in the config file (design v0.4 §4.2).  They are parsed
#: by ``app_from_dict`` but deliberately get no ``FieldSpec``: no CLI/TUI form,
#: no ``LINTEUM_*`` env override and no ``${VAR}`` interpolation.
FILE_ONLY_KEYS: frozenset[str] = frozenset({
    "agent.plugins.config",
    "agent.plugins.secrets",
})

_RESTART_PREFIXES: tuple[str, ...] = (
    "storage.", "gateway.websocket.", "gateway.plugins.", "gateway.config.",
    "agent.plugins.",
)
_RESTART_KEYS = frozenset({
    "gateway.transport",
    # The bus (and its delta coalescer) is constructed when AgentHost starts.
    "gateway.delta.coalesce_window_ms",
})
_LIVE_PREFIXES: tuple[str, ...] = (
    "gateway.limits.",
    "gateway.delta.",
    "gateway.history.",
    "gateway.backpressure.",
    "ui.",
)
_LIVE_KEYS = frozenset({
    "agent.session.input_policy",
    "agent.session.idle_ttl_ms",
    "logging.level",
    "logging.console",
    "logging.include_content",
    "logging.log_deltas",
    "logging.max_field_bytes",
    "logging.dir",
    "logging.file",
    "logging.path",
    "logging.format",
    "logging.max_bytes",
    "logging.backups",
})


def apply_scope(key: str) -> str:
    """Return ``live`` / ``new_session`` / ``restart`` for a dotted key."""
    if key in _RESTART_KEYS or key.startswith(_RESTART_PREFIXES):
        return "restart"
    if key in _LIVE_KEYS or key.startswith(_LIVE_PREFIXES):
        return "live"
    return "new_session"


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """One editable leaf setting."""

    key: str
    type: str
    default: Any
    title: str
    description: str = ""
    enum: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    secret: bool = False
    advanced: bool = False
    apply_scope: str = "new_session"
    nullable: bool = False
    allow_custom: bool = False
    section: str = ""
    item_type: str = ""
    item_section: str = ""
    #: Field template for map/list-of-object leaves (``agent.profiles``).
    #: Keys are bare field names (``provider``, ``model``, ...).
    item_fields: tuple[dict, ...] = ()
    title_i18n: Mapping[str, str] = field(default_factory=dict)
    description_i18n: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "type": self.type,
            "default": self.default,
            "title": self.title,
            "description": self.description,
            "title_i18n": dict(self.title_i18n),
            "description_i18n": dict(self.description_i18n),
            "enum": list(self.enum),
            "minimum": self.minimum,
            "maximum": self.maximum,
            "secret": self.secret,
            "advanced": self.advanced,
            "apply_scope": self.apply_scope,
            "nullable": self.nullable,
            "allow_custom": self.allow_custom,
            "section": self.section,
            "item_type": self.item_type,
            "item_section": self.item_section,
            "item_fields": [dict(item) for item in self.item_fields],
        }


def _humanize(name: str) -> str:
    return name.replace("_", " ").replace("-", " ").strip().title()


def _infer_type(default: Any) -> str:
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if isinstance(default, str):
        return "str"
    if isinstance(default, (list, tuple)):
        return "list"
    return "str"


def _infer_item_type(default: Any) -> str:
    """Infer a scalar ``item_type`` for a list/tuple default."""
    if isinstance(default, (list, tuple)):
        for item in default:
            if isinstance(item, bool):
                return "bool"
            if isinstance(item, int):
                return "int"
            if isinstance(item, float):
                return "float"
            if isinstance(item, str):
                return "str"
    return "str"


def _walk(prefix: str, value: Any, out: list[tuple[str, Any]]) -> None:
    for f in fields(value):
        if f.name in ("extra", "version"):
            continue
        key = f"{prefix}.{f.name}" if prefix else f.name
        if key in FILE_ONLY_KEYS:
            continue
        child = getattr(value, f.name)
        if is_dataclass(child) and not isinstance(child, type):
            _walk(key, child, out)
        else:
            out.append((key, child))


_LLM_ITEM_FIELDS: tuple[FieldSpec, ...] | None = None


def _llm_item_fields() -> tuple[FieldSpec, ...]:
    """The ``LLMConfig`` field template embedded in profile/fallback specs."""
    global _LLM_ITEM_FIELDS
    if _LLM_ITEM_FIELDS is None:
        sample = LLMConfig(provider=DEFAULT_PROVIDER, model=DEFAULT_MODEL)
        built: list[FieldSpec] = []
        for f in fields(LLMConfig):
            base = LLM_FIELD_META.get(f.name, {})
            default = getattr(sample, f.name, None)
            built.append(FieldSpec(
                key=f.name,
                type=base.get("type") or _infer_type(default),
                default=default,
                title=base.get("title") or _humanize(f.name),
                description=base.get("description", ""),
                enum=tuple(base.get("enum", ())),
                minimum=base.get("minimum"),
                maximum=base.get("maximum"),
                secret=bool(base.get("secret", False)),
                advanced=bool(base.get("advanced", False)),
                apply_scope="new_session",
                nullable=bool(base.get("nullable", default is None)),
                allow_custom=bool(base.get("allow_custom", False)),
                section="agent.profiles",
            ))
        _LLM_ITEM_FIELDS = tuple(built)
    return _LLM_ITEM_FIELDS


_SECRET_FIELD_NAMES = frozenset({"api_key", "password", "secret", "token"})


def _jsonable(value: Any) -> Any:
    """Convert dataclasses/tuples to plain JSON values for schema defaults.

    Secret leaves inside composite values (``agent.profiles``) are masked: the
    schema response is not a reveal path.
    """
    if is_dataclass(value) and not isinstance(value, type):
        out = {}
        for f in fields(value):
            item = getattr(value, f.name)
            if f.name in _SECRET_FIELD_NAMES and item not in (None, ""):
                out[f.name] = "***"
            else:
                out[f.name] = _jsonable(item)
        return out
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name in _SECRET_FIELD_NAMES and item not in (None, ""):
                out[name] = "***"
            else:
                out[name] = _jsonable(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _make_spec(key: str, default: Any) -> FieldSpec:
    meta = FIELD_META.get(key, {})
    default = _jsonable(default)
    section = meta.get("section") or (key.rsplit(".", 1)[0] if "." in key else "")
    nullable = bool(meta.get("nullable", default is None))
    field_type = meta.get("type") or _infer_type(default)
    item_type = meta.get("item_type", "")
    if field_type == "list" and not item_type:
        item_type = _infer_item_type(default)
    i18n = FIELD_I18N.get(key, {})
    title_i18n = {
        locale: values["title"]
        for locale, values in i18n.items()
        if values.get("title")
    }
    description_i18n = {
        locale: values["description"]
        for locale, values in i18n.items()
        if values.get("description")
    }
    if not title_i18n.get("en"):
        # Humanized keys are a reasonable English fallback for fields that do
        # not have an explicit translation yet; ``title`` stays canonical.
        title_i18n["en"] = _humanize(key.rsplit(".", 1)[-1])
    return FieldSpec(
        key=key,
        type=field_type,
        default=default,
        title=meta.get("title") or _humanize(key.rsplit(".", 1)[-1]),
        description=meta.get("description", ""),
        enum=tuple(meta.get("enum", ())),
        minimum=meta.get("minimum"),
        maximum=meta.get("maximum"),
        secret=bool(meta.get("secret", False)),
        advanced=bool(meta.get("advanced", False)),
        apply_scope=apply_scope(key),
        nullable=nullable,
        allow_custom=bool(meta.get("allow_custom", False)),
        section=section,
        item_type=item_type,
        item_section=meta.get("item_section", ""),
        item_fields=(
            tuple(spec.to_dict() for spec in _llm_item_fields())
            if key in ("agent.profiles", "agent.fallbacks") else ()
        ),
        title_i18n=title_i18n,
        description_i18n=description_i18n,
    )


def field_specs(config: AppConfig | None = None) -> list[FieldSpec]:
    """Return every editable leaf field, in schema walk order."""
    config = config if config is not None else default_config()
    pairs: list[tuple[str, Any]] = []
    _walk("", config, pairs)
    return [_make_spec(key, default) for key, default in pairs]


def build_schema(config: AppConfig | None = None) -> dict:
    """Return the schema document intended for CLI/TUI/Web forms."""
    specs = field_specs(config)
    by_section: dict[str, list[FieldSpec]] = {}
    for spec in specs:
        by_section.setdefault(spec.section, []).append(spec)

    order = list(SECTION_ORDER) + sorted(
        key for key in by_section if key not in SECTION_ORDER
    )
    sections = []
    for key in order:
        items = by_section.get(key)
        if not items:
            continue
        sections.append({
            "key": key,
            "title": SECTION_TITLES.get(key, _humanize(key.replace(".", " "))),
            "title_i18n": dict(SECTION_TITLES_I18N.get(key, {})),
            "fields": [item.to_dict() for item in items],
        })
    return {"version": CONFIG_VERSION, "sections": sections}


def _dynamic_spec(key: str, config: AppConfig) -> FieldSpec | None:
    """Resolve ``agent.profiles.<name>.<field>`` / ``agent.fallbacks.<i>.<field>``."""
    for prefix in ("agent.profiles.", "agent.fallbacks."):
        if not key.startswith(prefix):
            continue
        parts = key[len(prefix):].split(".")
        if len(parts) == 1:
            if prefix == "agent.profiles.":
                return FieldSpec(
                    key=key, type="object", default={},
                    title=f"Profile {parts[0]}",
                    description="A named LLM profile.",
                    apply_scope="new_session", section="agent.profiles",
                    item_type="object", item_section="agent.profiles",
                    item_fields=tuple(
                        spec.to_dict() for spec in _llm_item_fields()
                    ),
                )
            if prefix == "agent.fallbacks." and parts[0].isdigit():
                return FieldSpec(
                    key=key, type="object", default={},
                    title=f"Fallback {parts[0]}",
                    description="An LLM fallback candidate.",
                    apply_scope="new_session", section="agent.profiles",
                    item_type="object", item_section="agent.profiles",
                    item_fields=tuple(
                        spec.to_dict() for spec in _llm_item_fields()
                    ),
                )
            return None
        name = ".".join(parts[1:])
        if name not in {f.name for f in fields(LLMConfig)}:
            return None
        base = LLM_FIELD_META.get(name, {})
        sample = LLMConfig(provider="openai", model="gpt-4o-mini")
        default = getattr(sample, name, None)
        return FieldSpec(
            key=key,
            type=base.get("type") or _infer_type(default),
            default=default,
            title=base.get("title") or _humanize(name),
            description=base.get("description", ""),
            enum=tuple(base.get("enum", ())),
            minimum=base.get("minimum"),
            maximum=base.get("maximum"),
            secret=bool(base.get("secret", False)),
            advanced=bool(base.get("advanced", False)),
            apply_scope="new_session",
            nullable=bool(base.get("nullable", default is None)),
            allow_custom=bool(base.get("allow_custom", False)),
            section="agent.profiles",
        )
    return None


def get_spec(key: str, config: AppConfig | None = None) -> FieldSpec:
    config = config if config is not None else default_config()
    if key == "agent.llm" or key.startswith("agent.llm."):
        # The v2 profiles layout removed agent.llm; point the CLI user at the
        # replacement instead of reporting a plain unknown key (the gateway
        # does the same).
        raise ConfigError(
            "agent.llm is no longer supported; use agent.profiles",
            key=key, code="E_CONFIG_LEGACY",
            hint="use agent.profiles.<name>.<field>",
        )
    for spec in field_specs(config):
        if spec.key == key:
            return spec
    dynamic = _dynamic_spec(key, config)
    if dynamic is not None:
        return dynamic
    raise ConfigError(f"unknown config key: {key}", key=key, code="E_CONFIG_UNKNOWN")


#: Upper bound for one list value (gateway and CLI share it).
MAX_LIST_ITEMS = 256

#: List item types the generic editor/protocol may replace wholesale.
WRITABLE_LIST_ITEM_TYPES = frozenset({"str", "path", "int", "float", "bool"})


def is_writable_spec(spec: FieldSpec) -> bool:
    """True when ``config.set/unset`` may write this field generically."""
    if spec.key == "agent.plugins.allow":
        return False
    if spec.type in ("map", "object"):
        return False
    if spec.type == "list":
        return spec.item_type in WRITABLE_LIST_ITEM_TYPES
    return True


def coerce_item(spec: FieldSpec, value: Any, index: int) -> Any:
    """Validate one item of a scalar list against ``spec.item_type``."""
    key = f"{spec.key}[{index}]"
    item_type = spec.item_type or "str"
    if item_type == "bool":
        if not isinstance(value, bool):
            raise ConfigError(f"{key} must be a boolean", key=key,
                              code="E_CONFIG_TYPE")
        return value
    if item_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{key} must be an integer", key=key,
                              code="E_CONFIG_TYPE")
        return value
    if item_type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{key} must be a number", key=key,
                              code="E_CONFIG_TYPE")
        return float(value)
    if item_type in ("str", "path"):
        if not isinstance(value, str):
            raise ConfigError(f"{key} must be a string", key=key,
                              code="E_CONFIG_TYPE")
        return value
    if item_type == "object":
        if not isinstance(value, dict):
            raise ConfigError(f"{key} must be a JSON object", key=key,
                              code="E_CONFIG_TYPE")
        return value
    return value


def coerce_value(spec: FieldSpec, value: Any) -> Any:
    """Coerce a CLI/env string into the field's declared type."""
    if value is None:
        if spec.nullable:
            return None
        raise ConfigError(f"{spec.key} must not be null", key=spec.key,
                          code="E_CONFIG_TYPE")

    base = spec.type
    if base == "enum":
        text = str(value)
        if spec.nullable and text.strip().lower() in ("", "none", "null"):
            return None
        if text not in spec.enum:
            if spec.allow_custom:
                return text
            raise ConfigError(
                f"{spec.key} must be one of {', '.join(spec.enum)}; got {text!r}",
                key=spec.key, code="E_CONFIG_ENUM",
            )
        return text
    if base in ("map", "list", "object"):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ConfigError(
                    f"{spec.key} must be valid JSON: {exc}",
                    key=spec.key, code="E_CONFIG_JSON",
                ) from exc
        if base in ("map", "object"):
            if not isinstance(value, dict):
                raise ConfigError(f"{spec.key} must be a JSON object",
                                  key=spec.key, code="E_CONFIG_TYPE")
            return value
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{spec.key} must be a JSON array",
                              key=spec.key, code="E_CONFIG_TYPE")
        if len(value) > MAX_LIST_ITEMS:
            raise ConfigError(
                f"{spec.key} accepts at most {MAX_LIST_ITEMS} items",
                key=spec.key, code="E_CONFIG_RANGE",
            )
        return [coerce_item(spec, item, index)
                for index, item in enumerate(value)]
    if base == "path":
        base = "str"
    if base == "secret":
        base = "str"

    kind = base
    if spec.nullable:
        kind = f"optional_{base}"
    result = _coerce(value, kind, spec.key)

    if spec.minimum is not None and result is not None and result < spec.minimum:
        raise ConfigError(f"{spec.key} must be >= {spec.minimum}", key=spec.key,
                          code="E_CONFIG_RANGE")
    if spec.maximum is not None and result is not None and result > spec.maximum:
        raise ConfigError(f"{spec.key} must be <= {spec.maximum}", key=spec.key,
                          code="E_CONFIG_RANGE")
    return result


__all__ = [
    "FIELD_I18N",
    "FIELD_META",
    "FILE_ONLY_KEYS",
    "SECTION_ORDER",
    "SECTION_TITLES",
    "MAX_LIST_ITEMS",
    "SECTION_TITLES_I18N",
    "FieldSpec",
    "WRITABLE_LIST_ITEM_TYPES",
    "apply_scope",
    "build_schema",
    "coerce_item",
    "coerce_value",
    "field_specs",
    "get_spec",
    "is_writable_spec",
]
