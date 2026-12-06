# Stats：Oikos 平台概览与自动任务卡片

状态：已实现。
关联：WI300、WI825、PULSE #595；不扩展 ComputeCost 计价或 SCL 执行权。
本设计替代旧“未闭环事故 / 监控待修复”产品方向；当前运行基线见[统一基线](stats-query-dashboard.md#已证基线与边界)。

## 1. 用户结果

打开原 420×580 点面板，首屏一类用途一行，不展开就知道哪一类有失败或待核对、是哪几个任务；
展开一类，能看出每个任务在哪运行、什么时候做、最近做了没有、本期状态如何（布局见第 5.1 节）。
平台资源按需查看，不把旧探针停用当业务失败。
用途分组、任务和 Oikos 详情首次打开均收起；用户展开或收起后，普通刷新不打断阅读。

## 2. 布局冻结

保持现有仪表盘四个总览、日期切换、成本表和后续卡片的位置；本轮不重排其它区域。
顺序必须是：

1. 仪表盘标题与今日/本周/本月选择器。
2. 平台运行 / WI 数 / PR 数 / 总成本的总览行。
3. `▸ Oikos 平台概览`（新增，默认收起）。
4. 配额行：Codex、CC、GROK，Antigravity 每组一行。
5. “要你出手”与“在办”（在办替代原“在飞项”），规则见 `stats-presentation.md`。
6. `自动任务`（替代原“未闭环事故”）。
7. 产出与成本表。

Oikos 展开后复用现有五个计算节点的磁盘、可用内存、swap、可写性、inode、Runner
实际/预期状态，以及真实异常、处置送达状态、采样时间和有效期。保留原指标与含义，
不另造一份资源统计，不把正常高 swap 或按安排停用的 Runner 判为故障。
折叠标题可附一句“资源正常 / 有资源异常 / 数据待更新”，不常驻五台机器的读数。
Oikos 是当前资源视图；切换本周/月不把此刻健康扩写成历史期间全程健康。

## 3. 精选服务

这是面向用户的服务目录，不是“所有 cron”列表。选取标准：用户明确点名、直接交付
给用户，或直接支撑 S1/S2/S3 的运行复核。没有近期可靠运行证据也保留用户明确需要
的条目，尚未恢复时显示灰色“暂停待恢复”；源不可读仍为橙色待核验。
单项启用后独立转入执行/结果状态，不受其它任务仍暂停影响。不筛掉目录中的暂停任务。
服务、负责人与约定结果以服务映射目录（第 3.1 节）为准；计划以各节点已加载的实际定义为准，本文不另列。

“每日早报”现行只有 06:15 一个任务（`aki-19dad28dcce`），旧 07:00 投递任务（`aki-19da9ee9105`）登记为已退役。
“S1 周复盘”现行为 Amanda 登记的周日 18:00 任务（`amanda-s1-weekly`），旧周日 16:00 定义（`amanda-19dc81d7811`）
登记为已退役，它的未核销轮次留在本行历史，不另起一行，也不因接替而核销。
`@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_s1_weekly_reads_the_registered_job_and_ken_wakes_are_content`
一项服务有多个技术阶段时只占一行，展开后分别展示各阶段；服务状态由最弱的阶段决定：
已证失败、待核验、执行中、未到计划或上轮按时而本轮执行中、已完成依次优先，同级按任务 id 与节点名取定，
与目录或来源里的排列顺序无关。已执行但没有自身结果检查的本地成稿阶段，只在目录为它写明
`proven_by`（同服务的投递阶段）且该阶段已送达时算完成，不从投递模式推断。
其余任务按各自原有承诺判定，不能因为属于同一 Agent 就随意合并或互相核销。
S1 日巡参考计划包含六个时点；一次刷新成功只能称“最近一轮已刷新”，不能称当天
全部工作完成。周任务以本周和下次有效计划为准，不因为今天没有运行而报警。

### 3.1 服务映射目录

`Stats/exporter/config/automation-tasks.json`（`pulse_stats_automation_catalog/v2`）是唯一的服务映射，
不是第二份可执行计划：

- `services`：稳定的服务 id、名称、负责人、约定结果和各阶段。阶段写实际任务编号 `job`，可写
  `owner`（缺省取服务负责人）、`label`、`skip`（有据静默的状态文字与需告警的摘要规则）、
  `proven_by` 和 `unproven`（本阶段完成还需要、但没有任何生产者回执的条件）。`retired` 列出已退役的
  任务编号及接替者。
- `families`：按任务 id 规则折叠成一行的同类任务（收件箱巡检、PR 审核派发、合同投递），写明 id 规则、
  展开标签、收入方式（`named`：凡 id 匹配即收入，负责人与 id 前缀不符算冲突；`permitted_own`：只收
  负责人与前缀一致且已许可的任务）和各状态文字。新增同类任务按规则自动归位，不逐个加代码。
- 目录加载前做映射校验，有差异即拒绝并逐条写明：服务或家族 id 重复、同一任务映射到两个服务、
  服务阶段又落入家族规则、`proven_by` 指向本服务外、跳过规则无效。
- 目录摘要随各节点快照上报；读取器与生产者摘要不同即视为版本不一致，该节点来源不计入。改目录须三个节点同版上线。

投影对照实际来源，把差异逐条写进行的 `mapping` 与原因，不改业务开关来整理显示：

- 同一任务在多个节点同时启用（列出节点）、负责人与目录不符（写目录值与节点实际值）：橙色“运行归属冲突”。
- 已退役任务仍在某节点启用：橙色“映射待核对”；已退役任务不再单列为新增任务。
- 目录登记的任务未在任何可读节点配置：写“未在任何节点配置”；全部阶段都未启用时仍按暂停安排显示。
- 已启用但执行登记缺失、未许可或负责人不符：全部阶段如此时显示灰色“未获许可”并写明缺哪条登记，
  部分阶段如此时显示“部分阶段未启用”；Stats 不自动登记。
- 迁移：旧节点停用、新节点启用时按新节点判定本期，旧副本的未核销轮次保留在历史。
- 未归入目录的任务单列时 `mapping` 写“未归入服务目录”。

### 3.2 共享检出跟随 main、协作收件箱巡检与 PR 异构审核派发

以下服务行同样来自服务映射：

- “共享检出跟随 main”：`pulse-four-end-sync`，按通用规则判定；跳过摘要含 blocked/failed 时为橙色“同步受阻（已告警）”。
  该轮失败、同步受阻，或上一轮失败而本轮待核验时，原因逐条写出挡路的节点与仓库。各节点读取器只读导出本节点的 four-end-sync
  回执（账户目录下 `.local/state/four-end-sync/latest.json`）为 `checkout_sync`：写入时刻、每个仓库的 repository、status 和 Git 原文 reason，
  受阻仓库另带同步脚本算出的 `blocked_paths`（挡在路上的本地改动，每项 path 与 kind：tracked 为已跟踪文件的改动，untracked 为未跟踪文件；
  全回执合计至多 64 项、4000 字，按原顺序整项保留，截掉或脚本已截断时带 `blocked_paths_truncated`；不是列表、为空或任一项不合格则整项不导出，
  脚本另写的 `path_hex` 不导出），以及回执顶层的 `relay_run_id`（不超过 128 字的文字，否则不导出）。
  回执只在 `relay_run_id` 等于该轮回执的 `runId` 时才算该轮的：Relay 以环境变量 `RELAY_JOB_RUN_ID` 把运行号交给 gate，
  同步脚本从环境读取小写 UUID 写进各节点回执。手动入口与其它轮次写同一个文件，且各节点只锁本节点，写入时刻落在该轮之内也证明不了归属；
  不带运行号或运行号不符的节点不点名、不给路径，原因写“挡路原因待核验：<节点> 最近的同步回执不带该轮运行号，不能确认属于该轮”。
  回执缺 `relay_run_id` 时无法确认来源（手动运行、旧版脚本、Relay 未注入、编号格式无效都会如此），一律按此显示待核验，不会误点名。
  运行号只走环境变量（SSH 命令以 `/usr/bin/env RELAY_JOB_RUN_ID=<id>` 开头），不加命令行参数，旧版脚本忽略它照常同步；
  PULSE 与同步脚本上线不分先后，三个节点先后快进期间，未快进的节点回执不带运行号与 `blocked_paths`，显示待核验。
  路径只从 `blocked_paths` 读：同步脚本按 Git 的 NUL 分隔路径清单（`diff --name-only -z`、`ls-files -z`）以原始字节算出，
  不从 Git 的提示文字里认；path 是合法 UTF-8 时的原名，非 UTF-8 字节显示为 U+FFFD。Stats 只用 path 显示与按工作区前缀认 Agent：
  按 Agent 与改动类型汇总，点名全部挡路 Agent，ownermac 读取器读本机 Coevolution 检出的 `ssot/registry.yaml`
  （`agents.*.workspace`，两个 Agent 登记同一目录时都不认），随来源文档带出 `agent_workspaces`；
  写“<节点> · <仓库>：<Agent> 工作区的未提交修改/未提交文件与 main 冲突（路径，最多三个）”，认不出的路径合成一组“未登记的改动”，
  登记读不到写“归属不可读的改动”。路径整条显示在一行里：换行、制表、行或段分隔符等控制与格式字符写成 `\n`、`\uXXXX` 这样的转义，
  “ | ”与 Git 提示措辞照原样。清单被截断时写“路径清单被截断，可能还有其它挡路改动”。
  本地提交未推送、分叉、拉取失败、不在 main 等脚本自己的原因各译成一句；其余受阻（旧版脚本的回执，或没有本地改动可解释的拒绝）
  不解析 reason，一律写“<节点> · <仓库>：挡路原因待核验：回执没有结构化的挡路路径，无法确认是哪些文件、归谁”。
  回执读不到的节点写明；旧读取器不导出 `checkout_sync`，该节点不写，原因照旧。Stats 只读回执与登记，不改任何检出。
  `@anchor test Stats/exporter/tests/test_automation.py :: CheckoutBlockerTests.test_every_name_is_shown_whole_on_one_line`
  `@anchor test Stats/exporter/tests/test_automation.py :: CheckoutBlockerTests.test_a_receipt_without_the_list_names_nobody`
  `@anchor test Stats/exporter/tests/test_automation.py :: CheckoutBlockerTests.test_a_manual_or_other_rounds_receipt_is_not_this_rounds`
  `@anchor test Stats/exporter/tests/test_automation.py :: SyncReceiptEndToEndTests.test_this_rounds_receipt_names_every_blocker`
  `@anchor test Stats/exporter/tests/test_automation.py :: CheckoutBlockerTests.test_an_older_reader_without_the_receipt_shows_as_before`
- “协作收件箱巡检 · N 个 Agent”：所有 `<agent>-collab-inbox` 任务按名称规则合成一行，
  新开的 Agent 收件箱自动归入，不再显示为“新增任务”。N 是可执行的收件箱任务数。
  每个可执行成员的当前轮次都有完成回执或约定的跳过凭据，或本轮在执行窗口内而前轮按时（7.1 节），才显示最近一轮北京时间与“全部按时”，原因与展开都不再重复。
  启用后第一轮尚未到点的成员（“未到时间”）没有可按时的轮次：没有其它问题与执行中的成员时，整行绿色，全部成员如此写“未到时间”，
  部分如此写“<成员> 未到时间”或“N 个 Agent 未到时间”（审核派发写“N 项未到时间”），原因写这些成员启用后第一轮尚未到点。
  “未到时间”须经 7.1 节确证首轮未到；确证不了的成员是待核验，不算未到时间。
  `@anchor test Stats/exporter/tests/test_automation.py :: ReviewDispatchTests.test_members_before_their_first_slot_are_due_not_on_time`
  `@anchor test Stats/exporter/tests/test_automation.py :: CollaborationInboxTests.test_a_long_plan_beyond_the_projection_is_to_be_checked_not_due`
  有 Agent 失败（红）或未按时、结果待核验、
  归属冲突（橙）时，折叠行写 Agent 名或个数，展开只列这些 Agent 及其状态；前轮未证按时的成员正在执行
  不算未按时，也不算按时：没有其它问题而有这类成员时，整行橙色“执行中”，原因写这些成员本轮尚无回执。本轮被调度器拦下而未运行的成员（灰）也不算按时：只剩这类成员时整行灰色，写“<成员> 未获许可”或“N 个 Agent 未获许可”（审核派发按任务计，写“N 项未获许可”）。
  未启用的 Agent 单列一行“未启用：…”。节点来源不全时写“来源待核验”。
  多个 Agent 有问题时，原因按各自状态分类计数：只有红色结果称“有失败证据”，其余称“证据待核验”；
  全部同一状态时写该状态及原因，不把配置待核验说成未按时或失败。
- “协作合同投递 · N 个 Agent”：只承载对话的节点上，已许可、owner 与 id 前缀一致的 `<agent>-collab-deliver`
  合成一行，规则同收件箱巡检；投递 gate 无待投合同时按约定跳过。未许可或 id 前缀与 owner 不一致的
  投递任务按下段通用规则单列。没有这类任务时不出现这一行。
- 协作合同不再挂在这一行下面，统一在“在办”看板显示（见 `stats-presentation.md`）。
- “PR 异构审核派发 · N 个 Agent”：已许可、owner 与 id 前缀一致的 `<agent>-pr-review-codex` /
  `<agent>-pr-review-cc` 合成一行，规则同收件箱巡检；N 是 Agent 数，问题按任务计数，展开写
  “<Agent>（codex / cc）”。派审 gate 跳过（PR_REVIEW_SKIP）算按时；gate 通过或派发成功不称代码
  审核已完成。没有已许可的审核派发任务时不出现这一行。

执行登记自 2026-10-19 起只登记具名任务；旧的交接派发与资源告警条目已在两个节点删除，
卡片不再为非 `job:` 条目生成行。没有服务行的其它任务都按任务定义的 `name`（缺省为 id）单列一行，
`expectation` 为空：已许可的按通用规则判定本轮结果；已启用但未许可的显示灰色“未获许可”，直到登记；
调度器因缺许可拦下的轮次（`reasonCode=automatic_paused`）同样是“未获许可”；已停用的不显示，
仍有未核销轮次时显示灰色“已停用”。缺许可、撤销许可和停用都不核销此前轮次，历史照第 7.2 节列出。

## 4. 明确不进入默认卡片

- 每小时 dispatcher、夜巡中间步骤、重复取数、缓存/日志清理、同步与元监控。
- Duke 投入账日快照、周六主动收扫、Pulse S1 周报早核验：默认不各占一行；有已证
  业务关联时放到对应任务详情，不根据任务名推定必需依赖，也不另算一次交付。
- Hestia 每 30 分钟异常分流：不另起一个“探针”条目；已有事实可进入 Oikos 日检
  的处理详情，不能把一次分流成功冒称资源异常解决。
- 已停用的 Aki 夜巡、Aki 周复盘、Hestia 旧周复盘、Ken/S4 周复盘、Hume/S5 周报、
  Hume 内部机器账、Reeve 旧每日夜巡及一次性历史唤醒：不按“代码还在”自动复活。
- 家居设备开关等家庭自动化不在这张 PULSE 重点协作卡片铺开。

不进入卡片不是删除或停用业务任务；也不把只读 UI 设计当作启用旧 cron 的授权。

## 5. 首屏、折叠行与四色

示例为版式说明，不是当前运行结果。首屏用途全部收起：

```text
自动任务  34 项 · 6 类
1 项失败 · 10 项未激活
已读 3/3 个节点的任务来源 · 11-24 13:55 读取 · 北京时间
› 资讯交付                                        ● 9 项
› 巡检与异常处理                                  ● 2 项
› 睡眠与整理                    ● 3 项 · 1 失败：Hypnos 睡眠代谢
› 报告与复盘                                      ● 6 项
› 同步与协作保障                                  ● 4 项
› 未激活                  ● 10 项 · 4 暂停待恢复 · 6 未获许可
```

展开一类才出现四列表头与任务行：

```text
        任务            执行计划   最近结果   本期状态
⌄ 睡眠与整理                    ● 3 项 · 1 失败：Hypnos 睡眠代谢
  › ownermac            每日       11/24      ● 执行失败
    Hypnos 睡眠代谢     04:30      04:50
  › ownermac            一次 11-25 —          ● 未到时间
    Hypnos 夜跑复核     08:30      无结果
```

颜色只表达实际运行结果：没在运行（暂停待恢复、未获许可、已停用）一律灰色，归入“未激活”；
已定性的长期平台缺口（无生产者回执的 `unproven` 条件、未配结果检查）以一句话写进本行 `reason`，展开可见，
颜色按其余已证结果判断，不长期占用橙色。
任务名保持普通文字，状态文字用四色；不叠加彩色大卡片、机器路径、技术 job ID、
堆叠次数或默认展开的长错误。颜色必须和文字一起表达，不能仅靠颜色。

| 颜色 | 允许的简短状态 | 语义边界 |
| --- | --- | --- |
| 灰 | 暂停待恢复、未获许可、已停用 | 本轮没有执行；不是失败也不是正常 |
| 绿 | 已送达、文档已送达、本轮已核验、部分已核验、已执行 · 未核验、已唤醒、未到时间、本轮跳过（有据）、上轮按时 · 本轮执行中、上轮按时 · 本轮排队中 | 本轮按时执行且已证结果通过；未到时间不表示已经交付，跳过须有有效跳过依据；本轮执行中只在前轮已证按时时为绿 |
| 橙 | 执行中、补跑中、运行端未启用、未接入、结果待核验、本轮结果待核验、投递待核验、未送达、运行归属冲突、映射待核对、时刻已过，未见运行记录 | 进行中或证据/配置需关注，不统一称为故障；普通执行中不计入待核对 |
| 红 | 执行失败、执行超时、交付失败、核验失败、已过约定窗口未交付 | 仅限同一定义/轮次的已证失败，或当前有效承诺与完整记录证明漏交付 |

各状态的含义只在卡片标题的提示里写一次，不逐行重复。行的 `reason` 只写本行特有的事实
（缺哪条登记、上一轮的时间与结果、通过了哪项检查、决定恢复的日期）；与状态同义时为空。
未归入服务目录的任务没有约定结果，`expectation` 为空。
`@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_a_row_states_only_its_own_facts`

已批准的计划暂停显示明确暂停文字，不从 enabled=false 推定有人批准，也不当事故。
红、待核对、执行中和未激活分别统计；不新增一个把所有非绿状态混算的“事故总数”。
用途内的顺序沿服务目录，刷新不让条目跳位；具体异常从文字可扫读，不新增筛选器。

### 5.1 用途分组、未激活、四列与两行

- 用途分组：`Stats/exporter/config/automation-groups.json`（`pulse_stats_automation_groups/v1`）按顺序列出
  资讯交付、巡检与异常处理、睡眠与整理、报告与复盘、同步与协作保障五类；`rows` 写服务或家族 id，`jobs` 用 id 规则
  收入单列任务（如 Ken 早班 `ken-wake-morning`、Ken 发布 `ken-wake-publish` 归资讯交付）。每行只归一类，未归入的行显示在
  `unassigned`“用途待确认”，不猜用途、不隐藏。分组只是阅读方式：不改状态、许可或映射。
  分组文件不计入目录摘要，改它不需要各节点同版。
  加载前由 `check_groups()` 逐条拒绝：缺 `unassigned` 或 `inactive`、用途 id 重复、同一行归入两类、`rows` 不在服务目录、任务规则无效。
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_shipped_groups_are_consistent_and_each_difference_is_named`
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_each_row_has_one_group_and_unknown_purpose_stays_visible`
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_named_jobs_join_their_purpose`
- 未激活：灰色行由 exporter 移入分组文件的 `inactive`“未激活”，排在“用途待确认”之后；家族行只在所有成员都没在运行时移入，
  有成员在运行的灰色家族行留在原用途，用途标题写“N 未激活”；
  `category_origin_title` 写它原属的用途，其余行该字段为空。各用途只剩在运行的任务。
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_rows_not_running_move_to_inactive_and_keep_their_origin`
  `@anchor test Stats/exporter/tests/test_automation.py :: CollaborationInboxTests.test_a_family_is_inactive_only_when_no_member_runs`
- 行字段（均为标量）：`category`、`category_title`、`category_rank`、`category_origin_title`，执行计划两行 `plan_head`、`plan_sub`。
  MCP 查询 `automation` 原样带出全部行字段。
  `describe()` 只把数字五段计划译成“每日 / 06:15”“每周五 / 22:00”“每小时 / :17 / :47”“每30分”“每分钟”；
  固定月日的计划（分、时、日、月为数字，周为 `*`）每年重复，写成“每年 11-24 / 23:00”，2 月 29 日只在闰年执行，
  写成“闰年 02-29 / 08:30”，该月没有的日期（如 2 月 30 日）原样显示；其它写法原样显示，
  一次性任务（`schedule.at`）按其时区写成“一次 11-25 / 08:30”，年份与读取时刻的北京时间年份不同时带年份“一次 2027-11-25”，
  非北京时区在第二行注明时区。多阶段服务第一行写首个计划，第二行写其余；家族行成员计划相同则写该计划，
  否则写“按各自计划”。全部阶段未部署时写“计划未定 / 未部署 · 暂停”，来源不全时写“计划未知 / 来源待核验”。
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_plan_has_two_lines_from_the_actual_schedule`
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_a_one_time_job_shows_its_moment_and_its_single_result`
- App 卡片顶部：标题写“N 项 · M 类”；汇总写失败、待核对、执行中、未激活各自计数（为 0 的不写），
  都为 0 时写“本期任务都在按计划运行”；下一行写来源覆盖与最早一个节点的读取时间（北京时间）。
- App 用途标题行：色点取组内最差（红、橙、绿；全灰为灰），后接“N 项”；有失败或待核对时写个数与任务名
  （“1 失败：Hypnos 睡眠代谢”），执行中只写个数；任务名全部写出，折叠态换行不截断。“未激活”同样先列失败与待核对
  （如来源过期后转为“数据待更新”的行），再写“a 暂停待恢复 · b 未获许可 · c 已停用”（为 0 的不写）。
- App 四列：任务（上行小字为实际节点，多节点以“ / ”连接，没有运行节点写“节点待定”；下行任务名）、执行计划、
  最近结果（北京时间日期在上、时刻在下；没有结果写“— / 无结果”）、本期状态（色点加状态文字）。不加第五列。
  表头只在至少一类展开时出现。用途分组之后不再有其它列表。
  `@anchor test Stats/PulseStatsTests/CostDashboardTests.swift :: testAutomationGroupsByPurposeWithTwoLineColumnsAndGrayIdle`
- 灰色文字用次要色，不借用橙色：未激活不是待核验。
- 展开状态由面板持有（`AutomationDisclosure`），只记读者展开的用途和任务；刷新重建卡片后保留。
  `@anchor test Stats/PulseStatsTests/CostDashboardTests.swift :: testAutomationGroupsStartFoldedAndRefreshKeepsWhatTheReaderOpened`
- 新字段在 App 解码中均可缺省：旧版读取器没有分组与计划行字段时，全部行显示在“用途待确认”，计划第一行写原表达式、
  第二行写时区。

## 6. 展开信息

每行点击独立展开，只写行上没有的：

1. 负责人与实际执行节点。
2. 应交付（`expectation` 非空时）。
3. 本行特有的原因（`reason` 非空时）。
4. 原属用途（“未激活”的行）。
5. 下次计划。
6. 各阶段或成员的状态（`progress`：只在服务多于一个阶段、家族行列出成员或有节点来源不可读时非空）。
7. 再下钻一层的“执行依据”（任务编号）。

计划原文、最近结果、来源读取时间已在行上或卡片顶部，不再重复；历史不在面板显示（第 7.2 节）。
日报产物、业务结果正文和敏感路径不进入默认行；只读跳转，不在 Stats 自动补跑、
改排程、改权限、发通知或进行全量重算。任务失败不自动复制到“要你出手”。

## 7. 状态所需的事实，不新增平行控制面

复用上游 jobId、definitionHash、生效时点、应执行轮次、runId、attempt、原结果
与投递回执。任务目录只负责展示选择/业务分组，不成为第二份可执行计划。
先核对现有运行日志和持久回执的覆盖；仅缺少必要证据时在原生产者补留痕。
定义摘要与调度器同一规范化，由 Coevolution `ssot/toolchain/agent-runtimes.json` 登记的 Node
（调度器自身运行的 Node，`{home}` 取执行账户 passwd home）计算，不搜索 PATH；登记 Node 不可用
时任务保持“配置待核验”，原因写明缺少定义校验依赖，不把定义视为已核验。

预期节点为 ownermac、TCloud 与 oracle-node-1，登记在 exporter 的 `SITE_SOURCES`：ownermac 在读取进程内读，
其余节点经 `refresh.json` `peers` 中该主机已登记的 Stats 身份（前缀须与登记一致）运行其已安装的只读快照。
各节点按自身 Relay 路径图读取调度配置与状态；路径图未声明 `cronState` 时与调度器同规则取 `dataDir/cron-jobs-state.json`。
定义校验读各节点自身 Coevolution 检出中的 `agent-runtimes.json`。

禁用来源、旧定义失败、旧机房副本和上期状态不得套到当前任务轮次。已计划暂停不
计算漏触发。源过期/节点无法读取时保留任务名和橙色待核验，不变成未登记或已停止。
每个节点的运行源缺失不得清空其它节点已知结果，也不能宣布“所有任务正常”：每个阶段都已在可读节点启用的服务
照常判定，展开写明哪个节点来源不可读；其余服务显示橙色“来源待核验”并写明缺失节点，已证失败仍为红色。
程序退出 0 不证明产物/投递/业务验收成功；同一 Agent 的另一任务成功不能清除此项。
本地投递（mode=none）的任务按已配置的结果检查判定：产物检查（`expectArtifact`）读
`artifactVerified`，核验命令（`agent.verify`）读调度器记下的 `verifyStatus`，两者都须来自
同一定义、同一轮的原生结果。全部通过才显示“本轮已核验”；核验命令失败显示红色“核验失败”；
已配置但该轮没有对应回执时显示橙色“结果待核验”，原因写明“已配置…，本轮缺核验回执”，
不以配置存在或程序退出 0 代替；两种检查都未配置才显示“已执行 · 未核验”，`reason` 写“未配业务结果检查，只能确认程序跑完”。
同一任务下期成功不自动补齐上期欠交，重试恢复必须对应同一轮的欠交承诺。
资源来源的采样有效期与日/周任务结果有效窗口分别判定，不把周报自然变老当服务故障。

### 7.1 本期状态按完整回执判定

- 本期只看当前定义（`definitionHash`）在当前应执行轮次（`scheduledFor` 不早于最近一个已到的计划时点）的回执。
  “已到”以该节点来源的读取时刻（`observed_at`）为准，不以快照生成时刻为准：读取各节点要数秒，其间新到的时点在来源里还没有事实。
  `observed_at` 由读取器在读完该节点调度状态文件后记下；回执是否已结束、本轮与下次计划都按这同一截点判定。
  上一轮的结果，无论成败，都显示橙色“本轮结果待核验”，原因写明上一轮时间与结果；本轮失败为红色。
- 最近已到的时点须由计划投影确证：从读取时刻按计划表达式往前逐分钟找，最多八天。找到即为本轮时点；
  一路找到启用时刻（`activatedAt`）仍没有，才确证启用后第一轮尚未到点，显示绿色“未到时间”，下一时点在八天投影外时不写下次时间。
  启用时刻未知、计划无法解析，或八天内既没有已到时点也没找到启用时刻（如每月 1 日的任务在月末读取），本轮时点无从确证：
  没有回执显示橙色“结果待核验”，有回执也不能确认属于本轮，显示“本轮结果待核验”，原因写明不能确认本轮时点及最后已知结果；
  不扩大投影窗口推定。
  `@anchor test Stats/exporter/tests/test_automation.py :: AutomationTests.test_a_receipt_beyond_the_projection_is_not_this_round`
- 启动窗口：调度器在计划时点认领本轮并在 200 毫秒内把运行记录（`currentRun`）写入状态；当时没认领上的时点
  （维护屏障、重启）由漏跑对账补认领，对账每 60 秒一次（Relay `DEFAULT_MISSED_RUN_RECONCILE_INTERVAL_MS`）。
  所以计划时点后 61 秒内（`START_WINDOW`）本轮尚无回执、也无运行记录，而前轮有回执时，本轮算启动中，不计入待核对；
  超出窗口仍无本轮回执才显示“本轮结果待核验”。前轮是按计划表达式从本轮时点往前推的紧邻上一个计划时点，
  最后一份回执的 `scheduledFor` 须恰等于它（如每分钟任务 12:32 整读取时，前轮是 12:31，12:30 的回执不算）。
  回执不记触发来源：计划与漏跑对账的运行记计划时点，事件触发（`triggerJob`，如协作收件箱）记触发当分钟，手动运行不记。
  所以夹在两次计划之间的事件回执（如每 20 分钟的任务 12:33 的事件回执）不属于任何计划轮次，不算前轮；
  恰在计划时点那一分钟触发的事件回执与计划回执无从区分，按该时点的回执算。前轮未认领、没有回执、
  启用后的第一个时点，或前轮超出八天的计划投影（如每月一次）都无法确认前轮，不算启动中，照常待核验；
  否则周期短于窗口的任务（如每分钟一轮）在调度器停摆时会一直显示执行中，或拿更早的回执顶替从未认领的前轮。
  `@anchor test Stats/exporter/tests/test_automation.py :: AutomationTests.test_a_slot_just_passed_is_starting_and_one_past_its_window_is_owed`
  `@anchor test Stats/exporter/tests/test_automation.py :: ReviewDispatchTests.test_the_round_before_is_the_plan_slot_right_before_the_due_one`
  `@anchor test Stats/exporter/tests/test_automation.py :: ReviewDispatchTests.test_an_event_receipt_between_two_slots_is_no_rounds_evidence`
  `@anchor test Stats/exporter/tests/test_automation.py :: ReviewDispatchTests.test_a_slot_that_comes_while_peers_are_read_is_judged_at_the_read`
  `@anchor test Stats/exporter/tests/test_automation.py :: ReviewDispatchTests.test_a_read_across_the_minute_judges_receipt_and_next_slot_at_one_cut_off`
  `@anchor test Stats/exporter/tests/test_automation.py :: SiteReaderTests.test_the_observation_is_stamped_when_the_scheduler_state_is_read`
- 执行窗口内的本轮：本轮启动中，或正在运行的正是本轮时点的运行（`currentRun.scheduledFor` 等于本轮时点、调度进程核实在世），
  而前轮有自己的回执（同上）、在本轮时点前结束、按同样规则在它自己的时点判为绿色（“未到时间”除外）时，显示绿色
  “上轮按时 · 本轮执行中”，调度器记为排队的写“上轮按时 · 本轮排队中”；家族行把这样的成员算作按时。
  前轮不满足这些条件，或上一时点的运行跨过本轮时点仍在跑时，本轮显示橙色“执行中”。
  `@anchor test Stats/exporter/tests/test_automation.py :: ReviewDispatchTests.test_a_live_round_after_an_on_time_round_is_on_time`
  `@anchor test Stats/exporter/tests/test_automation.py :: ReviewDispatchTests.test_a_live_round_is_on_time_only_after_a_green_round_and_within_its_slot`
- 投递任务（mode≠none）须 `deliveryStatus=sent`；另配了核验命令或产物检查时，还须各自的回执通过，才显示
  “已送达”，原因写通过了哪项检查。
- 文档与说明文字同段投递：`captionPath` 的缺失、读取不合法或发送失败由调度器判整段投递失败，`sent` 即含
  说明文字；Telegram 文档的模板说明文字随文档同一消息发送。飞书文档的模板说明文字（`delivery.caption`）
  由调度器另发，发送失败同样判整段投递失败，其结果记在本轮回执的 `captionStatus`（见 `Relay/specs/relay-scheduler-jobs.md`）：
  文档 `sent` 且 `captionStatus=sent` 显示“已送达”；`captionStatus=failed` 显示红色“交付失败”，原因写“文档已发出，说明文字发送失败”；
  需要而读不到 `captionStatus`（旧调度器记下的轮次）时，文档 `sent` 不证明整段送达，显示绿色“文档已送达”，
  原因写“本轮未读到飞书说明文字回执，只能确认文档送达”。
  读取器导出说明文字种类（`caption`：file/text，同时配置时为 file）、模板说明文字配置的有或无（`template_caption`：
  true/false，每个任务定义都写，与 `captionPath` 并存时也为 true）与 `captionStatus`，不导出内容。
  “有”与调度器的发送条件一致：`delivery.caption` 为 JavaScript 真值即发，纯空白模板也算有。
  新增字段不改目录摘要，各节点可先后升级。旧读取器不写 `template_caption`，它的 `caption` 也排除不了模板说明文字
  （两种都配时只写 file，纯空白模板被它忽略），所以没有该字段的飞书文档任务一律需要 `captionStatus`：
  有就按它判定，没有就显示“文档已送达”。`template_caption=false` 时文档回执即整段回执。
  `@anchor test Stats/exporter/tests/test_automation.py :: CompleteResultTests.test_the_feishu_caption_receipt_settles_the_whole_delivery`
  `@anchor test Stats/exporter/tests/test_automation.py :: CompleteResultTests.test_a_template_caption_beside_a_caption_file_still_needs_its_receipt`
  `@anchor test Stats/exporter/tests/test_automation.py :: CompleteResultTests.test_reader_names_the_caption_and_convergence`
- 一次性任务（Relay `schedule.at`）是只有一个槽的计划，槽就是它的时刻，读法与 cron 任务相同：同一套 `lastResult`
  回执规则、`current_run_live` 在途判定（没有前轮，不显示“上轮按时”，只显示橙色“排队中”/“执行中”）、延期回执“等待重试”。这一轮只认属于当前定义、
  `scheduledFor` 恰为该时刻、由计划触发（`trigger` 为 `cron`/`reconcile`）的记录：在途运行不是这一轮（如改期后旧定义的
  运行仍在跑），这一行照没有在途运行判定，原因另写“另有一次运行仍在进行，不属本轮”。“等待重试”只认这一轮自己的
  延期回执（同样三条）；行显示“等待重试”或其补跑排队、执行时都由这一条回执代表，旁边另有运行在跑也不变。判定等待与
  把它排出历史欠交按同一条记录（`_once_waiting`），不看原因文字；旧定义的回执照常列入历史。Relay 对一次性任务同一时刻
  只放一次运行在途：改期时旧时刻的运行还在跑，新时刻等它结束才启动，所以旧运行的终态回执（旧定义指纹、旧时刻）只是
  旧定义的历史，新时刻依次显示“时刻已过，未见运行记录”、它自己的结果或“等待重试”，不退回待核验、不记上期欠交。到点前显示绿色“未到时间”，
  下次计划为该时刻；运行后显示这一次的结果，没有下次计划，不因没有下一轮判待核验，也不记欠交。时刻已过而没有当前
  定义的回执、也没有在途运行时：调度器已认领（`onceFiredFor` 等于该时刻）显示橙色“结果待核验”；未认领显示橙色
  “时刻已过，未见运行记录”，不断言调度器还会不会补跑。未归入服务目录的一次性任务，这一次结果为绿色、时刻已过
  24 小时且没有历史待核销时不再出行；失败与未见运行记录的保持显示，直到负责人改时刻或删除。
  读取器导出的 `schedule` 是 `expr`+`tz` 或 `at`+`tz`（均为字符串）；别的形状（两者并存、都缺、`at` 缺 `tz`、不是对象）
  导出为空，只让这一行显示“计划未知”、本轮待核验，节点与其他任务照常可读。时区（`schedule_zone`）认 `UTC` 和本机 zoneinfo
  时区表里拼写完全一致的名称（`Asia/Kolkata`、`US/Eastern`、`Asia/Calcutta` 都认）；Relay 新写入的只有 `UTC` 与 Intl 规范拼写的
  「区域/地点」名，都在表内。Relay 载入宽松，旧定义里 Intl 认得而表里没有的名称（`PST`、`+08:00`、大小写不同的 `us/eastern`，
  即使不分大小写的磁盘打得开）以及比本机 tzdata 新的时区，一次性与 cron 计划同样只让这一行“计划未知”、本轮待核验。状态另导出 `onceFiredFor`，回执字段另导出 `trigger`。旧状态缺这些字段时导出为空，读法不变。节点的读取器
  各读本节点的调度配置，旧版读取器遇到 `at` 会把整个节点判为来源不可读，所以三个节点的 Stats 都采用本版后才登记一次性任务。
  `@anchor test Stats/exporter/tests/test_automation.py :: SiteReaderTests.test_reader_exports_a_one_time_schedule_and_unknown_plans_only_affect_their_row`
  `@anchor test Stats/exporter/tests/test_automation.py :: ZoneContractTests.test_the_reader_reads_the_names_zoneinfo_lists_and_no_other_spelling`
  `@anchor test Stats/exporter/tests/test_automation.py :: ZoneContractTests.test_a_name_missing_from_this_hosts_zoneinfo_makes_only_that_row_unknown`
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_a_moved_one_time_job_reads_its_own_moment_however_the_old_run_ends`
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_a_one_time_row_is_in_flight_only_for_its_own_round`
  `@anchor test Stats/exporter/tests/test_automation.py :: LayoutTests.test_a_one_time_rounds_deferred_receipt_is_not_owed_while_the_row_shows_that_round`
  `@anchor test Stats/exporter/tests/test_automation.py :: SiteReaderTests.test_beside_an_old_run_still_running_a_one_time_row_waits_and_owes_nothing_through_the_reader`
  `@anchor test Stats/exporter/tests/test_automation.py :: SiteReaderTests.test_relay_receipts_of_a_one_time_round_reach_its_row_through_the_reader`
  `@anchor test Stats/exporter/tests/test_automation.py :: SiteReaderTests.test_a_one_time_round_in_flight_shows_its_phase_through_the_reader`
- 定时唤醒任务（Relay `wake`）不起会话，状态读运行回执的 `reasonCode`（生产者定义见 `Relay/specs/relay-scheduler-jobs.md`
  4c 定时唤醒）：`wake_delivered` 显示绿色“已唤醒”，办理结果看该 WI 的记录；`wake_not_delivered` 显示橙色“未送达”，
  原因写明没有会话握着该 WI 或握着它的会话没接下，以及是否已提醒负责人（`deliveryStatus=sent`）；`wake_unknown`
  显示橙色“结果未知”，原因写“唤醒已发给 Relay，但没在时限内确认会话开始处理，可能已送达；确认时限内未发提醒，随后确认被拒收才补发提醒。”
  `@anchor test Stats/exporter/tests/test_automation.py :: AutomationTests.test_a_wake_job_reads_delivered_not_delivered_or_unknown`
- 目录为阶段声明的 `unproven` 条件没有任何生产者回执，该阶段在其余回执都通过时显示绿色“部分已核验”，
  原因写已核验范围，再接一句缺回执的条件。服务行的原因取它所显示的那个阶段的原因。Oikos 日检的核验命令只证明 418 记录入账，“应发通知送达”是独立条件；
  30 分钟分流的静默或另一轮成功都不能核销它。生产者为该条件保存回执后，再从目录去掉这一条。

### 7.2 当前与历史分开

行的 `history` 按任务副本逐条列出不计入本期的问题（每条以“节点 · 任务编号 · ”开头），`note` 给出条数，`attention` 置真；
本期颜色不因历史改变，历史也不因新一轮成功消失：

- 上期欠交：当前定义下、非本轮的未核销失败轮次（列最近三轮的时间与失败种类）。
- 旧定义未核销：定义切换前的未核销失败轮次。
- 未核销记录不完整：记录不是对象或时间无效，不能确认是否欠交。
- 历史摘要不完整：调度器只保留最近 32 个未核销轮次（`resultHistoryIncomplete`），更早欠交缺原证据。
  收敛任务（`convergent`）的成功轮会重读全部状态并由调度器核销此前欠交，只证明现态，不补证截断前的欠交。
- 迁移前旧节点副本、已退役任务的未核销轮次同样列出并标明来源。只有当前行实际显示为本轮失败（红色）的那条回执，
  以及一次性任务这一轮正由行显示为“等待重试”、补跑排队或执行中的延期回执，不重复列入历史；配置待核验、执行中、运行归属冲突、映射待核对、停用、未许可和已退役的副本保留全部未核销轮次。
- 已从调度配置删除的退役任务：读取器按目录 `retired` 只读导出它在调度状态里留下的字段（`retired_state_only`），
  不导出定义；节点来源不可读时写明“已退役任务的历史欠交不可得”，不当作无欠交。
- 历史未结轮次仅经查询接口（`query.py` 与 MCP 的 `automation`）提供，面板不显示。

## 8. 六个旧探针的退役边界

退役目标仍是用户已决定的六个旧来源：ownermac-probe、vultr-ack-probe、
vultr-ledger-lint-probe、vultr-executor-reaper、vultr-harness-daily-flush、vultr-units-in-git。
移除其旧运行要求、当前健康汇总与“监控待修复”显示；历史注明退役，不制造恢复心跳。
已停任务不得在部署/整机重启后被旧 installer 自动恢复。当前必要业务事实由原负责
模块表达，不以适配为名重建六套同构定时器；共用 CLI、SCL 数据和通知接口不删除。
Oikos 现行资源采集不是上述六个退役对象，迁移页面不得将其停掉。

## 9. 验收门

- 整个真实 420×580 面板：Oikos 精确处于总览行与配额行之间，初始关闭；
  展开内容与原始资源快照逐字段一致，无重复资源卡片。
- 自动任务按用途分组、任务两行；用途、服务行与家族折叠行默认均折叠，用途标题写出失败与待核对的任务名，
  没在运行的行都在“未激活”并写明原属；名称、状态文字、颜色正确，刷新保留用户展开状态。
- 覆盖：单任务早报、多阶段服务及其阶段顺序无关、Oracle 来源缺失、未到计划、正常执行、有据静默、缺产物、投递失败、未启用、
  缺来源、旧定义、跨日/周、重试与欠交未补、并发/重启/迟到记录，且不造假绿。
- 映射与结果：目录差异逐条拒绝、新家族按规则折叠、重复启用与负责人冲突写明节点、已退役任务仍启用、
  缺执行许可、迁移后旧副本欠交、定义切换、上一轮结果不充本轮、投递另需核验回执、飞书说明文字回执（及其缺失的旧轮次）、
  记录入账但通知无回执、收敛任务历史截断；行字段保持标量，新字段缺省时 App 照常显示。
- S1 结果按现行职责验真，不把六轮巡检、一个进程成功或一条通知算成多个 Outcome。
- 六旧来源退役后不再产生当前告警/健康降级，历史可查，不擅自更改业务 cron 开关。
- 原成本和 SCL 消费链、要你出手、在办看板无回归；GitHub 代码、安装版本和
  App 消费一致。测试绿色不替代自然执行/结果/投递的真实消费验证。
