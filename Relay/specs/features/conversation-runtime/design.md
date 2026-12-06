---
feature_name: "conversation-runtime"
version: "0.1.5"
created: "2026-04-25T11:45:00+0800"
modified: "2026-12-03T09:14:00+0800"
changelog:
  - "v0.1.5: §3.5.1 Agent 请求的压缩完成后，Relay 追加一个可见的续做回合"
  - "v0.1.4: §3.5.1 换会话提醒要压缩达阈值且已提交占用过 30 万"
  - "v0.1.3: §3.5.1 Agent 请求压缩（request_compact）：只在 CC print 进程注册与兑现，围栏与丢弃规则"
  - "v0.1.2: §3.5.1 CC print 占用过 30 万的提示行；删去 Relay 读 result.context_window 自发 /compact 的路径"
  - "v0.1.1: 150-spec-sync — relayEvents 新增 tool-files 事件转发（Pool adapter → manager emitter）；ConversationRuntimeAdapter.on 新增 tool-files 重载"
  - "v0.1.0: §3.5 上下文软告警、model-context 模块、ContextSoftWarningEvent 字段"
upstream_dependency:
  - "specs/project-specs/project-architecture.md"
  - "specs/project-specs/project-standards.md"
  - "specs/features/conversation-runtime/requirements.md"
  - "specs/features/runtime-fallback/design.md"
tags: ["relay", "telegram", "runtime", "conversation", "codex", "design"]
---

# conversation-runtime - Design

> 设计概述：基于 Relay 现有 Node.js + TypeScript + `child_process.spawn` 架构，在 TG 在线对话层引入 conversation runtime contract；CC 保持默认实现，Codex 以每 turn 子进程 + `thread_id` resume 实现可选运行时。

## 1. 技术栈

基于 `specs/project-specs/project-architecture.md` 定义的技术栈：

- 运行时：Node.js ≥ 18
- 语言：TypeScript 5.x strict mode
- 进程执行：`child_process.spawn`
- Telegram：grammy long polling
- 状态存储：现有 JSON state manager
- 测试：vitest

本功能不新增生产依赖。Codex runtime 通过本机 `codex` CLI 调用；CC runtime 继续通过 `claude` CLI 和 PTY bridge 调用。

## 2. 架构设计

### 2.1 当前问题

当前 Telegram 主链路为：

```mermaid
flowchart LR
  TG[Telegram message] --> TelegramTs[channels/telegram.ts]
  TelegramTs --> Pool[pool.ts]
  Pool --> CCPrint[claude -p stream-json]
  Pool --> CCPTY[claude --bare via PTY bridge + explicit settings]
  CCPrint --> Pool
  CCPTY --> Pool
  Pool --> TelegramTs
  TelegramTs --> TGReply[Telegram reply]
```

`pool.ts` 同时承担：

- CC spawn/resume/kill
- CC print/interactive 协议
- busy/idle/dead 状态机
- pending queue
- in-flight replay
- rate-limit/token fallback
- session jsonl repair
- TG 事件发射

因此不能把 Codex 直接加成 `ccMode` 的第三个分支。Codex CLI 是每 turn `exec/resume` 模型，不是长驻 stdin/stdout 进程。

### 2.2 目标架构

```mermaid
flowchart LR
  TG[Telegram message] --> Channel[channels/telegram.ts]
  Channel --> Manager[ConversationRuntimeManager]
  Manager --> CCRuntime[ClaudeCodeConversationRuntime]
  Manager --> CodexRuntime[CodexConversationRuntime]
  CCRuntime --> ClaudeCLI[claude CLI / PTY bridge]
  CodexRuntime --> CodexCLI[codex exec / exec resume]
  ClaudeCLI --> CCRuntime
  CodexCLI --> CodexRuntime
  CCRuntime --> Manager
  CodexRuntime --> Manager
  Manager --> Channel
  Channel --> Reply[Telegram reply]
```

### 2.3 模块职责

- `channels/telegram.ts`
  - 保持渠道适配职责：认证、下载 TG 文件、调用 runtime manager、转发 assistant/result/error。
  - 不判断 `claude` 或 `codex` 命令参数。
  - 暴露受控 `/runtime` 命令：无参数时显示配置 runtime 与 active session runtime；参数仅接受 `cc`/`codex`，设置时调用命令层持久化并清理当前 active session。
  - 不拦截 CC 可处理的恢复类 slash command；`/compact` 必须透传到 conversation runtime。
  - 当会话已被标记为 context-full/recovery-required 时，普通会话可由 `/new` 开启新 session 并从旧日志接续；活动 WI 仍由 SCL 绑定守卫拒绝直接换会话。历史 `/wrap` 不再是前置。
  - Telegram 入口负责给出恢复提示；真正的 WI 换会话权限由 `handleNew` 的 SCL 绑定守卫裁决。Relay Codex runtime 使用 `codex exec`，不能依赖 Codex TUI hooks。
- `conversation-runtime.ts`（新模块）
  - 定义 `ConversationRuntimeId`、`ConversationRuntimeAdapter`、统一事件类型。
  - 提供 runtime manager，按 agent config 选择 adapter。
  - 在汇总 CC `response(result)` 时评估 **上下文软告警**（仅限 `adapter.id === 'cc'`）：读取用量 → 解析模型 id → `model-context.resolveContextWindowLimit` → 与 `RELAY_CONTEXT_SOFT_WARN` 比较 → `emit('context-soft-warning', …)`；去重键 `tenantId:sessionId:limit`。
- `model-context.ts`
  - `extractResultModelId`、`resolveConfiguredCcModelEnv`、`resolveContextWindowLimit`、`readDefaultContextLimit`；内置前缀表 + `RELAY_MODEL_CONTEXT_LIMITS` JSON 覆盖。
  - `pool.ts` 中 `--model` 选用的 `RELAY_CLAUDE_MODEL` / `CLAUDE_CODE_MODEL` 与本模块 `resolveConfiguredCcModelEnv()` 对齐，避免告警与 spawn 模型不一致。
- `channels/telegram.ts` / `channels/feishu.ts`
  - 订阅 `onContextSoftWarning`，向用户发送中文提示；百分比使用 `formatContextSoftWarningPercent(ratio)`（不封顶）。
- `cc-conversation-runtime.ts` 或兼容 façade
  - P0 可先包装现有 `pool.ts` CC 行为，做到对 TG 表面无行为变化。
  - 后续再把 `pool.ts` 内部拆成独立 CC adapter。
  - CC interactive 保留 PTY bridge 与 `--bare` 稳定性，但必须显式传入 Claude settings source，避免 TG session 丢失用户/项目/local 配置层。
  - CC interactive slash command 不依赖普通 user jsonl echo 判定接收；所有 `/command` 进入后立即 accepted，避免 slash command 因不写普通 user record 被 accept timeout/replay 卡死。
  - `/compact` 这类可能无 assistant 输出的恢复命令走有限 settle 生命周期；历史 `/wrap` 入口仍按长任务 slash command 等待真实 assistant/end_turn 或 busy timeout，不再参与新 UAT 门。
  - 已爆窗 session 不依赖旧 runtime 自我总结；`recoveryRequiredAt` 只记录恢复事实，旧 session/jsonl 由新 session 或外部 agent 后续读取总结。
