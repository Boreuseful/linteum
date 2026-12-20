# Linteum

Linteum 是一个用 Python 编写的事件驱动 AI Agent runtime。核心是建立于不可变
事件之上的纯 reducer：由 WAL 支撑的 bus 负责排序并持久化每个事实，LLM
provider 和工具作为叶子接入，从不触碰 reducer 的状态。项目提供两个命令：

- `linteum` — CLI：交互式与一次性对话、会话目录、配置管理，以及基于 stdio 或
  WebSocket 的 gateway。
- `linteum-tui` — 独立的 Rust 终端客户端，可连接该 gateway（或自行拉起一个
  私有 gateway）。

每个会话都有自己的 workspace、事件日志和带检查点的状态，因此对话可以在之后
恢复。

语言：[English](README.md)

## 环境要求

| 组件 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Linux | 当前测试目标；macOS 和 Windows 尚未测试。 |
| Python | 3.12+ | `uv` 可自动准备合适的解释器。 |
| uv | 任意较新版本 | 缺失时由 `install.sh` 自动安装。 |
| curl | 任意较新版本 | 仅在 `install.sh` 需要安装 uv 或 Rust 时使用。 |
| Rust | stable 工具链 | 仅用于 `linteum-tui`；`cargo` 缺失时由 `install.sh` 通过 rustup 安装。工具链配置见 `linteum-tui/rust-toolchain.toml`。 |
| websockets | `>=13` | 可选；`linteum serve --ws` 需要。用 `./install.sh --web` 安装。 |

## 安装

```bash
git clone https://github.com/Boreuseful/linteum.git linteum
cd linteum

./install.sh                 # 可编辑安装 + 编译并安装 linteum-tui
./install.sh --web           # 同时安装 websockets，供 `linteum serve --ws` 使用
./install.sh --no-tui        # 跳过 Rust 和 TUI
./install.sh --no-editable   # 安装当前源码的快照，而不是跟踪源码树
```

`install.sh` 会在缺失时安装 `uv` 和 Rust，将 Python 项目安装为 uv tool，使用
`cargo build --release` 编译 TUI，并把两个命令放入 uv tool 的 bin 目录。该目录
也会被加入你的 shell 配置。

验证安装：

```bash
linteum --version
linteum-tui --version
```

如果当前 shell 中仍找不到命令，请打开新 shell 或重新加载 shell 配置文件。

## 快速开始

```bash
linteum setup                              # 交互式选择 provider/model/API key
linteum chat -w /path/to/project           # 交互式 REPL
linteum chat -w /path/to/project -m "总结 README.md"   # 一次性对话
linteum sessions                           # 列出已保存的会话
```

终端客户端：

```bash
linteum-tui --spawn                        # 启动私有的 stdio gateway（默认）
linteum-tui --connect ws://127.0.0.1:8765/ # 连接已运行的 gateway
```

默认的 `--spawn` 模式会拉起 `linteum serve --stdio` 子进程，只需要 Python CLI。
`--connect` 模式需要一个 WebSocket gateway：

```bash
./install.sh --web                         # 一次性安装 websockets
linteum serve --ws                         # ws://127.0.0.1:8765
```

运行 `linteum-tui --help` 查看客户端完整选项。

`--spawn` 模式下会话列表会按当前目录过滤，其他 workspace 的会话不会显示。
在 picker 中按 `a` 可列出全部 workspace，或使用 `--session <ID>` 直接连接。
`--continue` 尚未实现。参数、键位和细节详见
[`linteum-tui/README_zh_CN.md`](linteum-tui/README_zh_CN.md)。

## 配置

半永久配置默认位于 `~/.linteum/config.yaml`。`LINTEUM_HOME` 会移动整个状态目录
（`config.yaml`、`state.db`、`artifacts/`、`logs/`）；`LINTEUM_CONFIG` 只覆盖
配置文件路径。运行 `linteum config path` 可打印实际生效的位置。

`linteum setup` 或 `linteum config init` 会写入带注释的模板。文件保存 provider
凭据、模型 profile、context/工具策略、gateway 限制、存储路径、日志和 UI 偏好。
会话的 `workspace` **不**在这里配置——它按每次对话提供（`-w` /
`session.create`）。

