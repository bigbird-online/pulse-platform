---
name: harness-exploratory-wi-design
version: 1.9.0
status: implemented-slices-1-4-and-launch
work_item: wi_20261202_280
modified: 2026-12-06
---

# exploratory WI

exploratory WI（摸索型 WI）是内核的第三类 WI：挂一个 OA（运营领域，Operating Area），承载说不清目标、方法或验收的摸索，以及 Agent 在一个 OA 上的运营工作记忆。本文只写已实现的行为；每条后面的测试在 `agent-harness/tests_rewrite/test_exploratory_wi.py`（第 1–7、10、11 节）、`test_exploratory_control.py`（第 8、9 节）、`test_exploratory_goal_map.py`（第 12 节）、`test_exploratory_decision.py`（第 13 节）与 `test_exploratory_launch.py`（第 14 节），下文只写用例名。代码在 `harness_rewrite/exploratory.py`、`goal_map.py`、`stone_decision.py`、`launch.py` 与 `human_code.py`，接线在 `domain.py`、`native_host.py`、`cli.py`、`guide.py`、`project_page.py`、`control.py`、`kernel.py`、`channel.py`、`production_ledger.py`、`production_segments.py`、`stats.py`、`ComputeCost/pulse_meter/outcomes.py`，以及 Relay 的 `src/native-work-item-command.ts`。

本文覆盖切片 1（建草稿与开工）、切片 2（控制入口、补验收与完成）、切片 3（摸索图）、切片 4（拍板），以及 N03 片 1（从石头发起项目与写回）。换会话提示与 Relay 往返归后续片。

## 1. 建草稿

`create_draft` 的 input 带 `"profile": "exploratory"` 时建 exploratory 草稿。必填字段是 `create_draft` 原有字段（`summary`、`why`、`what`、`acceptance`、`owner`、`resources`）加 `profile`、`operating_area`、`work_class`，不收其他字段。

- `acceptance` 可以是空列表；不空时每项须是非空字符串。（`test_draft_without_acceptance_on_its_owners_area_is_created`；`test_creation_refuses_without_an_owned_registered_area`）
- 定义里不保存 `profile`、`operating_area`、`work_class`；OA 记在 `ExploratoryAreaBound` 事件和状态的 `exploratory.operating_area` 里，读视图的 `current_observation.exploratory` 显示它。（`test_draft_without_acceptance_on_its_owners_area_is_created`）
- 建成后为草稿，结果是 `{"created": true, "profile": "exploratory", "operating_area": <OA>}`；业务归属当即登记为该 OA 与该 `work_class`，读视图的归属状态为 admitted。（同上）
- 建草稿的应答与随后独立的 `inspect` 给出相同的归属与 `next_action`，SQLite 事实库与生产账本都是：读视图按本次查询的 WI 计算归属。（`test_an_independent_read_shows_what_creation_answered`）

拒绝（均不写账本）：

| 情形 | 错误码 | 原文要点 | 测试 |
|---|---|---|---|
| 缺 `operating_area` | `invalid_input` | `Required business input is missing: operating_area` | `test_creation_refuses_without_an_owned_registered_area` |
| OA 不在平台策略的 `registered_operating_area_refs` | `invalid_input` | `<OA> is not a registered operating area; registered: …`（列出全部） | 同上 |
| `work_class` 未登记 | `invalid_input` | `<class> is not a registered work class; registered: …` | 同上 |
| 平台策略没给该 OA 登记 owner | `policy_unavailable` | `The platform policy registers no owner for <OA>` | 同上；`test_creation_refuses_without_owners_in_the_platform_policy` |
| 平台策略形状不对：根不是映射，`registered_operating_area_refs`、`registered_operating_area_work_classes` 不是字符串列表（含 null），`operating_area_owners` 不是 OA 到 Agent 的映射 | `policy_invalid` | `The platform policy field <field> is malformed: …`；三个列表字段与根的形状校验与 `record_affiliation` 共用，`operating_area_owners` 只由 exploratory 校验（`record_affiliation` 不读它） | `test_a_malformed_policy_refuses_creation_as_invalid` |
| 没有平台策略（无账本的 SQLite 事实库） | `policy_unavailable` | `Exploratory work needs the platform policy that registers operating-area owners` | `test_creation_refuses_without_owners_in_the_platform_policy` |
| OA 的 owner 不是调用者 | `authority_denied` | `<OA> belongs to <owner>; only its current owner creates, starts or takes over exploratory work on it` | `test_creation_refuses_without_an_owned_registered_area` |
| `owner` 字段不是调用者 | `authority_denied` | `Exploratory work is created by its owner for itself` | 同上 |
| `why`、`what` 里点名了别的归属（如结果 ref） | 归属观察的原因码 | 归属冲突原文，后接 `The WI's why and what must not name another affiliation` | 同上 |
| 调用者在该 OA 已有在办 exploratory | `domain_conflict` | `<agent> already has exploratory work <WI> in progress on <OA>; finish or terminate it first` | `test_one_in_progress_exploratory_per_agent_per_area` |

## 2. OA 归属

- 内核读平台策略（生产账本 `.harness/platform-epoch.yaml`）的 `operating_area_owners: {<OA>: <agent>}`。它是共享仓 `ssot/operating-areas.yaml` 中 `status: active` 条目 `owner` 的快照，与 `registered_operating_area_refs` 同一途径同步；内核只读取它，生产策略的登记见第 10 节。
- 只有 OA 的现任 owner 能为该 OA 建草稿、开工、重开、接管和换会话进入（第 8 节）。owner 在草稿期间改给别的 Agent 后，原草稿开工被拒；新 owner 可以在该 OA 建自己的草稿并开工。（`test_owner_change_moves_the_area_to_the_new_owner`）

## 3. 每 Agent 每 OA 至多一个在办