- `codex-conversation-runtime.ts`（新模块）
  - 每个 turn spawn Codex CLI。
  - 管理 `poolKey -> threadId` 映射。
  - 解析 Codex JSONL stdout，输出统一 assistant/result/error 事件。
- `types.ts`
  - 扩展 `AgentConfig.runtime?: ConversationRuntimeId`。
  - 扩展 `AgentConfig.conversationRuntimePreference?: ConversationRuntimeId[]`，仅用于 TG conversation fallback，不复用 scheduler batch `runtimePreference`。
  - 保留 `sessionId`，Codex 下可作为初始 logical session key；真实 Codex thread id 写入 state。
- `router.ts`
  - 提供当前用户当前 Agent 的 runtime 持久化更新；只写 `runtime` 字段，不改 token/chatId/workspace/sessionId。
- `state.ts`
  - 扩展 persisted session 字段，支持 runtime 与 `threadId`。

## 3. 接口定义

### 3.1 类型定义

```ts
export type ConversationRuntimeId = 'cc' | 'codex';

export type ConversationProcessState = 'starting' | 'ready' | 'busy' | 'idle' | 'dead';

export interface ConversationSpawnConfig {
  tenantId: string;
  runtime?: ConversationRuntimeId;
  conversationRuntimePreference?: ConversationRuntimeId[];
  workspace: string;
  sessionId: string;
  codexThreadId?: string;
  maxTurns?: number;
  allowedTools?: string[];
  resume?: boolean;
}

export interface ConversationMessage {
  type: 'human';
  content: string | unknown[];
  attachments?: ConversationAttachment[];
}

export interface ConversationAttachment {
  kind: 'image';
  path: string;
  mediaType?: string;
  cleanup?: boolean;
}

export interface ConversationProcess {
  tenantId: string;
  runtime: ConversationRuntimeId;
  state: ConversationProcessState;
  sessionId: string;
  codexThreadId?: string;
  lastActivity: number;
  spawnedAt: number;
  restartCount: number;
  restartWindowStart: number;
}
```

### 3.2 Adapter contract

```ts
export interface ConversationRuntimeAdapter {
  readonly id: ConversationRuntimeId;
  spawn(config: ConversationSpawnConfig): Promise<ConversationProcess>;
  send(tenantId: string, message: ConversationMessage): Promise<void>;
  kill(tenantId: string): Promise<void>;
  get(tenantId: string): ConversationProcess | undefined;
  getAll(): ConversationProcess[];
  dispose(): void;
  emitShutdown(): void;
  on(event: 'turn-accepted', handler: (tenantId: string) => void): void;
  on(event: 'response', handler: (tenantId: string, msg: StreamJsonMessage) => void): void;
  on(event: 'exit', handler: (tenantId: string, code: number | null) => void): void;
  on(event: 'error', handler: (tenantId: string, error: Error) => void): void;
  on(event: 'turn-warning', handler: (tenantId: string, currentTurn: number, maxTurns: number) => void): void;
  on(event: 'session-end', handler: (tenantId: string, reason: SessionEndReason) => void): void;
  on(event: 'crash-retry', handler: (tenantId: string) => void): void;
}
```

P0 兼容策略：`ConversationRuntimeAdapter` 事件签名与现有 `Pool` 接口保持同构，使 `telegram.ts` 可以最小改动接入。

### 3.3 Runtime manager

```ts
export interface ConversationRuntimeManager extends ConversationRuntimeAdapter {
  register(adapter: ConversationRuntimeAdapter): void;
  resolveRuntime(config: AgentConfig): ConversationRuntimeId;
  resolveRuntimePreference(config: AgentConfig): ConversationRuntimeId[];
  onRuntimeFallback(handler: (event: ConversationRuntimeFallbackEvent) => void): void;
  onContextSoftWarning(handler: (event: ContextSoftWarningEvent) => void): void;
}
```

行为：

1. `spawn(config)` 缺省按 `config.runtime ?? 'cc'` 分派；若配置 `conversationRuntimePreference`，则按该数组顺序尝试。
2. `send(tenantId, message)` 根据 `tenantId -> runtimeId` 路由。
3. 订阅各 adapter 事件并重新 emit，TG channel 只监听 manager。
4. `kill/get/getAll/getStatus` 聚合所有 adapter 状态。
5. P2-001 最小 fallback 仅在 adapter `spawn()` 抛错时尝试下一 runtime；成功 fallback 后 emit `runtime-fallback`，并把 `tenantId -> runtimeId` 记录为最终 runtime。

### 3.4 Agent config

```ts
export interface AgentConfig {
  id: string;
  name: string;
  emoji: string;
  botToken: string;
  workspace: string;
  sessionId: string;
  maxTurns?: number;
  allowedTools?: string[];
  runtime?: ConversationRuntimeId; // default: 'cc'
  conversationRuntimePreference?: ConversationRuntimeId[]; // TG conversation fallback order
}
```

`runtime` 缺省必须等价于当前行为。`conversationRuntimePreference` 只影响 Telegram 在线会话，不影响 scheduler batch `runtimePreference`。

### 3.5 Context soft warning（CC only）

**事件**（`types.ts`）：

```ts
export interface ContextSoftWarningEvent {
  tenantId: string;
  sessionId: string;
  runtime: ConversationRuntimeId;
  currentSize: number;
  limit: number;
  ratio: number;
  modelId?: string;
}
```

- `currentSize`：`input_tokens + cache_read_input_tokens`（`result.usage`）。
- `limit`：模型感知上下文预算（软参考线，非强制 API 上限）。
- `ratio`：`currentSize / limit`（UI 可显示 >1）。
- `modelId`：用于选 `limit` 的字符串（来自 result 或 env 回退）。

**环境变量**：

| 变量 | 含义 |
|------|------|
| `RELAY_CONTEXT_SOFT_WARN` | 触发比例，默认 `0.8` |
| `RELAY_MODEL_CONTEXT_LIMITS` | JSON `{"model-id": number, ...}`，key 小写匹配 |
| `RELAY_CONTEXT_LIMIT_DEFAULT` | 无模型/无内置匹配时的上限 |
| `RELAY_CLAUDE_MODEL` / `CLAUDE_CODE_MODEL` | result 无 `model` 时的模型提示 |

**Manager API**：`onContextSoftWarning` 与 `onRuntimeFallback` 并列；`ConversationRuntimeManager` 类型定义中应同时列出二者（若接口片段未展示，以 `src/conversation-runtime.ts` 为准）。

### 3.5.1 Agent 自发 rollover：上下文提示与会话更换