常用字段示例（未列出的字段使用默认值；完整模板请运行
`linteum config init`）：

```yaml
version: 2

agent:
  # 指向下面某个 profile；未显式选择 profile 的会话跟随它。
  default_profile: default

  # 所有 LLM 配置都在这里；`default` 只是普通名字。
  profiles:
    default:
      provider: openai            # openai | openai_compatible | anthropic | deepseek | moonshot | qwen | zhipu | siliconflow
      model: gpt-4o-mini
      openai_mode: responses      # responses | chat_completions；null = provider 默认
      api_key: ${OPENAI_API_KEY}  # ${ENV_VAR} 引用，或字面量 key（文件会被设为 0600）
      base_url: null              # openai_compatible 和自定义端点必须填写
      timeout: 60.0
      temperature: 0.7
      max_tokens: 4096
      context_window: 0           # 模型上下文窗口 tokens；0 = 未知
      top_p: null
      reasoning_effort: null      # 例如 low | medium | high
      thinking: null              # provider 专用开关
    fast:
      provider: deepseek
      model: deepseek-chat
      api_key: ${DEEPSEEK_API_KEY}
    claude:
      provider: anthropic
      model: claude-sonnet-5-5
      api_key: ${ANTHROPIC_API_KEY}

  # 选中的 profile 失败后按顺序尝试。
  fallbacks:
    - provider: openai
      model: gpt-4o-mini
      api_key: ${OPENAI_API_KEY}

  context:
    policy: passthrough           # passthrough | compacting
    max_tokens: 120000            # 显式输入预算；0 = 不设置
    compact_to_tokens: 80000      # 压缩后目标；0 = 触发阈值的 70%
    keep_last_messages: 8
    max_summary_tokens: 4000      # >= 1 且小于压缩目标
    window_tokens: 0              # 0 = 使用 profile context_window / 宿主解析
    trigger_ratio: 0.8            # 达到窗口该比例时请求压缩
    output_reserve_tokens: 0      # 0 = profile max_tokens + 1024
    safety_margin_tokens: 8000    # 硬上限下方保留的安全余量
    tool_output_max_tokens: 0     # 0 = 关闭削减；否则 >= 256
    tail_budget_tokens: 0         # 0 = (window - output reserve) 的 16%
    summary_input_ratio: 0.7      # 摘要调用输入 / 摘要模型窗口
    chunk_input_ratio: 0.6        # 单个分块输入 / 摘要模型窗口
    max_summary_chunks: 16
    allow_fallback: true          # 摘要失败时允许确定性兜底
    summary_profile: ""           # 空 = 使用确定性摘要器

  instructions:
    enabled: true                 # 激活会话时加载 AGENTS.md / CLAUDE.md 基线
    max_bytes: 65536              # 单链字节预算；默认及上限 64 KiB
    max_source_bytes: 1048576     # 单个源文件上限；超出则跳过
    project_root_markers: [.git]  # 最近的包含该标记的祖先目录即项目根
    instruction_file_candidates: [AGENTS.md, CLAUDE.md]
    local_instruction_file_candidates: [AGENTS.local.md, CLAUDE.local.md]

  tools:
    approval: ask                 # ask | allow | deny
    auto_approve: []              # approval=ask 时免审批的工具名
    bash_timeout: 30.0

  skills:
    enabled: true
    project_dir: .linteum/skills  # 相对于会话 workspace

  subagents:
    enabled: false                # 需显式开启；开启后根会话才看到 tool_name
    tool_name: spawn_subagent     # 保留名，不会注册进子会话的工具表
    max_depth: 1                  # 子会话不能再派生 subagent
    max_concurrent_per_session: 4
    max_queued_per_session: 32
    default_timeout_ms: 1800000   # 30 分钟
    max_timeout_ms: 3600000       # 60 分钟；超出的请求会被截断
    cancel_grace_ms: 5000
    max_prompt_bytes: 16384       # spawn 提示词的 UTF-8 总字节数
    max_summary_bytes: 7168       # 返回父会话的摘要上限
    progress_interval_ms: 1000
    default_tools: []             # 为空 = 父会话全部工具（tool_name 除外）
    allowed_tools: []             # 为空 = 以父会话当前工具表为准
    default_model_profile: default
    allowed_model_profiles: []    # 为空 = 只允许 default_model_profile
    approval_policy: allow        # allow | deny | inherit（继承 agent.tools.approval）
    inherit_skills: true
    max_tokens: 0                 # 每个子会话的预算；0 = 不限制
    max_usd: 0.0
    max_rounds: 0
    max_wall_ms: 0

  budget:                         # 0 = 不限制
    tokens: 0
    usd: 0.0
    wall_ms: 0
    rounds: 0

  session:
    input_policy: queue           # queue | interrupt | reject
    idle_ttl_ms: 1800000

gateway:
  transport: auto                 # auto | inproc | stdio | websocket
  websocket:
    host: 127.0.0.1               # 非回环地址需要 --allow-remote
    port: 8765

storage:
  state_db: ~/.linteum/state.db
  artifacts: ~/.linteum/artifacts
  checkpoints:
    keep: 3
    every_n_events: 500

logging:
  dir: ~/.linteum/logs
  file: run.log
  level: info                     # debug | info | warning | error
  format: text                    # text | json
  include_content: false          # 写入完整 payload（默认只记录元数据）
  console: false

ui:
  language: zh-CN
  theme: auto                     # auto | light | dark
  show_reasoning: true
```