- 在办指状态不是 completed、terminated（草稿、进行中、移交中、已停都算）。按 OA 判：读该 OA 上所有 exploratory WI 的账本，以重放出的现任 owner（有持有者取持有者的 Agent，否则取定义的 owner）与调用者比对。（`test_one_in_progress_exploratory_per_agent_per_area`；`test_start_checks_area_ownership_and_uniqueness_again`）
- 同一 Agent 在自己名下的另一个 OA 可以另建；终止后该 OA 可再建。（`test_one_in_progress_exploratory_per_agent_per_area`）
- 建草稿、开工与第 8 节的进入会话入口都校验，同一写事务里读：生产账本里每个 exploratory WI 在 `.harness/core/exploratory/<sha256(OA)>/` 下留一条认领，校验时把该 OA 的认领前缀和每个被读到的 WI 账本登记为本次决定的依赖；并发提交使依赖变化时，后提交者得到 `ledger_conflict`，用同一请求重试即按新事实重判。SQLite 事实库在整个写事务里持锁。（`test_concurrent_creation_on_one_area_is_decided_again`；`test_concurrent_start_reads_the_area_claims_as_dependencies`）
- 内核没有在本事务读该 OA 时，这些入口一律拒绝（`domain_conflict`，`The kernel did not read this operating area's exploratory work in this transaction`）。（`test_start_checks_area_ownership_and_uniqueness_again`）

## 4. 开工

`start_work {}` 开 exploratory 草稿，须同时满足：

1. 调用者是草稿的 owner（原有规则）且是 OA 的现任 owner（第 2 节），该 OA 上没有调用者的其他在办 exploratory（第 3 节）。（`test_owner_change_moves_the_area_to_the_new_owner`；`test_start_checks_area_ownership_and_uniqueness_again`）
2. input 为空；带 `graph_revision` 拒绝（`invalid_input`，`Exploratory work has no plan graph; start it with input {}`）。（`test_start_needs_the_humans_approval`）
3. 带人类批准，与 standard 的 `adopt_plan`、`revise_plan` 同一机制：execute 的顶层 `human_input_ref` 是人类批准开工的消息，Host 把它绑定到本次 `start_work`、本 WI、本 input（`approved_intent`、`approved_input_digest`），内核按该绑定核对。原生会话里 Host 按读回的 WI 类型，只对 exploratory 开工（及第 9 节的完成）还要求它是本会话最新的人类消息，所以人类其后发的任何消息（如「先别开工」）都使旧批准失效；lightweight、standard 开工带的 `human_input_ref` 仍走原有 Host 路径，不做这项检查（`test_only_an_exploratory_start_needs_the_latest_human_message`）；外部入口（ChatGPT Web 等）用它已有的平台结构化确认，确认须覆盖这条 `start_work` 命令。没有批准、Agent 自己的来源、批准的是别的 intent、WI 或 input，均拒绝（`source_invalid`，`Starting exploratory work needs the human's approval: pass the human's latest message approving this start as the top-level human_input_ref of start_work`）；批准已被更新的人类消息取代时，Host 在提交前拒绝（`source_invalid`，`Command is not the latest native human input: …`）。（`test_start_needs_the_humans_approval`；`test_a_later_human_message_withdraws_the_start_approval`；`test_external_entry_starts_with_its_platform_confirmation`）

开工写 `WorkStarted {principal, source}`，`source` 是这条人类消息的 sha256，重放后记在 `exploratory.start_source`。（`test_creation_and_start_events_reuse_the_standard_shapes_and_replay`）

## 5. 切换与斜杠入口只读进入

Relay 的斜杠入口对 exploratory 草稿一律只读进入，不构造 `start_work`：人类 `/wi switch WI`、Agent 的 `request_switch` 经 Relay 进入、人类 `/wi WI` 与 `/wi continue WI`。进入后草稿仍是草稿，没有开工来源；切换读回显示进入未提交。没有专门的开工斜杠命令，开工只走第 4 节。（`test_human_switch_enters_an_exploratory_draft_read_only`；`test_agent_switch_enters_an_exploratory_draft_read_only`；`test_human_slash_continue_reads_an_exploratory_draft_only`；`test_no_slash_command_starts_exploratory_work`）

Relay 用量归属沿用现有开工路径：开工由 Agent 经 execute 提交，Relay 不参与；agy 会话没有 `pulse_work_item`，它的用量绑定只随 `/wi WI`、`/wi continue`、`/wi switch` 与 rollover 建立，Agent 自行提交的开工（lightweight、standard 亦然）不建立 agy 绑定。本片不改这一现状。

## 6. 意图指南

`inspect --view guide --intent create_draft` 同时说明两类草稿：不带 `profile` 为 standard；带 `profile: "exploratory"` 时 `operating_area`、`work_class` 必填、验收可为空，另给可执行的 `exploratory_example` 与 exploratory 的拒绝提示。standard 草稿仍拒收这三个字段（`Unsupported business input field: …`）。`start_work` 的指南写明 exploratory 的 `human_input_ref` 要求与其他人类批准相同。（`test_guide_describes_exploratory_creation_and_its_start`）

## 7. 事件形状

建草稿在一个决定里写三条事件：

1. `WorkItemCreated {definition, profile: "exploratory", source, created_at, main_only: true}`：键与 standard 草稿相同，`definition` 的键也相同。
2. `ExploratoryAreaBound {operating_area}`：新增事件。
3. `AffiliationRecorded {record, source}`：`record` 的键与 `record_affiliation` 写的相同（`schema_version`、`work_item_id`、`admission_ref_type: "operating_area"`、`admission_ref`、`operating_area_work_class`、`decided_by`、`reason`、`decided_at`），`record.work_item_id` 是本 WI；`source` 是 `{"kind": "exploratory_creation", "sha256": <创建来源>}`。

另一个账本客户端从创建重放到开工，状态与写入端一致。（`test_creation_and_start_events_reuse_the_standard_shapes_and_replay`）

已发布的旧内核读到 `ExploratoryAreaBound` 时以 `journal_reader_upgrade_required` 拒读，不会把 exploratory WI 当 standard 重放。（`test_released_reader_refuses_exploratory_journals`）