**提示**（`src/context-rollover-hint.ts`，`ContextRolloverHints`）：只用于 CC print 模式。交互模式（`RELAY_CC_MODE=interactive` 或模型提供方 `force_interactive`）的输出读自会话 JSONL，只转发 assistant 记录，压缩边界与声明回执不到 Relay，所以既不计数也不提示；生产 Relay 未设这两项，CC 会话都是 print 模式。runtime manager 按（租户，原生会话）记录上下文占用与压缩次数。事实归产生它的进程所在会话：CC 记录自带 `session_id` 时用它，否则用发出该记录的进程启动时的会话（池在提供方回退、记录陈旧或断链时会以新 UUID 重启进程，此时与 spawn 请求不同；该进程的 `system/init` 若另报会话，按 init 为准）。占用取 CC `result.context_window.used_percentage`；没有时取最近一条 assistant 的 `input + cache_creation + cache_read` 除以 `result.modelUsage[*].contextWindow`。每个 `system/compact_boundary` 计一次压缩，按原生会话写入两份私有文件（0600，临时文件加 rename 原子替换，先读后合并再写；会话只以范围摘要 `session_ref` 出现：`ccf1_` + sha256(`["native_session",["cc",<sessionId>]]`)，与 ComputeCost 同一算法，原生 ID 不落盘）：(1) 恢复用的 rollover 状态 `<RELAY_DATA_DIR>/context/context-rollover-sessions-v1.json`（`PULSE_CONTEXT_ROLLOVER_STATE_PATH` 可另指，默认在 Stats 记录旁；`pulse.relay.context_rollover_sessions/v1`），每行另带租户摘要 `tenant_ref` 与写入时刻；不按时间裁剪，同一租户只留最近写入的 16 个会话。租户同一时刻只跑一个会话，最近写入的就是当前会话，被裁的只会是早已结束的会话。(2) Stats 记录 `<RELAY_DATA_DIR>/context/context-compactions-v1.json`（`PULSE_CONTEXT_COMPACTIONS_PATH` 可另指；`pulse.stats.context_compactions/v1`），超过 30 天未再压缩或超出最新 2000 个会话的行移出；文档写明 `recording_started_at`（记录开始时刻）与 `dropped_through`（被移出会话中最晚的末次压缩时刻，从未移出为 `null`）。每行含所挂 WI（`wi`）、压缩次数（`compactions`）、按 WI 拆分的次数（`by_wi`：`[{wi, compactions}]`，每次压缩记到当时所挂 WI，未挂 WI 时记 `wi: null`，合计等于 `compactions`）、最近占用、首末压缩时刻；之后声明别的 WI 只改 `wi`，不移动此前的压缩。所挂 WI 取会话最近一次成功的 `declare_session_wi` 声明：读该调用的 `tool_result`，只认未报错且内容是该服务回执（`cc_request_wi/v1` 或 `cc_session_wi/v1`、`origin:'agent_declaration'`）的结果，声明 `none` 不改所挂 WI（CC print 模式只转发工具结果，不转发只含工具调用的 assistant 记录），没有时取 Host 计量绑定（`computeCostBinding.work_item_id`，否则 `meteringWorkItemId`）。同一会话首次出现（Relay 重启、进程被杀后恢复）时读两份文件中该会话的行，取较新的一份恢复计数、拆分与所挂 WI：压缩次数多者为新，相同时取末次压缩较晚者，仍相同取 rollover 状态；两份分别写入，任一份写入失败只记 warn 日志，下一次写入两份都按内存中的当前值重写；Stats 窗口移出的会话恢复后照常计数，下次写入时重回 Stats 记录；`kill` 只清内存。换会话提醒要两项同时满足：压缩达到 `RELAY_ROLLOVER_HINT_COMPACTIONS`（默认 `3`），且该会话已提交的占用（见下文占用提示）过 30 万（`OCCUPANCY_HINT_TOKENS`）。满足时该会话每一轮都带中文提示，直到会话被换掉（rollover 后新会话从 0 计）或占用不再过 30 万；压缩够了而占用未过 30 万或未知（压缩清零、Relay 重启后尚无回合提交占用）时不带任何提示；占用过 30 万而压缩不够时只给下文的占用提示行。带提示的是人类消息与 Host 投递（定时唤醒、合同投递、PR 结果投递等 `type:'human'` 的回合）；斜杠命令、control 可见性的 Host 控制、以 `<` 或 `SCL_HOST_` 开头的机器信封不带。提示在回合写给某个进程的那一刻、按接收这次输入的进程的会话决定：CC 适配器（`preparesInput`）在排队、维护闸与访问复读之后、写入 stdin 前调用 `turn.prepareInput(消息, {sessionId: 该进程启动时的会话, mode})`；print 模式在首个输入之前不发 init，该会话 ID 在此时已确定。所以排在一次压缩之后的回合算上这次压缩；池在重启进程内排空队列时，排队回合按新进程的会话决定；重放写入同一会话时保持原样，写入换了会话的新进程时先去掉旧提示再按新会话重算；恢复记录再次投递时也先去掉开头的旧提示，不叠加。去掉的只是 Relay 自己写入的那段：写入时消息带结构化字段 `relay_opening_hint`（提示原文），随消息落入排队记录；重放时正文以该段开头才去掉，没有该字段一律不动，人类原文即便长得像提示也原样送达。其余适配器在过维护闸后按当前进程的会话决定。提示放在消息开头，空一行后接原文，让末尾的 `[Host human input reference: …]`、`[Host internal delivery reference: …]` 与声明提醒仍在最后，ComputeCost 的来源匹配（正文以原话结尾、引用在末尾）不变；人类输入证明随消息保留。措辞：「[Host 上下文提醒，不是人类决定：本会话已压缩 N 次（上下文约 X%）。若你持有仍有工作的 WI，现在照 pulse_work_item 说明的“换会话”交接。]」交接步骤只写在 pulse_work_item 说明一处。提示不另起回合，也不代替 Agent 判断。Codex 与 Pi 不报告这两项事实，暂不提示。Stats 经成本刷新周期读取 Stats 记录，见 Stats `compactions` 查询。

**占用提示**（只 CC print 模式）：池（`pool.ts`）在任何过滤之前读主线 assistant 记录（`parent_tool_use_id` 为空；只含工具调用的记录也算，子代理的记录是子代理自己的上下文，不算）的 `input + cache_creation + cache_read`，暂存给当前回合尝试：同一子进程实例上，Relay 写入一个回合（含重试、重放）或 CC 自起通知回合，即开始一次新尝试，替换上一次的暂存。只有这次尝试自己的成功 `result`（完整解析、`subtype:'success'` 且 `is_error` 明确为 `false`；流读取器修复损坏行得到的 `salvaged` 结果只用于收尾）把暂存提交为会话占用（`context-usage` 事件，带 result 的 `session_id`）；非成功的 result、`compact_boundary`、工具调用泄漏守卫接管（nudge 或重启）、进程退出都清掉暂存；守卫接管后，该进程接下来的两个 result（被作废回合自己的，和纠偏回合的；CC 在纠偏写入后仍会先结束旧回合）都只消费不提交，并清暂存；这些 result 未到齐前守卫再次接管，每次再加一个（它自己的纠偏），之后的尝试恢复正常；池分不清两者，若其中一个没来，就多跳过后面一个回合的 result，只会少提交、不会错提交，所以被中断或废弃的尝试、之后只回 result 的 `/context` 或自动重试都不提交旧暂存。runtime manager 按（租户，原生会话）只在内存记占用，压缩即清零。占用过 30 万（`OCCUPANCY_HINT_TOKENS`）时，该会话每个带提示的回合（范围同换会话提醒）开头放一行「[Relay] 上下文已用 X 万 token（过 30 万）。」（X 向下取整），位置与去重规则同换会话提醒；换会话提醒适用时只给换会话提醒。cc-sdk、Codex、Pi 与交互模式没有这一事件，不加占用提示。进程注册了 `request_compact`（见下）时，这一行接着写「需要压缩时可调用 request_compact（note 填一行摘要要求），本轮结束后 Relay 压缩本会话。」；没注册的进程不点名。除此之外 Relay 不替 Agent 发 `/compact`，压缩由 CC 自己按其窗口设置触发。