`agent.tools.auto_approve` 列出 `agent.tools.approval: ask` 时无需人工审批的
工具（例如 `[write_file, edit_file]`）；`deny` 仍会拒绝这些工具。

Subagent 默认关闭。设置 `agent.subagents.enabled: true` 后，根会话的工具表会
加入保留的 `spawn_subagent`；每次派生在独立的子会话中运行，只把一份有界摘要
交回父会话。模型只能收窄 `tools`、`model_profile` 和 `timeout_ms`：
`allowed_tools` 为空时取父会话当前工具表，`allowed_model_profiles` 为空时只允许
`default_model_profile`。子会话不能再派生，默认不出现在 `session.list` 中
（需 `include_subagents=true`），并与根会话共用租约。

### 上下文压缩

`agent.context.policy: passthrough`（默认）关闭压缩，`/compact` 会被拒绝。
`policy: compacting` 时，context builder 会按两个 token 上限检查每次请求：

- `trigger_tokens` 取 `int(window_tokens * trigger_ratio)`、
  `window_tokens - output_reserve_tokens - safety_margin_tokens` 以及显式
  `max_tokens`（大于 0 时）中的最小值。
- `hard_limit_tokens` 取 `window_tokens - output_reserve_tokens` 与显式
  `max_tokens`（大于 0 时）中的较小值。

模型窗口依次从 `agent.context.window_tokens`、默认 profile 的
`context_window`、宿主 resolver 解析。窗口未知时，`max_tokens` 是唯一上限；
`policy: compacting` 要求解析出窗口或 `max_tokens > 0`。窗口已知时，
`output_reserve_tokens: 0` 会解析为 profile 的 `max_tokens + 1024`。
`compact_to_tokens` 必须小于触发阈值，`0` 表示取其 70%；
`max_summary_tokens` 必须至少为 1 且小于压缩目标。

`tool_output_max_tokens` 用于对最大的超预算工具输出执行确定性的头尾裁剪
（每个周期尝试一次）；`0` 关闭，非零时必须不小于 256。被裁掉的文本会替换为
标记，原文仍保留在会话历史中。`keep_last_messages` 保护最近的消息尾部；
`tail_budget_tokens` 是选择压缩范围时偏好的尾部 token 预算（`0` 表示在窗口
已知时取 `window_tokens - output_reserve_tokens` 的 16%）。

摘要生成默认使用确定性摘要器。把 `summary_profile` 设为 `agent.profiles` 中的
某个名字后，摘要调用会使用该 profile 的 provider/model，并要求解析出正数窗口
（`agent.context.window_tokens` 或该摘要 profile 的 `context_window`）；未知
profile 会作为配置错误拒绝。`summary_input_ratio` 把单次摘要调用的输入限制为
摘要模型窗口的该比例；需要拆分范围时，`chunk_input_ratio` 限制每个分块的输入
比例，`max_summary_chunks` 限制最大分块数。`allow_fallback: true`（默认）时，
主摘要器失败会回退到确定性摘要器；设为 `false` 则直接报告压缩失败。