## 8. 控制入口

执行权只在 exploratory 的现任 owner（有持有者取持有者的 Agent，否则取定义的 owner）的会话之间移动。

- `reopen_work`（`nodes: []`）、`assume_control`、`continue_here`、`accept_transfer`，以及预留移交的 `rollover`、`prepare_rollover`、`request_rollover`，在同一写事务里按第 2、3 节校验：调用者须是 OA 的现任 owner，且该 OA 上没有调用者的其他在办 exploratory（本 WI 不计）。重开与接管把 owner 改为调用者，所以按调用者这个新 owner 校验。（`test_takeover_and_reopen_refuse_a_second_in_progress_work_on_the_area`；`test_reopen_from_stopped_by_another_agent_checks_the_new_owner`）
- 预留移交在清空持有者之前校验：OA 已改归别的 Agent 时，原持有者的 `rollover`、`prepare_rollover`、`request_rollover` 都被拒（`authority_denied`），WI 仍为进行中，持有者、代次与授予的范围不变。已预留的移交在 `accept_transfer` 时再校验一次。（`test_handover_is_refused_before_it_releases_the_holder`；`test_a_reserved_handover_is_checked_again_on_acceptance`）
- 并发：接管与同 OA 的建草稿同时提交时，后提交者得到 `ledger_conflict`，同一请求重试按新事实重判。（`test_concurrent_takeover_and_creation_are_decided_again`）
- 从 stopped 由另一个 Agent 重开：原 owner 已不是 OA owner 时被拒（`authority_denied`）；新 owner 名下另有在办时被拒（`domain_conflict`）；否则重开成功，owner 与持有者都是新 owner。（`test_reopen_from_stopped_by_another_agent_checks_the_new_owner`）
- `rollover` 的目标、`accept_transfer` 的调用者必须是现任 owner，否则拒绝（`authority_denied`，`Exploratory work moves only between sessions of its owner <agent>`）；同一 Agent 的另一会话可以接手，接手后仍为进行中。（`test_execution_moves_only_between_the_owners_sessions`）
- `continue_here` 把进行中的 exploratory 移到同一 Agent 的另一会话；别的 Agent 照原规则被拒。（`test_continue_here_moves_started_work_to_another_session_of_its_owner`）
- 开过工的 exploratory 重开或接管后回到进行中；从未开工的（没有 `exploratory.start_source`）重开后仍是草稿，没有持有者。重开的三种起点（terminated、stopped、completed）都清掉终态，持有者是调用者。（`test_reopen_and_takeover_resume_started_work_and_keep_a_draft_a_draft`；`test_reopen_from_stopped_by_another_agent_checks_the_new_owner`；`test_completion_needs_human_confirmed_criteria_and_matching_evidence`）
- `stop`、`request_switch`、`request_rollover`、`prepare_rollover`、`rename_work`、`add_requirement` 不再被 exploratory 拒绝，按各自原有规则处理。（`test_other_session_and_definition_entries_take_their_usual_rules`；`stop` 见 `test_reopen_from_stopped_by_another_agent_checks_the_new_owner`）

## 9. 补验收与完成