**Agent 请求压缩**（`src/cc-compact.ts`；只 CC print 模式）：ComputeCost 的 `pulse-request-purpose` 服务带 `--request-compact` 启动时，除 `declare_session_wi` 外再列出 `request_compact`（CC 里名为 `mcp__pulse-request-purpose__request_compact`）；不带开关时不列出，调用返回 `isError`（`compact_entry_unavailable`）。参数只有可省的 `note`：一行，至多 2000 字（服务端与 Relay 都按 Unicode 码点计），含换行、其他控制字符或行分隔符即拒绝并返回 `isError`；省略 `arguments` 按空对象处理，显式传入非对象仍拒绝；受理时回执只写「已受理」。Relay 启动时探测两次（不带开关与带开关），带开关的探测须恰好列出这两个工具，否则只注册声明服务。只有对话池的 print 进程注册带开关的服务（`ccHostMcp` 的 `compact` 选项，只 `buildPrintArgs` 传入）：交互模式在 PTY 里看不到工具结果与 `compact_boundary`，定时与审核批处理没有对话管理器，`cc-sdk` 不注册该服务，三者都不含这个工具。真实 CC 是否保留 `/compact` 第二行未实测，所以只收一行。

认定按流结构，不读工具结果正文：池在任何过滤之前（只含工具调用的 assistant 记录随后即被丢弃）读每条记录。主线 assistant 记录（`parent_tool_use_id` 为空）里名称恰为上述全名、note 合格的 `tool_use` 记下 id、note 与记录的 `session_id`；主线 user 记录里同 id 的 `tool_result` 不带 `is_error: true` 才确认。子代理的调用与结果、其他工具（即便返回同样文字）、id 对不上、报错、只有调用没有结果、无前缀的同名工具都不算。同一回合多次确认取最后一次。状态按进程实例保存，Relay 写入新回合、CC 自起通知回合或泄漏守卫作废回合时清空；守卫作废后该进程不可信的 result（与占用提交同一判定，见上）也清空请求、不兑现，所以作废回合迟到的调用与 success 不会触发压缩。回合自己的成功 `result`（完整解析、`subtype:'success'`、`is_error` 明确为 `false`）把请求交出；非成功、被中断（进程退出）或请求之后出现 `compact_boundary` 都丢弃。init、调用记录或 result 报出的 `session_id` 与进程启动时的会话不符也丢弃。

兑现：池在该 result 转发之后发 `compact-request` 事件（会话、进程实例、note、该进程至今的压缩次数），runtime manager 用 `sendTurn` 提交一个 control 可见性的回合 `/compact <note>`（note 为空时只发 `/compact`）。排在前面的回合照常先跑。它不经人类回合前的会话授权读回：授权在请求回合里变了，也先在原进程压缩，下一个人类回合（即时的或压缩期间排队的）再按新授权以同一会话重开进程；读回期间进程退出或被替换，该回合回到队首，对当前进程重新读回后写入；进程就此终止（重启额度耗尽、重启失败、限流重试耗尽、会话被占用）时，它与排队的回合以同一错误结束，迟到的读回不再入队；忙时 SIGTERM 退出（关停所致）时，池有关停记录器就先把它们交给记录器，记录成功才移出并算送达，记录抛错则打 warn、原样留在池里由关停接管（`prepareCustody`）再交，池没有记录器才以同一错误结束它们；关停通知（`emitShutdown`）记录某租户失败时同样原样保留，其余租户照记，最后抛出第一个错误。这个回合带三道围栏，任一不符就拒绝（control 结果收尾该回合、清掉 `lastInFlight`、继续排空队列）：`expect_native_ids`（会话）与 `expect_process`（进程实例；manager 与各适配器的 `internalTurnRefused` 都查，只有带同一 `instance` 的池进程能接），以及池 `doSend` 查的进程压缩次数未变、进程是 print 模式。所以崩溃后换新会话或同一会话 `--resume` 进新进程的重放、`/wi switch` 与 rollover 的 kill 后重建、Relay 关停落盘后恢复投递，都不写入；关停时若在途的只有它，三条关停路径（custody 记录、关停通知、SIGTERM 退出）都不记用户中断：不落 `wasBusyAtShutdown`、`session-end` 的 `wasBusy` 为 `false`、不写未完回合标记，重启后不发恢复通知；排队中的用户消息照常保存。通过围栏后原样写出：不加占用或换会话提示、不加 `sessionWiGuard` 提醒、不做入站泄漏替换，stdin 的 `content` 就是该字符串。已确认的请求在任何一处被丢弃（回合非成功、会话不符、回合被作废、进程退出、其后出现 `compact_boundary`、manager 或池的围栏拒绝），都打一条 warn `request_compact dropped`，带租户、发起请求的会话（压缩回合自带；没带此字段的旧记录取其会话围栏，不取当时的活动会话）与原因。

**压缩后续做**：池在一个压缩回合（上文 `compactTurn`）自己的 result 处判定压缩完成：该回合是在途回合、写入后出现了 `compact_boundary`（进程压缩次数大于该回合所围的次数）、result 完整解析且成功，init 与 result 报出的会话都是进程启动时的会话；每个压缩回合只在它唯一的 result 处报一次。人类发的 `/compact` 与 CC 自己的压缩都不是压缩回合，不判定。完成时池在该 result 转发之后发 `compact-done` 事件（会话、进程实例）；runtime manager 若此时该会话没有已受理的回合（`activeTurns` 为空），用 `sendTurn` 提交一个公开可见的 Host 回合「[Host 提醒，不是人类消息：本会话已按你的 request_compact 压缩完毕。接着做压缩前手上的事（以压缩摘要里的 WI、检查点和下一步为准）；没有未完成的事就一句话说明并结束本轮。]」（`compactContinueTurn`），它的回复像普通回合一样经 `response` 投递到该会话的聊天渠道；已有回合排队时不追加，排队的回合会让 Agent 接着做。压缩回合失败、结束而未压缩、被围栏拒绝或报出别的会话时都不追加。续做回合与压缩回合一样带会话与进程实例两道围栏，崩溃重启、换会话、rollover 后都不写入；它照常经人类回合前的会话授权读回、加提示与声明提醒，读回因授权变化以同一会话重开进程时，围栏改指重开后的进程（`followAccessReopen`），让 Agent 带新授权接着做。关停时若在途的是续做回合，三条关停路径与压缩回合一样（同一判定 `isCompactHostTurn`）不记用户中断、不发重启唤醒，排队的人类消息照常保存。在 manager 或池被围栏拒绝时打一条 warn `compact continuation dropped`，带租户、压缩的会话与原因。续做回合里 Agent 再次请求压缩照常兑现，那次压缩完成后再追加一个续做回合。cc-sdk 等不注册 `request_compact` 的运行时没有这一事件。