客户端提供 `/compact`（立即压缩）、`/compactions`（查看压缩历史与摘要）和
`/compactions undo [request_id]`（删除最新压缩记录）；撤销不会恢复已裁剪的
工具输出，也不会改写已经生成的回复。

### 工作区指令

`agent.instructions` 默认开启。会话（包括子代理会话）激活时，宿主会读取
`AGENTS.md` / `CLAUDE.md` 指令，并以带来源标记的 user 消息注入对话。来源包括：

- 用户全局：`~/.linteum/AGENTS.md` 和 `~/.agents/AGENTS.md`（可用
  `LINTEUM_HOME`、`LINTEUM_AGENTS_HOME` 覆盖根目录）；
- 项目链：从最近的包含 `project_root_markers`（默认 `.git`）的祖先目录一直到
  会话工作区，逐层读取 `instruction_file_candidates`（`AGENTS.md`、`CLAUDE.md`）
  以及 `local_instruction_file_candidates`（`AGENTS.local.md`、
  `CLAUDE.local.md`）。

工作区根目录的指令归属基线批次；子目录指令单独成批，只有在成功的 `read_file`、
`write_file` 或 `edit_file` 触达该目录（或该作用域已经生效）时才会加载，并单独
计算预算。

`max_bytes` 是每条链、每个批次的字节预算，默认值和硬上限都是 64 KiB
（`0 < max_bytes <= 65536`）。批次装不下时会按单条消息上限拆成多条连续消息，
不会直接截断；链预算本身超出时，先省略或截断较宽泛的指令并给出提示，以保留更
具体的指令。单个源文件超过 `max_source_bytes`（默认 1 MiB）会被跳过。候选文件名
和项目根标记必须是纯名称，不能包含路径分隔符。

文件工具成功调用后会根据触达目录重新核对指令并发布替换或移除通知；候选组读取
失败按整体跳过处理，警告不会导致工具失败。回放从不读取工作区文件；实时激活会
核对磁盘状态，与当前可见指令不一致时可能发布替换基线或移除通知。

### 能力插件

插件是 `agent.plugins.dirs`（默认 `~/.linteum/plugins`）下包含 `plugin.yaml`
的目录，可提供工具（`capabilities.tools` + Python `entry`）、技能目录
（`capabilities.skills`）和模式文件（`capabilities.modes`）。只有列入
`agent.plugins.allow` 的插件才会被 import：

```yaml
agent:
  plugins:
    dirs: ["~/.linteum/plugins"]
    allow: ["acme.search"]
```

```bash
linteum plugin list                 # 只发现/校验，不 import 代码
linteum plugin show acme.search
linteum plugin validate ~/.linteum/plugins/acme-search
linteum plugin enable acme.search   # 持久写入 agent.plugins.allow（重启后加载）
linteum plugin disable acme.search
```

`plugin enable/disable` 只重写 `agent.plugins.allow`，不 import 插件代码，
下次宿主启动才生效。CLI 始终允许（本地用户拥有配置文件）。网关只有在
`gateway.plugins.manage: true`（默认 `false`，需重启）时才向客户端开放同名
命令；在 `linteum-tui` 中打开 `/plugins`，选中行后按 `Ctrl+E` / `Ctrl+D`，
再按 `y` 确认。若 allow 列表来自环境变量覆盖，命令会被拒绝，因为写文件不会
改变生效值。

> **信任边界：** 进程内插件工具拥有宿主权限，只应启用与宿主同等可信的插件。
> 仅提供 skills/modes 的插件不执行代码。

插件加载对新会话或 `session.mode.set` 后的工具表生效，不会静默修改已开会话；
卸载会先停止新调用、等待在飞调用（`agent.plugins.drain_grace_ms`）再撤销工具。

#### 配置与密钥

每个插件的配置放在 `agent.plugins.config.<id>`（只来自配置文件，这两组映射
没有环境变量覆盖），值必须是普通 JSON，并以只读快照传给 `setup`。
`agent.plugins.secrets.<id>.<NAME>` 中的每个密钥名都必须使用 `env:VAR` 引用：