- 补验收用 `amend_definition`（或 `add_requirement`），与其他 WI 相同，须人类批准；Agent 自己的来源被拒（`source_invalid`）。（`test_completion_needs_human_confirmed_criteria_and_matching_evidence`）
- exploratory 用 `complete_lightweight` 完成，规则与 lightweight 相同：持有者提交，带人类验收消息作 `human_input_ref`；`record_ids` 须恰为本 WI 全部带产物的 `WorkRecorded`，`acceptance_refs` 须恰为 `AC-1`…`AC-n`，不匹配被拒。验收为空时被拒（`domain_conflict`，`Exploratory work without acceptance criteria cannot complete: add them with amend_definition (the human confirms), or terminate it`）。（`test_completion_needs_human_confirmed_criteria_and_matching_evidence`）
- exploratory 完成还须 `evidence {"AC-n": [record_id]}`，逐条把验收项对到证据：每个验收项至少引一条记录，引的都是本 WI 的 `record_ids`，每条记录至少被一个验收项引用。缺 `evidence`（`invalid_input`）、某项无证据（`<AC-n> has no evidence`）、未知验收项（`<ref> is not a criterion of this WI`）、无效记录（`<record> is not a completed work record of this WI`）、记录未对应任何验收项（`<record> is evidence of no criterion; cite it under the criterion it meets`）均拒绝（后四种 `domain_conflict`）。内核校验对应关系完整，写进完成事件；lightweight 完成不收 `evidence`（`Unsupported business input field: evidence`）。（`test_completion_needs_human_confirmed_criteria_and_matching_evidence`；`test_lightweight_completion_takes_no_evidence`）
- 人类验收的是 Agent 展示过的那份对应关系，由人类明确回复确认码来批准，只经会话本身，不另设通道；检查在 `harness_rewrite/human_code.py`，与第 14 节发起项目共用。
  - 预览块：确认码为 `accept-<12 位十六进制>`（WI ID 与 `evidence` 规范化后摘要的前 12 位，同一验收项内记录的先后不计）。内核把对应关系渲染成一个围栏块：首行 ```` ```pulse-confirm ````，接着 `code: <码>`、`WI: <WI>`，再每个验收项一行 `AC-n: <记录, …>`（记录排序；字段里的换行显示为 ⏎），末行 ```` ``` ````。原生会话里不带 `human_input_ref` 的 exploratory `complete_lightweight` 不写账本，回答 `status: needs_confirmation`（错误码同名），原文给出这个块和人类该回复什么；不带人类来源直接交给内核时，内核以 `source_invalid` 拒绝，原文同样给出这个块。
  - 人类回复什么：Agent 把块原样贴给人类，人类回复确认码本身，或「确认」「同意」「approve」加确认码（去掉首尾空白后整条消息须恰为这些形式，大小写不计）。回「不 <码>」「<码>?」「先别，<码>」、带其他文字或不带码的回复一律不算验收（`source_invalid`，`The human's latest message is not an explicit approval of this evidence mapping …`，原文附块）。
  - Host 检查：这条人类消息须是本会话最新的人类消息，其后又有人类消息时被拒（`source_invalid`，`Command is not the latest native human input: …`）；Host 从原生会话记录读出这条人类消息之前、上一条人类消息之后 Agent 的可见回复（不含思考、工具调用与子代理），只读其中的 `pulse-confirm` 块，块外文字一律不看：须恰有一个块，块的 `code:` 行等于按本次提交的 WI 与 `evidence` 算出的码，其余各行与本次提交的渲染逐行相等（只容许行尾空白不同），多行、少行或改动一行都被拒（`The ```pulse-confirm block you showed differs from this evidence mapping …` 或 `… is for another evidence mapping`，原文附正确的块）。
  - 各运行时读 Agent 可见回复的位置：Claude Code 为 `assistant` 行的 `text` 段，Codex 为 `response_item` 中 `assistant` 消息的 `output_text`，Pi 为 `message` 行中 `assistant` 的 `text` 段，agy 为 `MODEL` 的 `PLANNER_RESPONSE`。
  - 外部入口（ChatGPT Web 等）不读会话记录，其平台结构化确认覆盖整条命令，`evidence` 在内：确认的是另一份对应关系时被拒（`… different content`），一致才通过。lightweight 完成的 `human_input_ref` 仍走原有 Host 路径，不做这些检查。
  - （`test_native_completion_binds_the_mapping_the_human_was_shown`；`test_only_an_explicit_reply_of_the_code_approves`；`test_each_runtime_reads_the_agents_visible_reply`；`test_external_completion_binds_its_confirmed_evidence`）
- 完成写 `WorkCompleted {record_ids, acceptance_refs, source_digest, profile: "exploratory", evidence, confirmation_code}`。Stats 导出把它计为人类验收的完成（`profile: "exploratory"`），ComputeCost 的产出表（`pulse_meter/outcomes.py`）把它记为 `wi_completed`，与 lightweight 相同。（`test_completion_needs_human_confirmed_criteria_and_matching_evidence`；`ComputeCost/tests/test_meter_outcomes.py::test_exploratory_completion_is_a_completed_wi`）
- 意图指南：`create_draft` 写明 exploratory 经 `amend_definition` 补验收后用 `complete_lightweight` 完成；`complete_lightweight` 写明适用 lightweight 与 exploratory，列出 exploratory 的 `evidence`，以及先不带 `human_input_ref` 调用取 `pulse-confirm` 块、原样贴给人类、人类只回确认码（或「确认 <码>」）的做法，和空验收、缺证据、未确认的拒绝。（`test_guide_describes_exploratory_creation_and_its_start`）

## 10. 失败关闭的入口

对 exploratory WI（草稿或进行中），以下 intent 一律拒绝，不写账本：`record_affiliation`、`revise_affiliation`（OA 建后不改）、`adopt_plan`、`revise_plan`、`promote_workflow`、`complete`、`assign_verification`、`acknowledge_verification`、`record_verification`、`record_review`、`waive_verification`、`revise_work`（没有计划图与验真候选），以及以 exploratory WI 为父的 `create_child`。错误码 `domain_conflict`，原文 `<intent> is not open for exploratory work; terminate_work stays available`。（`test_closed_entries_refuse_exploratory_work`；`test_closed_entries_refuse_through_the_kernel_and_termination_works`）

`terminate_work` 照常可用。（`test_closed_entries_refuse_through_the_kernel_and_termination_works`；`test_one_in_progress_exploratory_per_agent_per_area`）

生产启用前提：平台策略登记 `operating_area_owners`。未登记时 exploratory 建草稿以 `policy_unavailable` 拒绝，其余 WI 不受影响。

## 11. 兼容

- 不带 `"profile": "exploratory"` 的生命周期调用，输出逐字节不变（意图指南按第 6 节有意改变，不在此列）：`exploratory_baseline.json` 存着改动前内核对同一组调用（SQLite 与生产账本上的 standard、lightweight 建草稿与开工，带 `profile: "standard"`、带 `operating_area`、空验收的 standard 建草稿被拒，以及读视图）的回答，现内核回答须与之相等。（`test_calls_without_exploratory_answer_as_before`）
- 第 8、9 节只改 exploratory WI 的路径：lightweight、standard 的重开、接管与 `complete_lightweight` 拒绝原文不变；`WorkCompleted.profile` 取 WI 自身的类型，lightweight 仍写 `lightweight`。（`test_lightweight.py`、`test_workflow.py` 照常通过）
- 旧账本重放不变：`test_historical_replay.py` 照常通过；非 exploratory WI 的状态与读视图不增加任何键，项目页的状态块也不增加（`goal_map` 只在 exploratory 页上有）。（`test_project_page.py` 照常通过）

## 12. 摸索图

摸索图（Goal Graph）是 exploratory WI 的结构化数据，由内核校验、留版本、渲染进项目页；Agent 不提交 HTML。字段以 `explore-domain-map` 地图模板与 goal-graph v0.1.0 为起点，N06 对照 Goal Graph S2 再补。

- 写入：`write_goal_map {based_on, map}`，`map` 为整张图 `{stones, edges, next_steps, log}`：
  - `stones` 1–100 块，每块 `{id, text, purpose, status, round, falsifies, refs, result?}`：`id` 为 1–32 位字母、数字、`_`、`-`，图内唯一；`status` 取 `candidate`、`active`（在踩）、`stood`、`sank`、`retired`、`promoted`；`round` 为正整数；`falsifies` 为布尔，标这块是否用来证伪眼下最看好的想法；`refs`（出处）至多 10 条、不重复；`result` 可省。
  - `edges` 至多 300 条 `{from, to, note}`：两端须是字符串，且是图内两块不同的石头，同一对 `from→to` 只一条。
  - `next_steps` 至多 10 条 `{stone, text}`：`stone` 须是字符串，指向图内石头，每块石头至多一条。
  - `log` 至多 50 条 `{round, text}`。
  - 文本为单行可打印文字，去首尾空白后存；`result` 与日志至多 600 字，其余至多 300 字；整张图编码后至多 64 KiB。
- 谁能写：exploratory 已开工（有开工来源）、处于进行中，只由按当前代次持有它的会话写；不看资源范围的委托：持有者把资源委托出去后仍可写，拿到委托（含 `checkpoint`）的会话被拒（`authority_denied`）。草稿或未在进行中被拒（`domain_conflict`，`Write the goal map on started, active exploratory work`），同一 Agent 的其他会话被拒（`authority_denied`），非 exploratory WI 被拒（`domain_conflict`，`Only exploratory work has a goal map`）。写图不需要人类确认：每次写入都留一个版本，人类对石头的拍板见第 13 节。（`test_only_the_holder_of_started_exploratory_work_writes_its_map`；`test_only_the_holder_session_writes_after_it_delegates_its_scope`）
- 版本：每次写入记一条 `GoalMapWritten {version, map, author, written_at, record_id}`，版本号从 1 连续递增，历次版本都保留在 `exploratory.goal_maps`，读视图与重放得到同样的版本列表。写入的回答带新版本号与它相对上一版的差异。（`test_two_written_versions_read_back_and_the_page_lists_both`；`test_goal_map_versions_replay_from_the_journal`）
- 过期版本：`based_on` 写所读到的最新版本号（首版前为 0）；不等于当前最新版本时被拒，不写账本（`domain_conflict`，`The goal map is at version <N>, not <M>: read the latest version …`）。两路基于同一版并发写入（两个账本客户端交错），先发布者成功；后到者与内核其余写入一样，首次收到 `ledger_conflict`（`A decision dependency changed; retry the same original request`），用同一请求重试后按新事实重判，收到带最新版本号的上述 `domain_conflict`，图只有先发布的那一版。（`test_a_write_on_a_stale_version_is_refused`；`test_concurrent_writes_on_one_version_conflict_then_name_the_latest`）
- 校验被拒时指明对象：`stone <id>: …`、`edge <from>→<to>: …`、`next step for <id>: …`、`log entry #<n>: …`，错误码 `invalid_input`，图不变。连线端点或下一步所指不是字符串时同样以 `invalid_input` 拒绝，指明第几条连线或下一步（`edge #<n>: to must be a stone id`、`next step #<n>: stone must be a stone id`）。（`test_an_invalid_map_names_the_stone_or_edge`；`test_a_malformed_reference_is_refused_as_invalid_input`）
- 差异：逐项比较石头（按 `id`）、连线（按 `from→to`）、下一步（按所指石头）的全部字段，以及日志条目，报出新增、删除与每个字段的前后值；石头字段含文字、目的、状态、轮次、证伪、出处、结果，连线含说明，下一步含文字。次序在增删之外单独比较：对两版都保留的条目比相对次序，变了时，若该列表没有别的改动报「<列表>仅调序」，有增删或字段改动时另报「<列表>顺序调整」；石头的出处同样处理（「石头 <id> 出处仅调序」或增删之外的「石头 <id> 出处顺序调整」）。日志按多重集比较：同一条目第 k 次出现对上另一版的第 k 次出现，多出的次数报新增或删除。与上一版完全相同报「与上一版原文相同」；首版报「首版」。（`test_every_stone_and_edge_field_change_is_reported`；`test_additions_removals_and_log_changes_are_reported`；`test_reordering_only_is_marked_and_an_equal_map_says_so`；`test_reordering_beside_additions_is_reported`）
- 项目页：exploratory 的页以「摸索图」页签取代「计划节点」，先显示当前版本（版本号、作者、时间）与石头、连线、下一步、本轮日志，再按新到旧列出每个版本；每版可展开，含与上一版的对照和该版原样。页面状态块记当前版本号，换版后「自上次以来」列出「摸索图：第 a 版 → 第 b 版」。所有文字按纯文本转义，不生成链接。（`test_two_written_versions_read_back_and_the_page_lists_both`；`test_the_page_names_a_new_goal_map_version_since_the_last_page`；`test_map_text_renders_as_plain_text`）
- 意图指南：`write_goal_map` 写明字段、各项上限与整图 64 KiB 编码上限、只由持有会话写、`based_on` 的读法，以及过期版本、对象校验、未开工与并发 `ledger_conflict` 后同请求重试的拒绝；示例可在测试内核里原样执行。（`test_the_goal_map_guide_example_executes`；`test_the_goal_map_guide_states_its_limits_and_conflicts`）