`@anchor symbol compactContinueTurn`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "with nothing queued, a compaction the Agent asked for is followed by one visible continuation turn in the same process"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a continuation turn that asks for another compaction gets it, and one continuation after it"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a human turn queued behind the compact turn goes on instead: no continuation is added"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn that fails is not followed by a continuation"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn refused because CC compacted before it was written is not followed by a continuation"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a human /compact is not followed by a continuation"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a continuation turn the manager refuses for another process is logged with its tenant, session and reason"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "with the continuation turn in flight, Relay shutdown records no user interruption and keeps a queued human message"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "with the continuation turn in flight, a SIGTERM exit records no user interruption and keeps a queued human message"`
`@anchor test Relay/tests/pool.test.ts :: "with a shutdown recorder, a SIGTERM that interrupts busy CC records the queued turn instead of rejecting it"`

`@anchor symbol observeCompactRequest`
`@anchor symbol compactTurn`
`@anchor test Relay/tests/cc-compact.test.ts :: "another tool returning the same acknowledgement text is not a request"`
`@anchor test Relay/tests/cc-compact.test.ts :: "a subagent call is not a request, nor its result"`
`@anchor test Relay/tests/cc-compact.test.ts :: "a result for another id, an error result or no result at all is not a request"`
`@anchor test Relay/tests/cc-compact.test.ts :: "the same tool name without the server prefix is not a request"`
`@anchor test Relay/tests/cc-compact.test.ts :: "two requests in one turn: the later confirmed one counts"`
`@anchor test Relay/tests/cc-compact.test.ts :: "counts the note in code points: 2000 characters outside the BMP are one line, 2001 are too long"`
`@anchor test Relay/tests/cc-compact.test.ts :: "keeps its fences through the JSON of a persisted queue record"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "writes /compact and the note into the same process once the requesting turn succeeds"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "only the prefixed tool called on the main thread, with its own clean result, is a request"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "an ordinary turn queued ahead runs first, then the compact turn reaches the same process"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compaction before the queued compact turn is written drops it"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a requesting turn that fails honours nothing"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "after a leak nudge, a late request of the abandoned turn and its late success honour nothing; the turn after honours again"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn in flight when CC crashes is not replayed into a fresh session"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn in flight when CC crashes is not replayed into the same session resumed in a new process"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "every replay of a lost turn is written through doSend, where the fence is checked"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn waiting behind a turn that ends in a switch or rollover respawn is not written to the new process"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn recorded at Relay shutdown is not written after the restart"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "init naming another session than the one spawned drops the request"`
`@anchor test Relay/tests/pool-session-access.test.ts :: "runs /compact with the note in the requesting process before the access reopens the session"`
`@anchor test Relay/tests/pool-session-access.test.ts :: "a human turn sent while /compact runs waits for it, then reads the access and reaches the reopened session"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn the manager refuses for another process is logged as dropped"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "a compact turn recorded before it carried its session is logged for the session its fence names"`
`@anchor symbol compactTurnSession`
`@anchor test Relay/tests/pool-session-access.test.ts :: "drops the request, with a warn naming the session and reason, when the turn names another session"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "the note reaches stdin byte for byte, without reminder, hint or annotation, under sessionWiGuard"`
`@anchor test Relay/tests/cc-request-compact.test.ts :: "the occupancy line names request_compact only in a process that registered it"`
`@anchor test Relay/tests/cc-session-wi-mcp.test.ts :: "an interactive CC conversation gets neither request_compact nor the switch"`
`@anchor test Relay/tests/scheduled-cc-host-mcp.test.ts :: "neither CC batch offers request_compact, though the server could"`
`@anchor test Relay/tests/cc-sdk-conversation-runtime.test.ts :: "a cc-sdk conversation offers no request_compact"`

`@anchor symbol occupancyHintText`
`@anchor symbol RELAY_OPENING_HINT`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "never removes text the human wrote, even when it reads like a Relay hint"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a human message that opens with the occupancy line reaches CC as written"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "names committed occupancy only past 30 万 tokens, per session, until a compaction clears it"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "counts a tool-only main-thread record, not a subagent record, once its own attempt succeeds"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "the usage of an interrupted attempt is not committed by the result of the /context that follows"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a replay into the replacement process that answers with a result only commits nothing"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a compaction clears the occupancy"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a result that is not explicitly a full success commits nothing: salvaged, or is_error true"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "an attempt the tool-call leak guard abandons commits nothing, even with a success buffered before the restart"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "after a leak nudge, the next result commits nothing, from the old turn or from the nudge itself; the turn after commits again"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "two leak nudges before the old turn ends: the old turn and both nudges commit nothing; the turn after commits again"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "from the third compaction on, a turn carries the rollover hint, not the occupancy line, only while occupancy is past 30 万"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a cc interactive conversation gets no occupancy line, however much it reports"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a cc-sdk conversation gets no occupancy line, however much it reports"`

**会话更换**（`src/agent-rollover-request.ts`）：Agent 先 `checkpoint`，再经 `pulse_work_item` 执行 `request_rollover`。内核提交后在 `<human_inputs 同级>/native-session-handovers/agent-requests/<ref>.json` 留一份私有通知（`harness.agent-rollover-request/v1`：ref、wi、request_id、tenant、source_native_id）。Relay 的 30 秒会话交接巡检先读这些通知：会话属于本 Relay、没有待完成的交接、当前活进程就是通知里的源会话且空闲时，以通知 ref 和 `origin:'agent'` 进入与 `/wi rollover` 相同的 `rolloverNativeSession`；源会话忙则等下一轮。Relay 重启或进程退出后源会话没有活实例（或实例已死）时，只要本机持久化会话的 sessionId 或 codexThreadId 仍是通知里的源会话，同样进入该流程：先记下待交接计划，按原始请求恢复的路径以 recovery 意图拉起源会话，再由内核在 prepare 时复查前提；持久化会话已不是源会话则删除通知、不启动。后继已持有 WI、源会话已换成别的会话，或内核拒绝（非可重试错误）时删除通知；内核拒绝时清掉待交接计划，源会话照常继续。通知只决定换哪个会话，不授予权限。

`@anchor test Relay/tests/context-rollover-hint.test.ts :: "never hints on occupancy alone, however full CC reports the context"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "from the third compaction on, hints on every turn with the count and occupancy"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "asks for a rollover only with both the compaction count and committed occupancy past 30 万"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "keeps the count across a Relay restart and a kill, and records the declared WI"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "takes the WI only from a successful declaration acknowledgement"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "counts each compaction toward the WI the session had then; a later declaration only relabels the session"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "restores from whichever file holds the later copy, and logs a write that failed"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "stops once the session is replaced by a rollover"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "replaces the hint a resumed record already opens with"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "records the WI a successful declaration names, though print mode drops the tool-only call"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "counts under the session CC actually opened when the requested one was stale"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "decides the hint as a queued turn reaches CC, after the compaction ahead of it"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "replays a turn into a fresh session the pool opened without the old session's hint"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a queued turn the pool drains into its fresh session carries no hint of the old one"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "a replay into the same session keeps the one hint it was written with, and one reminder naming its latest WI"`
`@anchor test Relay/tests/context-rollover-cc-print.test.ts :: "an interactive CC process receives the turn without a hint"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "the Stats window drops an old session, the rollover state keeps it and restores it after a restart"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "the rollover state drops only sessions a tenant ended long ago, past its newest sixteen"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "a damaged rollover state falls back to the Stats record; both damaged read as none"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "removes an earlier hint and keeps the proof, leaving a message without one unchanged"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "rides on human messages and Host deliveries, never on commands, control or machine envelopes"`
`@anchor test Relay/tests/context-rollover-hint.test.ts :: "opens the message so the provenance reference stays last, and keeps the proof"`
`@anchor test Relay/tests/agent-rollover-request.test.ts :: "starts an idle current source once and retires the notice after the successor holds the WI"`
`@anchor test Relay/tests/native-session-rollover.test.ts :: "a core refusal of the request clears the plan and leaves the source conversation running"`
`@anchor test Relay/tests/agent-rollover-request.test.ts :: "starts the rollover when a Relay restart leaves the idle persisted source with %s"`
`@anchor test Relay/tests/agent-rollover-request.test.ts :: "with no instance, a persisted session that names another source is retired without a start"`
`@anchor test Relay/tests/native-session-rollover.test.ts :: "after a Relay restart leaves the persisted source with %s, recovers it and runs the fenced handover"`
`@anchor test Relay/tests/native-session-rollover.test.ts :: "a persisted session that no longer names the source starts nothing"`