```yaml
agent:
  plugins:
    config:
      acme.search:
        region: eu-west
    secrets:
      acme.search:
        API_KEY: env:ACME_API_KEY   # 唯一支持的密钥来源
```

配置值在 import 插件代码之前按清单的 `config_schema` 校验；缺少必填键或类型
不符会以 `E_PLUGIN_CONFIG` 使加载失败。密钥值从不写入配置文件：清单
`needs_secrets` 中的每个名字都必须映射到 `env:VAR`，宿主在加载时读取环境变量。
`plugin.list` / `plugin show`（含 `--json`）只显示每个配置键的来源（`default`
或 `file`）和声明的密钥名，绝不显示配置值或密钥值。

#### 运行时管理

当 `gateway.plugins.manage: true` 时，本地传输（内嵌 inproc、stdio 或回环
WebSocket）上的客户端可以修改运行中的插件集合：

- `plugin.set_allowed`（`ids`、`mode`）持久化 `agent.plugins.allow`。默认
  `mode: deferred` 只重写文件并返回 `restart_required`；显式 `mode: apply`
  还会立即加载/卸载运行中的集合。
- `plugin.load` / `plugin.unload` / `plugin.reload` 针对单个插件 id 操作当前
  运行集合。卸载会等待在飞调用结束并撤销工具，但不修改已持久化的 allow 列表。

该接口同时要求 manage 开关和本地传输；远端客户端仍只能只读 `plugin.list`。
运行时 apply 失败会按插件报告，且不会回滚已经持久化的 allow 列表。CLI 的
`plugin enable/disable` 仍离线且只在重启后生效：它们只重写
`agent.plugins.allow`，从不 import 或热加载插件代码，下次宿主启动才生效。
CLI 没有运行时 load/unload 命令。

本地回环 WebSocket 上的 JSON 客户端可以在不重启网关的情况下应用已保存的
allow 列表：`plugin.list` 返回一个追加的 `allow` 字段（文件级
`agent.plugins.allow`，保持顺序并保留未知 id；配置文件不可读时省略），把它
原样提交给 `plugin.set_allowed(ids=<allow>, mode="apply")` 即可让运行中的
插件集合与配置一致。TUI 在 attach 模式下、网关声明 `plugins.runtime` 且
`manage: true` 且至少一行存在已保存变更（`restart_required`）时，用
`/plugins` 面板里的 `Ctrl+A` 暴露同样的流程。apply 提交的是最近一次
`plugin.list` 的 `allow` 快照——外部（或其他客户端）改过
`agent.plugins.allow` 后，请先在面板里按 `Ctrl+R` 刷新。apply 不重启网关：
已开会话在下一次 `session.mode.set` 或新会话时才看到工具变更，否则需要
外部重启（spawn 模式仍用 `Ctrl+T`）。远端（非回环）WebSocket 连接会被本地
传输门拒绝。

#### 钩子、订阅与限制

除工具/技能/模式外，清单还可以观察运行过程并发布自己的事件。钩子和订阅都是
只读的；声明其中任何一项都需要 `entry`：

```yaml
capabilities:
  hooks: [before_llm_request, after_llm_completed]
subscribes: [llm.completed, tool.call.completed]
publishes: [plugin.acme.search.*]
limits:
  max_events_per_sec: 100
  max_handler_ms: 2000
  max_concurrency: 4
  max_output_bytes: 65536
  max_consecutive_failures: 5
ordering:
  priority: 100
  fail_mode: closed
```

- `capabilities.hooks` 只接受 `before_llm_request` 和 `after_llm_completed`。
  钩子只用于观察：它们不会成为 bus 订阅者，也不会进入 `AgentState`。
- 顶层 `subscribes` 只接受精确事件类型——`llm.completed`、`llm.failed`、
  `tool.call.completed`、`tool.call.failed`、`agent.completed`、
  `agent.failed`——不支持通配符。
- 顶层 `publishes` 必须位于插件自己的命名空间内：`plugin.<own-id>.*` 或
  `plugin.<own-id>.<segment>`（单个小写段）。