## 13. 拍板

人类对摸索图上一块石头的决定（拍板）只由人类在 Agent 的 Relay 对话里发命令录入：`/wi decide WI vN STONE CONCLUSION`，依次是 WI、所见的摸索图版本号、石头 ID 与结论（可打印文字，至多 600 字）。`/wi help` 列出这条命令。（`test_help_lists_the_decide_command`）

- 路径：Relay 把 `/wi` 消息交给内核的 channel 入口，与 `/wi cancel`、`/wi label` 等相同；channel 从 Host 保管处读出这条消息，再以它为来源执行 `record_decision`。没有新增确认通道。（`test_a_human_decide_message_records_the_decision`）
- WI 写在命令里：命令须写明 WI，拍板记在所写的 WI 上，与处理时本对话绑定哪个 WI 无关（如其间有 `/wi switch`）。原消息在 Relay 收存时已不可变，首次执行与每次重投都得到同一个 WI。没写 WI、WI 不合法或缺少版本、石头、结论时，channel 拒绝（`invalid_input`，原文为用法 `Expected /wi decide WI vN STONE CONCLUSION: …`），重投仍得同一拒绝，不因此后的绑定改变。Relay 把内核的错误码和原文原样转给人类，不改写。（`test_a_decision_stays_on_the_wi_its_message_names`；`test_a_decision_without_a_wi_is_refused_with_its_usage_on_every_delivery`；`test_a_malformed_decision_keeps_the_kernels_code_and_usage`；`test_a_decision_naming_a_malformed_wi_answers_the_usage_on_every_delivery`；`test_a_decision_message_names_its_wi`；Relay `tests/native-work-item-command.test.ts` 的 `hands a /wi decide straight to the core and passes its refusal code and usage through`）
- 不要求是最新消息：`/wi decide` 自带 WI、版本、石头与结论，发出即是人类的决定。Relay 不以「之后又有人类输入」撤下它，Host 与内核也不核对它是否为对话里最新的人类消息；`/stop` 只停 Agent 当前这一轮，不撤回已发出的 `/wi decide`，人类要改主意就再发一条。（`test_a_decision_sent_before_stop_is_still_recorded`；Relay `tests/native-work-item-command.test.ts` 的 `runs a /wi decide the human sent even after /stop or a later message`）
- 同一石头按 Relay 的接收先后：Relay 收到每条人类消息时把接收时刻 `observedAtMs` 写进 Host 保管的记录（同一消息重投保留首次的值），每条拍板记下它（`observed_at_ms`）。同一石头上已有 Relay 更晚接收的消息所录的拍板时，较早接收的消息即使后到也被拒（`domain_conflict`，`A decision on <stone> from a newer message is already recorded; …`），不另记为历史拍板；别的石头不受影响。接收时刻取 Relay 所在机器的毫秒时钟，同一毫秒内的两条按处理先后记。（`test_an_older_message_never_decides_after_a_newer_one`；`test_an_older_message_arriving_late_does_not_override_a_newer_decision`）
- 内容取自消息本身：内核重新解析来源消息，要求它是 `/wi decide`，所写 WI 是本 WI，版本、石头与结论与输入逐字一致；解析时去掉边界空白。来源不是人类消息、不是 `/wi decide`、或与输入有一处不同，都拒绝（`source_invalid`，原文含 `/wi decide`），不写账本。（`test_the_decision_is_taken_from_the_message_itself`）
- 原文只在私有保管区：共享账本的拍板事件与项目页只存解析出的业务内容（事件所在的 WI、版本、石头、结论）、来源引用 `human_input_ref` 与来源原件的 sha256（`source`），不存消息原文。整条消息原文（含首尾空白）只留在 Host 属主独占的保管区：Relay 收存的 `human-inputs/<ref>.json`，以及内核按 `source` 的 sha256 存入的私有证据区；只有 Host 属主账户（运行 Relay 与内核的账户）能读，别的节点重放账本不需要也拿不到这些字节。（`test_the_message_stays_in_private_custody`；`test_a_human_decide_message_records_the_decision`）
- Agent 不能录：Host 只在 channel 入口带着这条消息的引用时放行 `record_decision`；Agent 经 MCP 或命令行 `execute` 调用，带不带人类消息引用都被拒（`authority_denied`，提示请人类发 `/wi decide WI vN STONE CONCLUSION`）。`write_goal_map` 的指南告诉 Agent：请人类拍板时给出填好 WI、版本与石头的完整命令。（`test_an_agent_cannot_record_a_decision`；`test_the_goal_map_guide_says_a_decided_stone_stays`）
- 同一条消息：Relay 重投同一消息时 channel 用同一请求号 `channel.<ref>`，读回已提交的原回答，不按此后的图重判，也不重复记；同一条消息以别的请求号再录被拒（`domain_conflict`，`This message is already recorded as the decision on <stone>`）。（`test_a_human_decide_message_records_the_decision`；`test_a_redelivered_decision_reads_back_its_committed_result`；`test_one_message_records_one_decision`）
- 前提：exploratory 已开工、处于进行中，否则拒绝（`domain_conflict`）；非 exploratory 被拒（`domain_conflict`，`Only exploratory work takes decisions on its goal map`）；命令须在现任 owner 的对话里执行，否则 `authority_denied`。（`test_decisions_need_started_exploratory_work_with_a_map`；`test_a_decision_is_recorded_only_in_the_owners_conversation`）
- 绑定所见版本：拍板绑定的内容是所见版本里这块石头的全部字段，以及指向它的下一步（没有则为空）。只有这份内容在当前最新版本里相同时才记下，记下的是所见版本的内容；不同时拒绝（`domain_conflict`，`Stone <id> or its next step changed after version <N> (now version <M>): read version <M> and decide again`）。只改了别的石头时照常记下。所写版本不存在（`domain_conflict`，`The goal map has no version <N>`，尚无图时同样）、石头不在所见版本（`invalid_input`，`stone <id> is not on version <N>`）都拒绝；命令缺版本、石头或结论时 channel 以 `invalid_input` 拒绝并给出用法。（`test_a_decision_binds_the_version_the_human_saw`）
- 当前版本号：人类在 Relay 发 `/wi status WI` 时，exploratory 的回复多一行「摸索图：第 N 版」，其下一行是可复制的命令「拍板：/wi decide <WI> vN <石头> <结论>」，WI 与版本已填好（尚无图时只有「摸索图：尚无」），读回的视图里带全部版本；项目页同样显示当前版本号。（`test_status_reads_back_the_goal_map_version`；Relay `tests/native-work-item-command.test.ts` 的 `shows the current goal-map version of an exploratory WI in its status reply`）
- 与改图并发：两个账本客户端交错提交拍板与改写或删掉该石头的写图时，后到者首次收到 `ledger_conflict`，同一请求重试后按先提交的那一版重判：拍板因石头已变被拒，或写图因石头已有拍板被拒。（`test_concurrent_decision_and_map_change_are_decided_again`；`test_a_map_change_racing_a_decision_is_decided_on_it`）
- 记录：`StoneDecided {decision_id, stone, version, conclusion, human_input_ref, observed_at_ms, bound, latest_version, decided_at, source, recorded_by}` 存进 `exploratory.decisions`，`latest_version` 是录入时的最新版本号。拍板不改摸索图，不产生新版本。（`test_a_human_decide_message_records_the_decision`）
- 已拍定与历史：最新版本里该石头与指向它的下一步仍等于绑定内容时显示「已拍定」，其中任一项改变即改作「历史拍板」。（`test_a_decision_turns_historical_when_its_stone_or_next_step_changes`）
- 项目页：摸索图当前版的石头表多一列「拍板」，显示每块石头最近一次拍板的状态、所见版本与结论；其下「拍板记录（新到旧）」列出全部拍板及来源消息的引用；历次版本里，使拍板改作历史的那一版的对照列出「石头 <id> 的拍板（第 N 版）改作历史」；页面状态块记每块已拍石头的状态，变化后「自上次以来」列出「拍板 <id>：已拍定 → 历史」。文字按纯文本转义。（`test_a_decision_turns_historical_when_its_stone_or_next_step_changes`）
- 录过拍板的石头不能从图中删除：删除它的 `write_goal_map` 被拒（`invalid_input`，`stone <id>: has a recorded decision and stays on the map`）。`write_goal_map` 的指南列出这条拒绝和修法：保留石头，改它的状态（如 `retired`、`sank`）使拍板改作历史，需要时请人类重新拍板。（`test_a_decided_stone_cannot_be_removed`；`test_the_goal_map_guide_says_a_decided_stone_stays`）