### 3.5.2 `/wi switch` 与 Agent 自主切换

**人类 `/wi switch WI`**（`src/native-wi-switch.ts`）：一个对话、多个原生会话、每个会话一个 WI。会话忙、有待完成的轮换、WI 进入或未落定的切换时拒绝，不做改动。先在当前会话调内核 `relay-channel` 的 leave：内核答 `no_switch`（目标是当前 WI 的子 WI，执行权已在本会话）时原样回复并结束，不记检查点、不换会话；已在目标会话时答无需切换。leave 结果未知时按同一 ref 再调最多 3 次，读回已提交就继续，仍未知则不换会话并回复错误码。之后保存当前会话单元到 `workItemSessions[离开的 WI]`；在替换会话之前把 `pendingWiSwitch {ref, target, origin, dest, resumed, left, agent?, at, phase?}` 落盘，`dest` 是目标 WI 的原会话单元或新生成的会话单元。再换成 `dest`，在新会话调 enter（结果未知按同一 ref 再调，共 3 次）。enter 成功则保存 `workItemSessions[目标]`，记录推进到 `phase: 'entered'`；enter 被拒则回到 `origin` 并清除记录。enter 仍未知时，以同一目标会话调 `readback`（内核答 `channel.<ref>` 是否已提交，共 3 次）：已提交按成功处理，未提交回到 `origin` 并清除记录，读回仍未知则回到 `origin`、保留记录，答复说明 Relay 会继续读回。

**接续提示**（`deliverSwitchContinuation`）：记录处于 `entered` 时，先以幂等键 `operation_v1_wi_switch_<ref>` 把接续提示交给进入的会话（人类切换带人类原输入，Agent 切换与恢复用 Host 文本：恢复原会话为“切回”，新会话为“接手”），再发聊天回复；运行时接纳（`onAccepted`）这条提示后才清除记录。在此之前 Relay 退出，记录留在盘上，巡检以同一幂等键重新投递。同一进程内同一记录只投递一次；投递失败时在聊天说明并留待下一轮。接续提示里的标题、最新检查点与执行权取自记录的 `start`：enter 回包的 `start_card`；enter 回包丢失、由读回落定时，取进入的会话自己那次已提交读回的 `start_card`，与 `phase: 'entered'` 一次写盘。读回不是在 `dest` 上做的，记录带 `startUnread`；投递接续提示前（`readStartCard`），在对话获取槽之外以 `dest` 读回一次，单次至多 10 秒（`START_READ_MS`）、不重试，读到就写 `start`，超时、出错或没有卡都去掉 `startUnread` 不写 `start`，提示写执行权未确认并给读法。起步卡给最新检查点全文，超过 1200 个 Unicode 码点（内核传输上限 1600）才截断，并在该行标注已截断、全文用 resume 读 `result.latest_checkpoint`。

**未落定的切换**（`settleInterruptedSwitch`、`settleWiSwitch`）：交接巡检先处理带 `pendingWiSwitch` 的会话（Relay 重启后，或 enter 结果未知后）。记录未进入 `entered` 时：会话忙则等下一轮；无实例则按持久化会话拉起。以当前会话调 `readback`，读回期间不占对话获取槽；读回后在槽内重核记录（同一 ref 与时间）、原生进程身份、忙闲和最新人类输入，任一变化（例如读回期间入站消息拉起并开始了新回合）都不替换、不停进程，记录留待下一轮。重核通过后：已提交就把对话落定到记录的 `dest`（就是当初进入的身份，内核对同一 ref 只认它），写 `workItemSessions[目标]`，记录推进到 `entered`；未提交就回到 `origin`、清除记录；读回未知什么都不改，下一轮再读。记录处于 `entered` 时，按上段投递接续提示，无实例先拉起。结果发到对话聊天，Agent 发起的加“Agent 自主切换：”前缀。

**核心通道失败**（`runNativeChannel`、`readNativeChannel`）：子进程超时 120 秒、输出超过 8 MB、非零退出或输出不是 JSON 时，Relay 日志记一条 `Native channel core diagnostic`（阶段、ref、错误码、退出码、信号、stdout 字节数、stderr 末 5 行，每行至多 300 字符）；读不到答复时结果为 `unknown`，错误码依次为 `native_channel_output_overflow`、`native_channel_timeout`、`native_channel_exit_<码>`、`native_channel_signal_<信号>`、`native_channel_result_unknown`。

**切换记录与会话替换**：记录只适用于它记下的会话：未进入 `entered` 时是 `origin` 或 `dest`，`entered` 时只是 `dest`。读回、落定和投递接续提示前都核对持久化会话与活进程（`switchRecordCurrent`），不符就作废记录（`abandonWiSwitch`）：清除记录，日志记一条 `WI switch record abandoned`（原因、ref、target、离开的 WI、阶段、origin/dest/当前 sessionId），聊天说明作废并提示 `/wi status <target>` 核对执行权，不停进程、不改当前会话、不发接续提示。人类 `/reset` 与 `/new` 替换会话时直接作废记录（原因 `/reset`、`/new`）；切换正在替换会话（`switchInProgress`）时二者拒绝并提示稍后再试。会话轮换（人类 `/wi rollover`、Agent 的 `request_rollover`、待完成轮换的恢复）在切换进行中或留有记录时等待或拒绝。作废后 Agent 的切换通知因源会话已不是当前会话而被删除。