- `limits` 的范围含端点，括号内为默认值：`max_events_per_sec` 1..10000
  （100）、`max_handler_ms` 1..60000（2000）、`max_concurrency` 1..64（4）、
  `max_output_bytes` 1024..262144（65536）、`max_consecutive_failures`
  1..100（5）。超过速率限制或输出上限的工作会被丢弃（shed，只记日志、不再
  分发）；处理器连续失败会隔离（quarantine）插件。
- `ordering`：`priority` 范围 -1000..1000（默认 100），按
  `(priority, plugin_id, 注册序号)` 决定钩子处理器的顺序；`fail_mode` 为
  `closed`（默认：失败会停止后续处理器）或 `open`（继续执行）。

每个块都是严格的白名单：未知键会被拒绝；`limits`/`ordering` 内部的显式
`null` 会被拒绝，而整个块为 `null` 表示“未配置”。插件在进程内运行，与宿主
同等可信。

其他配置段与限制（`agent.skills` 的各项上限、`gateway.limits`、
`gateway.delta`、`gateway.history`、`gateway.backpressure`、
`storage.checkpoints`、`logging` 轮转）会在生成的模板中说明。

内置 provider：`openai`、`openai_compatible`、`anthropic`、`deepseek`、
`moonshot`、`qwen`、`zhipu`、`siliconflow`。每个 provider 都有默认端点和
API key 环境变量（`OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、
`DEEPSEEK_API_KEY`、`MOONSHOT_API_KEY`、`DASHSCOPE_API_KEY`、
`ZHIPU_API_KEY`、`SILICONFLOW_API_KEY`）；`openai_compatible` 和未知
provider 必须提供 `base_url`。provider 名表示协议类型，而不是单一服务：
profile 与 fallback 可以共享同一 provider，但使用不同的端点、凭据和请求
参数，因为每个 profile/fallback 都有独立的 adapter。

### 升级到 config v2

版本 2 让 `agent.profiles` 成为唯一的 LLM 配置入口：

- 版本 1 的文件在**内存中**自动迁移——在某个配置命令（或 Web/TUI 设置页）
  保存之前不会写盘。下一次写入会把文件升级为 `version: 2`，并保留一份与
  上一版逐字节相同的备份 `config.yaml.bak.<timestamp>`。
- v1 的 `agent.llm` 块映射为 `agent.profiles.default`，
  `agent.default_profile` 继续指向它。没有 `agent.llm` 的 v1 文件也会得到
  内置的 `default` profile，因此命名 profile 和 subagent 引用依然有效。
- 仍包含 `agent.llm` 的版本 2 文件会被拒绝并报 `E_CONFIG_LEGACY`：请把该块
  移到 `agent.profiles.<name>`，并让 `agent.default_profile` 指向它。
- 回滚：旧版本代码无法读取版本 2 的文件。降级前请恢复最近的
  `config.yaml.bak.<timestamp>`（未改动的版本 1 文件），然后重启。升级后的
  配置修改会丢失；若会话固定了备份中不存在的 profile，需先重新创建该 profile
  才能恢复会话。
- 客户端应与网关一起升级。仍依赖 v1 `agent.llm` schema 的客户端无法显示新的
  profile 列表；旧客户端也会忽略 `session.profile` feature、
  `session.profile.set` 命令和 snapshot 的 `profile` 字段。

常用配置命令：

```bash
linteum config path
linteum config list --show-origin --section agent
linteum config get agent.profiles.default.model
linteum config set agent.profiles.default.model gpt-4o-mini
linteum config set agent.profiles.default.api_key '${OPENAI_API_KEY}'
linteum config set agent.profiles '{"fast":{"provider":"deepseek","model":"deepseek-chat"}}'
linteum config edit               # 用 $VISUAL/$EDITOR 编辑，保存时校验
linteum config validate --effective
```

## 卸载

```bash
./uninstall.sh            # 移除 linteum 和 linteum-tui，保留 ~/.linteum
./uninstall.sh --purge    # 同时删除 ~/.linteum（配置、状态、artifact）
```

通过 rustup 安装的 Rust，以及 `install.sh` 添加的 shell PATH 配置会保留。