## 14. 发起项目与写回

exploratory 从摸索图上一块石头发起一个 standard 项目，项目结束后由 Agent 写一版摸索图把它结清。发起关系不是父子：项目没有 `parent`，按 standard 的规则自己规划、采纳、开工与收口；exploratory 也不是它的父（第 10 节对以 exploratory 为父的 `create_child` 照旧拒绝）。

- 发起：`launch_project` 不带 `work_item_id`，input 为 standard 草稿字段（`summary`、`why`、`what`、`acceptance`、`resources`）加 `origin {work_item_id, stone, version}`，不收 `owner`。建成 standard 草稿：`origin` 记 exploratory WI、石头与所见版本，`definition.owner` 取 exploratory 的现任 owner，业务归属当即登记为 exploratory 的 OA（`inherited_from` 为该 exploratory WI）。结果为 `{"created": true, "origin": {...}, "confirmation_code": <码>, "work_item_id": <项目>, …}`。原生命令行省略 `work_item_id` 时不填入会话绑定的 WI（与其他建 WI 的 intent 共用一个集合），代次按 `origin.work_item_id` 读取。（`test_launch_through_the_cli_binds_the_definition_the_human_was_shown`）读视图里项目多一个 `origin` 键，`parent` 为 null，exploratory 的 `children` 不含它。（`test_a_launched_project_is_a_standard_draft_on_the_exploratory_area_not_a_child`）
- 谁能发起：只有按当前代次持有该 exploratory 的会话，且 exploratory 已开工、处于进行中。别的会话被拒（`authority_denied`）；origin 不是 exploratory、或 exploratory 为草稿被拒（`domain_conflict`）。`origin.version` 须是整数（`true`、`1.0`、`"1"` 被拒，`invalid_input`），且是最新版本，否则拒绝（`domain_conflict`，`The goal map is at version <N>, not <M>: launch from the latest version`）；石头不在该版被拒（`invalid_input`）；石头不是 `active` 被拒（`domain_conflict`）。（`test_only_the_holder_launches_from_an_active_stone_of_the_latest_map`；`test_a_launch_version_is_an_integer`）
- 人类批准：人类批准的是 Agent 展示过的那次发起，规则与第 9 节完成确认相同（共用 `human_code.py`）。确认码为 `launch-<12 位十六进制>`（来源与项目定义规范化后摘要的前 12 位）。`pulse-confirm` 块在 `code:` 行之后逐行为 `exploratory WI: <WI>`、`stone: <id>`、`goal map version: <N>`、`summary: …`、`why: …`、`what: …`、每条 `acceptance <n>: …`、`resources: <a, b>`。原生会话里不带 `human_input_ref` 的首次调用不写账本，回答 `needs_confirmation` 与这个块；Agent 把块原样贴给人类，人类回复确认码本身或「确认 <码>」（「同意」「approve」同样可以），这条回复作为顶层 `human_input_ref`。回「不 <码>」「<码>?」「先别，<码>」、带其他文字或不带码的回复都不算批准；Host 只读紧前那条 Agent 回复里的块，块外文字（包括项目定义里引用的旧确认码）一律不看，块的码与各行须与本次提交完全一致，改动一行即被拒；这条人类消息还须是本会话最新的人类消息（均为 `source_invalid`）。外部入口不带引用得 `human_decision_required`，由平台确认覆盖整条命令，确认的是另一份来源或定义时被拒（`… different content`）。内核要求来源是人类消息、批准的就是这条 `launch_project` 及其 input，否则以 `source_invalid` 拒绝并附块，不写账本；`ProjectLaunched` 记下确认码。不查石头是否有拍板。（`test_launch_through_the_cli_binds_the_definition_the_human_was_shown`；`test_only_an_explicit_reply_of_the_code_approves`；`test_launch_through_the_host_needs_the_humans_latest_message`；`test_launch_needs_the_humans_approval`；`test_the_kernel_records_the_launch_confirmation_code`；`test_external_launch_binds_its_confirmed_command`）
- 一石一在办：同一石头上已有未结束（不是 completed 或 terminated）的项目时，再发起被拒（`domain_conflict`，`Stone <id>: project <WI> is in progress`）。两个账本客户端在同一石头上并发发起，后到者首次收到 `ledger_conflict`，同一请求重试按新事实被拒，只建成一个项目。（`test_one_stone_has_at_most_one_project_in_progress`；`test_concurrent_launches_on_one_stone_are_decided_again`）
- 发起认领：每个 `ProjectLaunched` 在生产账本留一条按 exploratory WI 分组的认领（`launched/<exploratory WI>/`）。读写 exploratory 的事务按认领读入它发起的每个项目的账本，读写项目的事务读入它的 exploratory 账本，两边都作为本次决定的依赖。同一石头上的两次发起、发起与把该石头改为非 active 的写图并发时，后到者首次收到 `ledger_conflict`，同一请求重试按先提交的事实重判：不会建成两个在办项目，也不会留下有在办项目却已不是 active 的石头。（`test_concurrent_launches_on_one_stone_are_decided_again`；`test_launch_and_a_map_change_race_without_two_projects_or_a_settled_busy_stone`）
- 读时叠加：内核不跨 WI 写。exploratory 的读视图 `exploratory.projects` 列出它发起的项目，每项 `{id, stone, version, status, business_progress, summary, round, outcome, pending}`，都是读时从项目自己的账本算出的：`outcome` 在项目结束后为 `{kind: completed|terminated, at, request_id}`，终止时另带 `termination` 与 `reason`，取自项目账本里最后一次完成或终止那条记录；未结束为 null。调用者读不到的项目只显示 `id`、石头、版本、状态、轮次与 `pending`，`summary` 为 null、`readable` 为 false，`outcome` 只留种类与时间；内核判定仍用完整的行。（`test_the_exploratory_view_shows_only_what_its_reader_may_read_of_a_project`）没有发起过项目的 exploratory 不带这个键，非发起的 WI 读视图也不带 `origin`。（`test_an_ended_project_waits_for_its_write_back`；`test_draft_without_acceptance_on_its_owners_area_is_created`；`test_calls_without_exploratory_answer_as_before`；`test_a_project_completed_through_its_entries_is_written_back`；`test_a_completed_project_shows_its_completion_from_its_journal`）
- 待写回：项目结束（completed 或 terminated）而摸索图尚未有一版写回它这一轮时，`pending` 为 true。写回用 `write_goal_map` 的 `written_back: [项目 WI]`：所列项目须正在待写回，否则拒绝（`invalid_input`，`project <WI>: not waiting for a write-back from this map`）；Agent 在同一版里自己定这块石头的状态，不抄结论，结局仍从项目账本读。该版记下 `written_back: [{project, round}]`，项目的 `pending` 回到 false，写回这次提交自己的回答里即为 false。标准项目经真实入口（采纳、领任务、交结果、验真、审核、`complete`）完成后同样待写回，写回后结清。（`test_an_ended_project_waits_for_its_write_back`；`test_the_write_back_response_reads_its_own_settlement`；`test_a_project_completed_through_its_entries_is_written_back`）
- 待写回期间：该石头不能再发起，同一石头的别的项目不能重开（`domain_conflict`，`… waits for its write-back …`）；待写回的项目自己可以重开，重开后不再待写回，再结束又待写回（按 `execution_round` 计轮）。（`test_write_back_excludes_launch_and_reopen_until_it_is_settled`）
- 改图约束：有在办项目的石头必须留在图上且保持 `active`，删除或改状态的写图被拒（`invalid_input`，`stone <id>: project <WI> is in progress, …`）；有待写回项目的石头在写回前不能删除。别的石头照常改。（`test_the_map_keeps_a_stone_with_a_project_in_progress`；`test_an_ended_project_waits_for_its_write_back`）
- 重开发起的项目：`reopen_work` 另查 exploratory：exploratory 已结束被拒（`… has ended; its projects are not reopened`）；石头已不在图上或不是 `active` 被拒（`stone <id> is <status>: write a map version that puts it back to active, then reopen`）；同一石头另有在办或待写回的项目被拒。修法是先写一版把石头改回 `active`、结清别的项目，再重开。（`test_reopening_a_launched_project_follows_its_stone`）
- 项目页：exploratory 页的「摸索图」页签在石头表下列出「发起的项目」：石头与版本、项目链接、状态（草稿、进行中、已停、移交中、已完成、已终止，待写回时加「待写回」）、结束时间。exploratory 页是一份共用文件，不论由谁的会话发布，都不含项目简介与终止原因，详情见各项目自己的页；以只读得到 exploratory 的读权查询，拿到的页面同样不含这些。项目页概览写「发起自 <WI> 的石头 <id>（第 N 版）」并链回 exploratory 页。发起、项目结束与重开都重绘 exploratory 页，状态与「待写回」随之更新；exploratory 页每次发布都在页面锁内重读当前视图，较早提交的写图稍后发布也不会盖掉新发起的项目。（`test_project_changes_redraw_the_exploratory_page`；`test_the_published_exploratory_page_shows_no_project_details`；`test_the_exploratory_view_shows_only_what_its_reader_may_read_of_a_project`；`test_a_late_map_page_does_not_hide_a_new_project`；`test_a_completed_project_shows_its_completion_from_its_journal`）
- 事件：发起写 `WorkItemCreated {profile: "standard", main_only: true, …}`、`ProjectLaunched {work_item_id, stone, version, source, confirmation_code}` 与 `AffiliationRecorded`（`source` 为 `{"kind": "launching_work_item", "work_item_id": <exploratory WI>}`）。已发布的旧内核读到 `ProjectLaunched` 以 `journal_reader_upgrade_required` 拒读。（`test_released_reader_refuses_launched_projects`）
- 意图指南：`launch_project` 写明 `origin` 的三个字段、先不带 `human_input_ref` 调用取 `pulse-confirm` 块、原样贴给人类、人类只回确认码（或「确认 <码>」）、这条回复作为 `human_input_ref`，以及版本过期、石头非 active、在办或待写回的拒绝与修法；`write_goal_map` 的可选字段写明 `written_back`。（`test_the_launch_guide_and_the_write_back_field`）

## 15. 后续片

换会话提示与 Relay 往返在后续片实现，届时补写本文。