**Agent 自主切换**（`src/agent-switch-request.ts`、`runAgentSwitch`）：Agent 在所持 WI 上先 `checkpoint`，再经 `pulse_work_item` 执行 `request_switch {target, summary}`，然后结束回合。内核提交后在 `<human_inputs 同级>/native-session-handovers/agent-switches/<ref>.json` 留私有通知（`harness.agent-switch-request/v1`：ref、wi、target、request_id、tenant、source_native_id）。会话交接巡检（每 30 秒，并在每个回合结束 2 秒后）读这些通知：会话属于本 Relay、没有进行中的切换、轮换或 WI 进入，且当前会话（活进程，或无实例时持久化的 sessionId/codexThreadId）就是通知里的源会话并空闲时，以通知 ref 走与人类 `/wi switch` 相同的 `switchWorkItem`；无实例时先拉起源会话。切换生效时按上述接续提示规则投递，结果以“Agent 自主切换：……”发到该对话的聊天。会话带任一阶段的 `pendingWiSwitch` 时通知只等待、不删除，先由上一段读回或投递；读回结果为未提交、回到源会话后，通知从头再执行。一次执行落定（成功、被拒、无需切换）且没有留下本通知的记录时删除通知；leave 结果未知、留有本通知的记录或执行中抛错时保留到下一轮。会话没有记录且源会话已不是当前会话时删除通知、不执行。

`@anchor test Relay/tests/native-wi-switch.test.ts :: "a target that is a child of the held WI is answered before anything changes"`
`@anchor test Relay/tests/native-wi-switch.test.ts :: "reads an unknown leave back with the same reference and continues once it is committed"`
`@anchor test Relay/tests/native-wi-switch.test.ts :: "a leave that stays unknown changes nothing and names its cause"`
`@anchor test Relay/tests/native-wi-switch.test.ts :: "a switch records the unit it left and the target identity until its continuation is due"`
`@anchor test Relay/tests/native-wi-switch.test.ts :: "an unknown enter that reads back as committed completes; as absent it returns and clears"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "enter committed, then Relay stopped before saving it: the restart settles on the same target session"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "Relay stopped after replacing the session but before enter: the restart returns to the source"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "a readback that stays unknown changes nothing; a later pass settles it"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "a turn that starts while the readback runs is never killed; the record waits for a later pass"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "a restart after enter settled but before its continuation was admitted delivers it again, then retires the notice"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "an enter whose answer stays unknown keeps the record at the source, and the pass settles it on the target"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "when the target cannot read its start card, the switch still settles and the card says 未确认"`
`@anchor test Relay/tests/wi-switch-recovery.test.ts :: "a start card read that hangs gives up after one short wait, unretried, and the card says 未确认"`
`@anchor test Relay/tests/native-wi-switch.test.ts :: "an enter whose answer is lost keeps the start card of the target session's own readback"`
`@anchor test Relay/tests/commands.test.ts :: "/reset drops the record (%s) with an audit line; the pass then neither hands over nor replaces the new session"`
`@anchor test Relay/tests/commands.test.ts :: "a record left on a session it does not name (%s) is abandoned, the current session untouched and the notice retired"`
`@anchor test Relay/tests/commands.test.ts :: "/reset and /new wait while a switch is replacing the session"`
`@anchor test Relay/tests/agent-rollover-request.test.ts :: "waits while an unfinished /wi switch owns the conversation"`
`@anchor test Relay/tests/native-work-item-command.test.ts :: "logs the cause and answers unknown with a readable code: %s"`
`@anchor test Relay/tests/agent-switch-request.test.ts :: "runs an idle current source once and retires the notice"`
`@anchor test Relay/tests/agent-switch-request.test.ts :: "waits while the conversation has an unsettled switch, then runs once it returned to the source"`
`@anchor test Relay/tests/agent-switch-request.test.ts :: "enters a new session, tells the chat and hands the Agent its continuation"`
`@anchor test Relay/tests/agent-switch-request.test.ts :: "returns to the target's own session when it has one"`

### 3.6 Persisted state

```ts
export interface PersistedSession {
  poolKey: string;
  agentId: string;
  runtime?: ConversationRuntimeId; // default cc for old state files
  sessionId: string;
  codexThreadId?: string;
  wrapRequestedAt?: number;
  recoveryRequiredAt?: number;
  recoveryReason?: 'context-window-limit' | 'compact-failed' | 'wrap-cannot-run';
  turnCount: number;
  maxTurns: number;
  lastActivity: number;
  status: 'active' | 'idle-reclaimed' | 'turns-exhausted' | 'crashed' | 'recovery-required';
}
```

兼容规则：

- 旧 state 缺少 `runtime` 时视为 `cc`。
- Codex 首轮成功拿到 `thread_id` 后写入 `codexThreadId`。
- `recoveryRequiredAt/recoveryReason` 记录旧 session 的 context 满载或 compact 失败，不携带旧 session 内容。2026-09-29 后普通会话 `/new` 无需 `/wrap`；活动或待接续 WI 仍需正式 rollover/recovery。
- Relay 重启后，Codex runtime 用 `codexThreadId` resume。

## 4. Codex Runtime Design

### 4.0 Hook Boundary

Codex TUI hooks and Relay Codex runtime are different trust surfaces.

Local audit on 2026-04-26 with Codex CLI 0.125.0:

- Interactive TUI command `codex --no-alt-screen ... "close this session"`
  executed `UserPromptSubmit` and blocked through the shared `/wrap` guard.
- Non-interactive `codex exec ... "close this session"` and
  `codex exec ... /new` did not trigger the project hook path; they started a
  Codex turn.

That historical hook observation does not govern the current `/new` contract.
The Relay entrance must preserve the independent SCL binding guard before
replacing an active WI session. Project `.codex/hooks.json` is useful for direct
Codex TUI use, but it is not a safety boundary for Telegram Codex turns.

### 4.1 CLI command

首轮：

```bash
codex -a never -s workspace-write -C <workspace> \
  exec --skip-git-repo-check --json \
  --output-last-message <tmpfile> -
```

续轮：

```bash
codex -a never -s workspace-write -C <workspace> \
  exec resume <thread_id> --skip-git-repo-check --json \
  --output-last-message <tmpfile> -
```

图片（P1）：

```bash
codex -a never -s workspace-write -C <workspace> \
  exec --skip-git-repo-check --json \
  --output-last-message <tmpfile> \
  -i <image-file> -- -
```

参数说明：

- prompt 通过 stdin 写入，避免长文本放 argv。
- `-a never` 避免 Codex 在 Relay 无人值守场景中等待交互确认。
- `-s workspace-write` 与 batch adapter 现状一致。
- `--json` 用于结构化解析事件。
- `--output-last-message` 作为最终回复兜底来源。

### 4.2 JSONL event parser

实验确认的 stdout 事件：

```json
{"type":"thread.started","thread_id":"019dc2b0-0d14-7503-9c11-e0402310fa9e"}
{"type":"turn.started"}
{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"CODEX_TG_EXPERIMENT_OK"}}
{"type":"turn.completed","usage":{"input_tokens":14058,"cached_input_tokens":11648,"output_tokens":12,"reasoning_output_tokens":0}}
```

错误事件：

```json
{"type":"error","message":"..."}
{"type":"turn.failed","error":{"message":"..."}}
```

解析规则：

- `thread.started.thread_id`：如果当前 tenant 没有 `codexThreadId`，保存并持久化。
- `turn.started`：emit `turn-accepted`，启动 TG typing。
- `item.completed.item.type === "agent_message"`：emit `response(assistant)`。
- `turn.completed`：emit `response(result)` 并将 state 置为 idle。
- `error` 或 `turn.failed`：记录 error，turn 失败。

### 4.3 Stderr handling

实验中 Codex exitCode=0 时可能输出：

```text
failed to record rollout items: thread ... not found
```

但实际 session jsonl 可持续写入，`resume <thread_id>` 多轮有效。因此：

- exitCode=0 且无 JSONL `error/turn.failed` 时，该 stderr 不视为失败。
- exitCode!=0 或出现 JSONL `error/turn.failed` 时，stderr 作为诊断字段写日志。

### 4.4 Session behavior

Codex adapter 不维护长驻 child process。每个 tenant 的 logical process 是一份内存状态：

- `ready/idle`：无子进程运行，可接收下一条消息。
- `busy`：一个 Codex child process 正在执行；后续消息排队。
- `dead`：不可继续，下一条消息可重新 spawn。

每个 turn 完成后 child process 自然退出，但 logical process 保持 `idle`。

### 4.5 Text conversion

P0 只支持文本：

- `content: string`：原样写入 stdin。
- `content: Array<{type:'text', text:string}>`：合并为文本。
- 其他 block：P0 返回明确错误，提示该 runtime 暂不支持该消息类型。

## 5. 数据流

### 5.1 CC 默认路径

```mermaid
sequenceDiagram
  participant U as TG User
  participant T as telegram.ts
  participant M as RuntimeManager
  participant C as CCRuntime
  participant CLI as claude

  U->>T: text message
  T->>M: spawn/send(runtime=cc)
  M->>C: send
  C->>CLI: stream-json or PTY
  C-->>M: turn-accepted
  C-->>M: response assistant
  C-->>M: response result
  M-->>T: normalized events
  T-->>U: reply text
```

### 5.2 Codex text path

```mermaid
sequenceDiagram
  participant U as TG User
  participant T as telegram.ts
  participant M as RuntimeManager
  participant X as CodexRuntime
  participant CLI as codex
  participant S as state.json

  U->>T: text message
  T->>M: spawn/send(runtime=codex)
  M->>X: send
  X->>CLI: codex exec/resume ... -
  X->>CLI: stdin prompt
  CLI-->>X: thread.started
  X->>S: persist codexThreadId
  CLI-->>X: turn.started
  X-->>M: turn-accepted
  CLI-->>X: item.completed agent_message
  X-->>M: response assistant
  CLI-->>X: turn.completed
  X-->>M: response result
  M-->>T: normalized events
  T-->>U: reply text
```

### 5.3 P2 spawn fallback（最小实现）

P2-001 第一切片实现 TG conversation 的 spawn failure fallback：

- 配置字段使用 `conversationRuntimePreference?: ConversationRuntimeId[]`，不复用 scheduler batch 的 `runtimePreference`，避免 batch runtime 与在线会话 lifecycle 混淆。
- `telegram.ts` 只把 preference 传给 runtime manager；fallback 判定、adapter 切换、state 迁移留在 manager/adapter 层。
- fallback 仅在 adapter `spawn()` 抛错且尚未产生 assistant 输出时触发；本切片不处理 turn-level fatal error、timeout 或已发送 assistant 后失败。
- fallback 必须向 TG 用户发送一次明确提示，例如“Codex 当前不可用，已切换到 CC 重试本轮”，并在日志记录 from/to runtime、reason、poolKey、attempt index。
- state 只记录最终接管 runtime：Codex `threadId` 不带入 CC；CC `sessionId` 不作为 Codex `threadId`。
- token/auth 清理规则不变，fallback 日志和提示不得包含 bot token、Codex auth token、Claude token。

测试计划：

- Unit：preference 解析，缺省仍为 `['cc']`；未知 runtime 拒绝启动并给出可观测错误。
- Unit：Codex spawn error fallback 到 CC，manager route table 更新到 CC。
- Integration：TG 本轮未产生 assistant 时 fallback，只发送一次 fallback notice 和一次最终 assistant。
- Unit/Integration：Codex 已产生 assistant 后再失败时不 fallback，只走现有 session-end/error 提示。
- State：fallback 后 persisted session runtime 与最终 runtime 一致，thread/session 字段不串线。
- Security：fallback notice、`/session`、日志 error head 不含 token/auth/key/secret。

## 6. 错误处理

| 场景 | 检测 | 处理 |
|---|---|---|
| Codex binary missing | spawn error `ENOENT`/`EACCES` | state=dead, emit error, reject/clear in-flight |
| Unsupported message block | non-text content in P0 | emit error + session-end timeout/error style user message |
| CLI JSONL error | `type=error` | capture errorHead, emit error, state=idle/dead by exitCode |
| Turn failed | `type=turn.failed` | emit session-end or error, no assistant/result success |
| Timeout (Codex) | no Codex stdout JSONL line or stderr data for the idle timeout window | SIGTERM, after 5s SIGKILL, emit session-end timeout |
| Busy Progress (CC) | CC busy > busyTimeoutMs | emit busy-progress event, notify user; no auto-kill; user /stop to terminate |
| Exit 0 with stderr rollout warning | stderr contains rollout warning only | log debug/warn, treat as success if turn.completed/assistant exists |
| Exit 0 without assistant text | no assistant and last-message empty | emit result empty + warn; TG may send no-output fallback |

日志字段：

```ts
{
  ts: string,
  level: 'debug' | 'info' | 'warn' | 'error',
  tenant: string,
  runtime: 'codex',
  threadId?: string,
  msg: string,
  exitCode?: number,
  errorHead?: string,
  durationMs?: number
}
```

## 7. 安全设计

- 环境变量清理沿用 CC pool：删除 `TELEGRAM_BOT_TOKEN` 与 `BOT_TOKEN_*`。
- Codex 子进程不注入 `CLAUDE_CODE_OAUTH_TOKEN` 或 `CLAUDE_CODE_OAUTH_TOKEN_FALLBACK`。
- Codex 默认 sandbox 为 `workspace-write`，cwd 绑定 Agent workspace。
- 图片临时文件放在 `mkdtemp(tmpdir(), 'relay-codex-')`，turn 结束后清理。
- 日志不得输出完整 prompt、bot token、Codex auth token。

## 8. 性能与可维护性

- Codex 每 turn 子进程实测文本 wall time 约 5-6 秒，图片约 8 秒；TG typing 从 `turn.started` 开始。
- 不为 Codex 设计长驻 PTY，避免复制 TUI 协议复杂度。
- `ConversationRuntimeAdapter` 与现有 `Pool` 事件同构，减少 TG channel 改动面。
- P0 允许 `CCRuntime` 先作为现有 `pool.ts` façade，后续再内部拆分，降低生产回归风险。

## 9. 实验记录

2026-04-25 本机实验：

- `codex-cli 0.125.0`
- `codex exec --json --output-last-message` 成功返回 `thread.started`、`item.completed`、`turn.completed`。
- `codex exec resume <thread_id>` 连续 4 轮有效，能记住上一轮 marker。
- stdin prompt `-` 可用，适合 TG 长文本。
- 非法 model 返回 exitCode=1，JSONL 有 `error` 与 `turn.failed`。
- 图片 `-i <file> -- <prompt>` 可用；无 `--` 时 prompt 会被 CLI 解析吞掉。
- exitCode=0 时 stderr 可能出现 rollout 记录警告，但不影响 resume。
