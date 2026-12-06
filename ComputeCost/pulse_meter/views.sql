-- 归属与计价视图（合同第 4 节）。只建 TEMP 对象，不改库结构；每个连接由
-- pulse_meter.publish.attach_views() 执行一次，执行前须注册四个函数：
--   pm_model_key(model)  模型名 → 价表 model_key（wi_pricing._or_model_id 的拼写映射）
--   pm_cwd_agent(cwd)    …/agent-harness/workspaces/<组织>/<仓库>/<WI>/<agent> 的 <agent>，不符则 NULL
--   pm_cwd_wi(cwd)       受管 WI 工作区路径里的 <WI>（publish.cwd_wi），不符则 NULL
--   pm_amount(rates, 四类 Token)  价表一行 × 四类 Token 的整数金额（1e-12 美元），缺所需单价则 NULL
-- 还须填 t_wi_known、t_wi_inventory、t_holder，再按 publish.SESSION_TABLES 的次序重算会话级表
-- （publish.refresh_holder）。
-- 时间列都是 store.utc_text 的 UTC 毫秒串（…T…:…:….mmmZ），字典序即时间序。
-- CREATE TEMP TABLE … AS 的语句体由 publish._table_select 取到第一个分号为止，语句体里（含注释）不写分号。
--
-- 归属按会话内的 WI 切换点分段（大鸟 11-29、11-30 定）：一个原生会话（含其子代理、分身线程）的用量归当时在办的
-- WI，直到出现另一个 WI 的证据才从该时刻起切换；会话开头到第一条证据之前的用量归第一个 WI。不按回合拆。
-- 子代理首行 [WI: x]（或子代理、Codex 子线程自己的声明）指名的 WI 只管该子代理自己的用量。
-- 切换点取动作当时由服务端或 Host 写下的记录（wi_evidence、内核写入、启动记录），不从转写里推断。
-- Agent 在会话里起的子会话（如 CC 的 Bash 里跑 codex exec）自己没有任何切换点时，沿用父会话在子会话开始时的归属
-- （t_session_parent）；父子关系只认 notify 记录和父会话工具结果中的原生会话号，不按时间推断。

DROP VIEW IF EXISTS temp.v_event;
DROP VIEW IF EXISTS temp.v_event_base;
DROP VIEW IF EXISTS temp.v_event_raw;
DROP VIEW IF EXISTS temp.v_usage;
DROP VIEW IF EXISTS temp.v_session_parent;
DROP VIEW IF EXISTS temp.v_session_parent_evidence;
DROP TABLE IF EXISTS temp.t_launch;
DROP TABLE IF EXISTS temp.t_holder;
DROP TABLE IF EXISTS temp.t_wi_known;
DROP TABLE IF EXISTS temp.t_wi_inventory;
DROP TABLE IF EXISTS temp.t_session_era;
DROP TABLE IF EXISTS temp.t_claims;
DROP TABLE IF EXISTS temp.t_thread_writes;
DROP TABLE IF EXISTS temp.t_session_evidence;
DROP TABLE IF EXISTS temp.t_session_wi;
DROP TABLE IF EXISTS temp.t_subagent_points;
DROP TABLE IF EXISTS temp.t_session_parent;

-- 可作 WI 键的取值：'none' 与内核 WI 清单（wi_items）里的编号。声明、启动记录里的其余取值
-- （短号 WI675、大写、清单里没有的编号；清单从未读到或为空时的全部编号）不作 WI 键；
-- t_wi_inventory 一行记清单状态 unavailable | empty | listed，进未关联原因。
CREATE TEMP TABLE t_wi_known(wi TEXT PRIMARY KEY);
CREATE TEMP TABLE t_wi_inventory(state TEXT NOT NULL);

-- 本会话对内核的写入：publish.refresh_holder 用 outcomes.holder_claims 填（内核导出的会话写入：会话、WI、每次写入时刻、
-- 命令请求号、内核记下的提交路径 submitted_via；旧导出没有后两项记 NULL）。
CREATE TEMP TABLE t_holder(session_ref TEXT NOT NULL, wi TEXT NOT NULL, at TEXT NOT NULL, request_id TEXT,
                           submitted_via TEXT);

-- 会话的启动记录：execution 经 session_binding 接到会话，或自带 session_ref；scheduled_session 自带。
CREATE TEMP TABLE t_launch AS
  SELECT b.session_ref, e.receipt_id, e.kind, e.occurred_at, e.agent, NULLIF(e.wi, '') AS wi,
         e.entrypoint, NULLIF(e.job_id, '') AS job_id, e.job_name
    FROM launch_receipts b JOIN launch_receipts e ON e.kind = 'execution' AND e.attempt_ref = b.attempt_ref
   WHERE b.kind = 'session_binding' AND b.session_ref IS NOT NULL AND b.attempt_ref IS NOT NULL
  UNION
  SELECT session_ref, receipt_id, kind, occurred_at, agent, NULLIF(wi, ''), entrypoint, NULLIF(job_id, ''), job_name
    FROM launch_receipts
   WHERE kind IN ('execution', 'scheduled_session') AND session_ref IS NOT NULL;
CREATE INDEX temp.t_launch_session ON t_launch(session_ref, occurred_at);
CREATE INDEX temp.t_holder_session ON t_holder(session_ref);

-- 旧转写声明的适用范围：每个节点以本节点 wi_evidence 最早一条记录的开始时刻为分界。会话（以其最早一条用量
-- 为起点）早于分界、或所在节点还没有任何 wi_evidence 的，legacy=1，继续用转写里解析出的声明。
-- 分界由数据本身决定，可复算。
CREATE TEMP TABLE t_session_era AS
  SELECT s.session_ref,
         CASE WHEN c.cutover IS NULL OR s.start < c.cutover THEN 1 ELSE 0 END AS legacy
    FROM (SELECT session_ref, min(node) AS node, min(occurred_at) AS start FROM usage_events GROUP BY session_ref) s
    LEFT JOIN (SELECT node, min(started_at) AS cutover FROM wi_evidence GROUP BY node) c ON c.node = s.node;
CREATE UNIQUE INDEX temp.t_session_era_session ON t_session_era(session_ref);

-- 可用的转写声明：wi_claims，加上停同步（meta 键 wi_claims_legacy_frozen_at，删转写解析前写下）之后副本
-- wi_claims_legacy 里 wi_claims 已没有的行；同步期间活表是唯一权威，副本不读。只取：
--   旧会话（t_session_era.legacy=1，没有用量的会话也算）的全部声明
--   CC 子代理首行 [WI: x] 标记（scope=subagent，文件路径本身证明是哪个子代理）
--   Pi 的声明（Pi 没有服务端记录）
-- 分界之后的 CC、Codex 会话声明只认 wi_evidence。
CREATE TEMP TABLE t_claims AS
  WITH merged AS (
    SELECT node, runtime, claim_id, scope, session_ref, turn_id, agent_id, wi, status, occurred_at FROM wi_claims
    UNION ALL
    SELECT l.node, l.runtime, l.claim_id, l.scope, l.session_ref, l.turn_id, l.agent_id, l.wi, l.status, l.occurred_at
      FROM wi_claims_legacy l
     WHERE EXISTS(SELECT 1 FROM meta WHERE key = 'wi_claims_legacy_frozen_at')
       AND NOT EXISTS(SELECT 1 FROM wi_claims c WHERE c.node = l.node AND c.runtime = l.runtime
                       AND c.claim_id = l.claim_id))
  SELECT m.* FROM merged m
   WHERE m.runtime = 'pi' OR (m.runtime = 'cc' AND m.scope = 'subagent')
      OR COALESCE((SELECT e.legacy FROM t_session_era e WHERE e.session_ref = m.session_ref), 1) = 1;
CREATE INDEX temp.t_claims_session ON t_claims(session_ref, scope, agent_id);

-- 线程的内核写入切换点：每个切换点一行（会话、线程 agent_id（主线程为空）、WI、时刻、依据 basis、verified）。
-- 内核按原生会话号认会话，CC 的子代理与主线程同一个会话号，写入本身分不出线程。不按回调时刻、也不按 WI 相同
-- 推断线程或去重，只认可核验的链接：同会话、同 request_id。失败的 hook 记录（ok=0，含 PostToolUseFailure）
-- 不作切换点，也不证明、不代表任何写入。每个切换点按它自己的证据定 basis：
--   request_id：写入与同会话、同 request_id 的成功 execute 记录对上（WI 相符，几条记录线程一致），
--     归记录的线程，时刻取内核写入时刻。一次请求写了几个 WI 时只取与记录相符的，其余不是切换点。
--   relay_host：内核记下由 Relay Host 提交的写入（submitted_via=relay_host，如 /wi switch），归主线程。
--     request_id 的文本（如 channel. 前缀）由调用方给，证明不了来源，不看。
--   hook_record：成功的 execute 记录，会话里没有任何写入带它的 request_id（Relay 桥未升级、记录没有
--     request_id，或导出还没有 request_id）：记录作该线程的切换点，时刻取回调（ended_at）。它不去掉任何内核写入。
--   kernel：会话没有任何新版 hook 记录（action 非空）时的写入（agy、Host、Pi、Codex、hook 之前或旧 hook 的
--     CC 会话），早于本节点部署边界的写入，以及会话自己仍在跑旧 hook 时的写入。归主线程。部署边界是节点自己
--     记下的新版 hook 部署时刻（汇总库 meta `hook_deployed_at:<节点>`，见 store.HOOK_DEPLOYED），不从观察到的
--     记录推断。部署后仍在跑的会话沿用启动时载入的旧 hook，直到它换上新版。只认会话中在首条新版调用之前
--     开始且成功的旧 hook 记录（CC 的 work_item 记录，action 为空，ok = 1）。不晚于这些旧记录的最晚回调、且严格早于
--     首条新版调用开始的写入按部署前办；没有旧记录佐证的时段仍按部署边界判。开始已知是 hook 记下的事实：
--     start_known = 1（CC 给了 duration_ms，0 毫秒也算），或 started_at 早于 ended_at。hook 输入缺 duration_ms 时
--     start_known = 0、started_at 等于 ended_at（回调时刻），即开始未知；没有 start_known 的旧行起止相等时同样按
--     开始未知办。会话里有任何一条开始未知的新版记录（成功、失败都算），首条新版调用的开始就无从核实，
--     first_new 记 NULL，该会话不设旧 hook 时段。
--   unverified：其余写入：请求有成功记录却没有一条 WI 相符；会话有新版记录、写入不早于部署边界或边界未知、
--     也不在该会话的旧 hook 时段，又没有链接、也不是 Relay Host 的。不移动任何分段，计入诊断
--     （publish.holder_write_diagnostics）。
-- inspect、list、resume 的 hook 记录从不作切换点。
CREATE TEMP TABLE t_thread_writes AS
  WITH hook AS (
         SELECT session_ref, agent_id, wi, request_id, ended_at FROM wi_evidence
          WHERE runtime = 'cc' AND tool = 'work_item' AND action = 'execute' AND ok = 1),
       boundary AS (
         SELECT substr(key, 18) AS node, value AS since FROM meta WHERE substr(key, 1, 17) = 'hook_deployed_at:'),
       hooked AS (
         SELECT session_ref, min(node) AS node,
                CASE WHEN max(start_known = 0 AND started_at = ended_at) = 0 THEN min(started_at) END AS first_new
           FROM wi_evidence
          WHERE runtime = 'cc' AND action <> '' GROUP BY session_ref),
       old_hook AS (
         SELECT o.session_ref, max(o.ended_at) AS until FROM wi_evidence o JOIN hooked k ON k.session_ref = o.session_ref
          WHERE o.runtime = 'cc' AND o.tool = 'work_item' AND o.action = '' AND o.ok = 1
            AND o.started_at < k.first_new
          GROUP BY o.session_ref),
       standin AS (
         SELECT h.* FROM hook h
          WHERE h.wi <> ''
            AND NOT EXISTS(SELECT 1 FROM t_holder w WHERE w.session_ref = h.session_ref
                            AND w.request_id = h.request_id)),
       writes AS (
         SELECT w.session_ref, w.wi, w.at, w.request_id,
                COALESCE(w.submitted_via = 'relay_host', 0) AS host,
                (SELECT CASE WHEN count(DISTINCT h.agent_id) = 1 THEN min(h.agent_id) END FROM hook h
                  WHERE h.session_ref = w.session_ref AND h.request_id = w.request_id AND h.wi = w.wi) AS agent_id,
                EXISTS(SELECT 1 FROM hook h WHERE h.session_ref = w.session_ref
                         AND h.request_id = w.request_id) AS recorded,
                k.session_ref IS NOT NULL AS hooked, k.first_new,
                (SELECT b.since FROM boundary b WHERE b.node = k.node) AS since,
                (SELECT o.until FROM old_hook o WHERE o.session_ref = w.session_ref) AS old_until
           FROM t_holder w LEFT JOIN hooked k ON k.session_ref = w.session_ref),
       matched AS (SELECT DISTINCT session_ref, request_id FROM writes WHERE agent_id IS NOT NULL),
       points AS (
         SELECT session_ref, agent_id, wi, at, 'request_id' AS basis FROM writes WHERE agent_id IS NOT NULL
         UNION ALL
         SELECT w.session_ref, '', w.wi, w.at,
                CASE WHEN w.recorded THEN 'unverified'
                     WHEN w.host THEN 'relay_host'
                     WHEN NOT w.hooked THEN 'kernel'
                     WHEN w.at < w.since THEN 'kernel'          -- 边界未知（since 为 NULL）不成立
                     WHEN w.at < w.first_new AND w.at <= w.old_until THEN 'kernel'     -- 该会话仍在跑旧 hook；开始未知不成立
                     ELSE 'unverified' END
           FROM writes w
          WHERE w.agent_id IS NULL
            AND NOT EXISTS(SELECT 1 FROM matched m WHERE m.session_ref = w.session_ref
                            AND m.request_id = w.request_id)
         UNION ALL
         SELECT session_ref, agent_id, wi, ended_at, 'hook_record' FROM standin)
  SELECT session_ref, agent_id, wi, at, basis, basis <> 'unverified' AS verified FROM points;
CREATE INDEX temp.t_thread_writes_session ON t_thread_writes(session_ref, agent_id, verified);

-- 会话里的 WI 切换点：每条证据一行（会话、WI、时刻、类、同刻次序）。只收内核清单里的编号，不收 none。类：
-- D 主线程的声明：wi_evidence 里声明服务接受（ok=1）、agent_id 为空的记录，取回调时刻（ended_at）
--   以及可用转写声明里主线程已接受的会话声明（t_claims）
-- L 启动记录带的 WI（Host 派发或定时任务配置的 WI）
-- H 主线程对内核的写入（t_thread_writes 里 agent_id 为空、verified=1 的）
-- 子代理线程的切换点不在此列（见 t_subagent_points）。受管工作区不是切换点，只作无证据会话的兜底（t_session_wi）。
CREATE TEMP TABLE t_session_evidence AS
  WITH points AS (
    SELECT c.session_ref, c.wi, c.occurred_at AS at, 'D' AS kind, 0 AS rank FROM t_claims c
     WHERE c.scope = 'turn' AND c.status = 'accepted' AND c.agent_id = ''
    UNION ALL
    SELECT e.session_ref, e.wi, e.ended_at, 'D', 0 FROM wi_evidence e
     WHERE e.tool = 'declare' AND e.ok = 1 AND e.agent_id = ''
    UNION ALL
    SELECT l.session_ref, l.wi, l.occurred_at, 'L', 1 FROM t_launch l WHERE l.wi IS NOT NULL
    UNION ALL
    SELECT w.session_ref, w.wi, w.at, 'H', 2 FROM t_thread_writes w WHERE w.agent_id = '' AND w.verified = 1)
  SELECT DISTINCT session_ref, wi, at, kind, rank FROM points WHERE wi IN temp.t_wi_known AND wi <> 'none';
CREATE INDEX temp.t_session_evidence_at ON t_session_evidence(session_ref, at, rank, wi);

-- 没有任何清单内 WI 证据的会话，每个一行的 pick（编码见 v_event_raw）。按序取第一个有的：
-- 1. 受管工作区兜底：会话全部用量里非空的工作目录（NULL 与空串都不算）都在同一个受管 WI 工作区（W:<wi>，该 WI 须在清单）。
-- 2. 证据本身不可用：主线程声明的 WI 写法不合或不在清单（D?）、启动记录的 WI 不在清单（L?）、
--    主线程的内核写入的 WI 不在清单（H?，清单为空或读不到时也是）、旧会话的转写声明待确认（P）。
-- 3. 定时任务会话：J:cron:<任务 ID>（显示“定时任务”，任务名在展开明细），多个任务 J!。
-- 都没有的会话不在此表：未声明 WI（声明 none 的会话也是）。
CREATE TEMP TABLE t_session_wi AS
  WITH workspace AS (
         SELECT u.session_ref,
                CASE WHEN count(DISTINCT m.wi) = 1 AND count(m.wi) = count(*) THEN min(m.wi) END AS wi
           FROM usage_events u
           JOIN (SELECT cwd, pm_cwd_wi(cwd) AS wi FROM (SELECT DISTINCT cwd FROM usage_events WHERE cwd <> '')) m
             ON m.cwd = u.cwd
          GROUP BY u.session_ref HAVING count(m.wi) > 0),
       sessions AS (SELECT session_ref FROM t_claims WHERE scope = 'turn' AND agent_id = ''
                      AND status IN ('accepted', 'pending')
                    UNION SELECT session_ref FROM wi_evidence WHERE tool = 'declare' AND ok = 1 AND agent_id = ''
                    UNION SELECT session_ref FROM t_launch WHERE wi IS NOT NULL OR kind = 'scheduled_session'
                    UNION SELECT session_ref FROM t_thread_writes WHERE agent_id = '' AND verified = 1
                    UNION SELECT session_ref FROM workspace),
       open AS (SELECT s.session_ref FROM sessions s
                 WHERE NOT EXISTS(SELECT 1 FROM t_session_evidence e WHERE e.session_ref = s.session_ref))
  SELECT o.session_ref,
    COALESCE(
      (SELECT 'W:' || w.wi FROM workspace w WHERE w.session_ref = o.session_ref AND w.wi IN temp.t_wi_known
          AND w.wi <> 'none'),
      (SELECT 'D?' FROM t_claims c WHERE c.session_ref = o.session_ref AND c.scope = 'turn' AND c.agent_id = ''
          AND c.status = 'accepted' AND c.wi NOT IN temp.t_wi_known LIMIT 1),
      (SELECT 'D?' FROM wi_evidence e WHERE e.session_ref = o.session_ref AND e.tool = 'declare' AND e.ok = 1
          AND e.agent_id = '' AND e.wi NOT IN temp.t_wi_known LIMIT 1),
      (SELECT 'L?' FROM t_launch l WHERE l.session_ref = o.session_ref AND l.wi IS NOT NULL
          AND l.wi NOT IN temp.t_wi_known LIMIT 1),
      (SELECT 'H?' FROM t_thread_writes w WHERE w.session_ref = o.session_ref AND w.agent_id = ''
          AND w.verified = 1 AND w.wi NOT IN temp.t_wi_known LIMIT 1),
      (SELECT 'P' FROM t_claims c WHERE c.session_ref = o.session_ref AND c.scope = 'turn' AND c.agent_id = ''
          AND c.status = 'pending' AND c.wi <> 'none' LIMIT 1),
      (SELECT CASE WHEN count(DISTINCT l.job_id) = 1 THEN 'J:cron:' || min(l.job_id) WHEN count(*) > 0 THEN 'J!' END
         FROM t_launch l WHERE l.session_ref = o.session_ref AND l.kind = 'scheduled_session' AND l.job_id IS NOT NULL)
    ) AS pick
  FROM open o;
CREATE INDEX temp.t_session_wi_session ON t_session_wi(session_ref);

-- 子代理线程的切换点（会话、子代理、WI、时刻、类、同刻次序），只管该子代理自己的用量。不收 none。类：
-- 1 子代理自己的声明：可用转写声明里子代理范围、已接受的（CC 首行 [WI: x] 标记，旧会话的 Codex 子线程声明），
--   wi_evidence 里该子代理被接受的声明（回调时刻）
-- H 该子代理对内核的写入（t_thread_writes 里 agent_id 非空、verified=1 的）
CREATE TEMP TABLE t_subagent_points AS
  SELECT session_ref, agent_id, wi, occurred_at AS at, '1' AS kind, 0 AS rank FROM t_claims
   WHERE scope = 'subagent' AND status = 'accepted' AND wi <> 'none'
  UNION
  SELECT session_ref, agent_id, wi, ended_at, '1', 0 FROM wi_evidence
   WHERE tool = 'declare' AND ok = 1 AND agent_id <> '' AND wi <> 'none'
  UNION
  SELECT session_ref, agent_id, wi, at, 'H', 2 FROM t_thread_writes WHERE agent_id <> '' AND verified = 1;
CREATE INDEX temp.t_subagent_points_agent ON t_subagent_points(session_ref, agent_id, at);

-- 子会话的父会话，每个子会话一行。每一跳都须有唯一父会话，循环不沿用。
-- start 取工具调用时刻，只有 notify 记录时取子会话最早用量时刻。
-- WI 取父会话主线程在 start 时的归属。子会话已有自己的切换证据时停止沿用 WI（含不可用的证据）。
-- Agent 取父会话在 start 时已能识别的 Agent，缺失时沿唯一父链继续找，最后由 v_event_base 看 WI owner。
-- 行由 v_session_parent 算出，publish.refresh_holder 在会话级各表之后重填。
CREATE TEMP TABLE t_session_parent(session_ref TEXT PRIMARY KEY, parent_ref TEXT NOT NULL, start TEXT NOT NULL,
                                    pick TEXT, agent TEXT);

-- 生效用量。一个会话、一个模型只取一种来源，不重复计：
-- 1. 原生记录全取。
-- 2. 会话没有原生记录时取 host 记录：host request 只取 final=1 的行（消息开始时写的 final=0 行
--    output 偏低）；CC 会话 host turn（CC SDK 累计值取差）压过 host request，其他 Runtime
--    host request 压过 host turn。
-- 3. 会话有原生记录、但某模型只出现在 host turn（如 CC 的 claude-haiku 辅助调用）：该模型的
--    host turn 补计；回合、子代理号、cwd、会话号沿用同会话时间上最近的原生记录，归属随之沿用。
--    同模型两边都有时以原生为准，不补差。
CREATE TEMP VIEW v_usage AS
SELECT u.* FROM usage_events u WHERE
  u.source = 'native'
  OR (u.source = 'host'
      AND NOT EXISTS(SELECT 1 FROM usage_events n WHERE n.session_ref = u.session_ref AND n.source = 'native')
      AND ((u.runtime = 'cc' AND u.granularity = 'turn')
           OR (u.runtime = 'cc' AND u.granularity = 'request' AND u.final = 1
               AND NOT EXISTS(SELECT 1 FROM usage_events t WHERE t.session_ref = u.session_ref
                              AND t.source = 'host' AND t.granularity = 'turn'))
           OR (u.runtime <> 'cc' AND u.granularity = 'request' AND u.final = 1)
           OR (u.runtime <> 'cc' AND u.granularity = 'turn'
               AND NOT EXISTS(SELECT 1 FROM usage_events r WHERE r.session_ref = u.session_ref
                              AND r.source = 'host' AND r.granularity = 'request' AND r.final = 1))))
UNION ALL
SELECT s.node, s.runtime, s.event_id, s.request_id, s.source, s.granularity, n.session_id, s.session_ref,
       n.agent_id, n.turn_id, s.occurred_at, s.model, n.cwd, s.input_uncached, s.cache_read, s.cache_write,
       s.output, s.final, s.change_seq
  FROM (SELECT u.*, COALESCE(
                 (SELECT m.rowid FROM usage_events m WHERE m.session_ref = u.session_ref AND m.source = 'native'
                     AND m.occurred_at <= u.occurred_at ORDER BY m.occurred_at DESC, m.rowid DESC LIMIT 1),
                 (SELECT m.rowid FROM usage_events m WHERE m.session_ref = u.session_ref AND m.source = 'native'
                   ORDER BY m.occurred_at, m.rowid LIMIT 1)) AS nearest
          FROM usage_events u
         WHERE u.source = 'host' AND u.granularity = 'turn' AND u.model IS NOT NULL AND u.model <> ''
           AND EXISTS(SELECT 1 FROM usage_events x WHERE x.session_ref = u.session_ref AND x.source = 'native')
           AND NOT EXISTS(SELECT 1 FROM usage_events x WHERE x.session_ref = u.session_ref AND x.source = 'native'
                          AND x.model = u.model)) s
  JOIN usage_events n ON n.rowid = s.nearest;

-- 每条生效用量一行，只用标量子查询。wi_pick 编码"哪一级、什么结果"：
--   '<K>:<wi>' 有结果；'<K>?' 证据的 WI 不在 t_wi_known；'J!' 多个定时任务；'P' 声明待确认；
--   NULL 会话没有任何证据、也不是定时任务（未声明 WI）。
--   K：1 子代理自己的声明；D 会话声明；L 启动记录；H 本线程对内核的写入；W 受管 WI 工作区兜底；J 定时任务。
CREATE TEMP VIEW v_event_raw AS SELECT u.*,
  date(u.occurred_at, '+8 hours') AS day,
  COALESCE(
    (SELECT w.agent FROM workspaces w
      WHERE w.node = u.node AND u.cwd IS NOT NULL
        AND (u.cwd = rtrim(w.workspace_root, '/')
             OR substr(u.cwd, 1, length(rtrim(w.workspace_root, '/')) + 1) = rtrim(w.workspace_root, '/') || '/')
      ORDER BY length(rtrim(w.workspace_root, '/')) DESC LIMIT 1),
    pm_cwd_agent(u.cwd),
    (SELECT l.agent FROM t_launch l
      WHERE l.session_ref = u.session_ref AND l.kind IN ('execution', 'scheduled_session')
        AND l.agent IS NOT NULL AND l.agent <> ''
        AND l.occurred_at <= u.occurred_at
      ORDER BY l.occurred_at DESC, l.receipt_id DESC LIMIT 1),
    -- 受管工作区 …/workspaces/<组织>/<仓库>/<WI>/workspace.op_…：该 WI 的 owner。
    (SELECT o.owner FROM wi_owners o WHERE o.work_item_id = pm_cwd_wi(u.cwd)),
    -- 兜底：前面各级都判不出、且本节点没有任何工作区登记（如只剩历史记录的 TCloud）时，借别的节点的
    -- 登记：每个节点各取对该 cwd 的最长匹配，各节点结果一致才取，任一不一致就不取。绝对路径不能证明
    -- 机器身份，所以排在执行与定时启动记录之后，本节点有登记时不用。
    (SELECT CASE WHEN count(DISTINCT m.agent) = 1 THEN min(m.agent) END
       FROM (SELECT (SELECT w.agent FROM workspaces w
                      WHERE w.node = n.node
                        AND (u.cwd = rtrim(w.workspace_root, '/')
                             OR substr(u.cwd, 1, length(rtrim(w.workspace_root, '/')) + 1)
                                = rtrim(w.workspace_root, '/') || '/')
                      ORDER BY length(rtrim(w.workspace_root, '/')) DESC LIMIT 1) AS agent
               FROM (SELECT DISTINCT node FROM workspaces) n) m
      WHERE m.agent IS NOT NULL AND u.cwd IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM workspaces own WHERE own.node = u.node)),
    'unassigned') AS agent,
  COALESCE(
    -- 子代理有自己的切换点：本用量时刻及之前最近的一个（同刻依类、再依编号），早于第一个的取第一个。
    -- 两次带索引的查找；外层列只出现在 WHERE（ORDER BY 引用外层列，SQLite 3.50 报 no such column）。
    (SELECT CASE WHEN p.wi IN temp.t_wi_known THEN p.kind || ':' || p.wi ELSE p.kind || '?' END
       FROM t_subagent_points p
      WHERE u.agent_id <> '' AND p.session_ref = u.session_ref AND p.agent_id = u.agent_id
        AND p.at <= u.occurred_at
      ORDER BY p.at DESC, p.rank, p.wi LIMIT 1),
    (SELECT CASE WHEN p.wi IN temp.t_wi_known THEN p.kind || ':' || p.wi ELSE p.kind || '?' END
       FROM t_subagent_points p
      WHERE u.agent_id <> '' AND p.session_ref = u.session_ref AND p.agent_id = u.agent_id
      ORDER BY p.at, p.rank, p.wi LIMIT 1),
    -- 当时在办的 WI：本用量时刻及之前最近的切换点（同刻依 D、L、H 再依编号）
    (SELECT e.kind || ':' || e.wi FROM t_session_evidence e
      WHERE e.session_ref = u.session_ref AND e.at <= u.occurred_at ORDER BY e.at DESC, e.rank, e.wi LIMIT 1),
    -- 早于会话第一条证据的用量：归第一个 WI
    (SELECT e.kind || ':' || e.wi FROM t_session_evidence e
      WHERE e.session_ref = u.session_ref ORDER BY e.at, e.rank, e.wi LIMIT 1),
    -- 会话自己没有任何切换证据：沿用父会话在本会话开始时的归属（判出了 WI 的才取；类沿用父会话那条证据的类）。
    -- 压过本会话的受管工作区兜底（父会话的切换点是直接证据，工作区只是推断）。
    (SELECT p.pick FROM t_session_parent p WHERE p.session_ref = u.session_ref AND p.pick IS NOT NULL),
    (SELECT p.pick FROM t_session_wi p WHERE p.session_ref = u.session_ref)) AS wi_pick,
  -- 交互入口，按序取第一个有的：① 本事件之前最近一条 Relay 启动记录的渠道（feishu、telegram 等）；
  -- ② 本会话是定时任务（scheduled_session，或启动记录标 automation）→ 'automation'（App 显示"无"）；
  -- ③ 原生会话记录自带的入口（session_entrypoints，线①抽取：cli、sdk、codex_app、codex_exec、codex:<x>、
  --    pi_cli、relay、feishu、telegram 等）；④ 'unknown'。
  COALESCE(
    (SELECT l.entrypoint FROM t_launch l
      WHERE l.session_ref = u.session_ref AND l.entrypoint IS NOT NULL AND l.entrypoint <> 'automation'
        AND l.occurred_at <= u.occurred_at
      ORDER BY l.occurred_at DESC, l.receipt_id DESC LIMIT 1),
    (SELECT 'automation' FROM t_launch l
      WHERE l.session_ref = u.session_ref AND (l.kind = 'scheduled_session' OR l.entrypoint = 'automation') LIMIT 1),
    (SELECT e.entrypoint FROM session_entrypoints e
      WHERE e.session_ref = u.session_ref AND e.node = u.node AND e.runtime = u.runtime
      ORDER BY e.entrypoint, e.source LIMIT 1),       -- 同一会话多个信号（集合）：取 (entrypoint, source) 最小者
    'unknown') AS entrypoint,
  pm_model_key(u.model) AS model_key,
  (SELECT p.prompt || ',' || p.cache_read || ',' || p.cache_write || ',' || p.completion FROM prices p
    WHERE p.model_key = pm_model_key(u.model) AND p.effective_from <= date(u.occurred_at, '+8 hours')
    ORDER BY p.effective_from DESC LIMIT 1) AS rates
FROM v_usage u;

-- 最终事件：agent、wi、wi_source、entrypoint、usd_e12、state，以及未关联、未计价的具体原因。
-- 价表中缺缓存单价记 -1：该类 Token 为 0 时不影响，非 0 时整条未计价。
CREATE TEMP VIEW v_event_base AS SELECT
  r.node, r.runtime, r.event_id, r.request_id, r.source, r.granularity, r.session_id, r.session_ref,
  r.agent_id, r.turn_id, r.occurred_at, r.day, r.model, r.cwd,
  r.input_uncached, r.cache_read, r.cache_write, r.output, r.final,
  -- 以上都认不出 Agent 时，先取父会话的 Agent（t_session_parent，如 Agent 从 CC 里起的 codex exec 子会话），
  -- 再看事件已归到某个 WI 的，取该 WI 的 owner。
  CASE WHEN r.agent <> 'unassigned' THEN r.agent
       ELSE COALESCE((SELECT p.agent FROM t_session_parent p WHERE p.session_ref = r.session_ref),
                     (SELECT o.owner FROM wi_owners o
                       WHERE substr(r.wi_pick, 2, 1) = ':' AND o.work_item_id = substr(r.wi_pick, 3)), 'unassigned')
       END AS agent,
  r.entrypoint,
  CASE WHEN substr(r.wi_pick, 2, 1) = ':' THEN substr(r.wi_pick, 3) ELSE 'unassigned' END AS wi,
  CASE WHEN r.wi_pick IS NULL OR substr(r.wi_pick, 2, 1) <> ':' THEN 'unattributed'
       WHEN substr(r.wi_pick, 1, 1) IN ('1', 'D') THEN 'declared'
       WHEN substr(r.wi_pick, 1, 1) = 'L' THEN 'launch'
       WHEN substr(r.wi_pick, 1, 1) = 'H' THEN 'holder_supplement'
       WHEN substr(r.wi_pick, 1, 1) = 'W' THEN 'workspace'
       ELSE 'scheduled_job' END AS wi_source,
  CASE WHEN substr(r.wi_pick, 2, 1) = ':' THEN NULL
       WHEN r.wi_pick IS NULL THEN 'session_undeclared'
       WHEN r.wi_pick = 'J!' THEN 'scheduled_job_conflict'
       WHEN r.wi_pick = 'P' THEN 'declaration_pending'
       WHEN substr(r.wi_pick, 2, 1) = '?' AND (SELECT state FROM t_wi_inventory) = 'unavailable'
            THEN 'wi_inventory_unavailable'
       WHEN substr(r.wi_pick, 2, 1) = '?' AND (SELECT state FROM t_wi_inventory) = 'empty' THEN 'wi_inventory_empty'
       WHEN r.wi_pick IN ('1?', 'D?') THEN 'declared_wi_unknown'
       WHEN r.wi_pick = 'L?' THEN 'launch_wi_unknown'
       WHEN r.wi_pick = 'H?' THEN 'holder_wi_unknown'
       ELSE 'no_declaration' END AS unlinked_reason,
  CASE WHEN substr(r.wi_pick, 2, 1) = ':' THEN NULL
       WHEN NOT EXISTS(SELECT 1 FROM t_launch l WHERE l.session_ref = r.session_ref) THEN 'none'
       WHEN NOT EXISTS(SELECT 1 FROM t_launch l WHERE l.session_ref = r.session_ref AND l.wi IS NOT NULL) THEN 'without_wi'
       WHEN EXISTS(SELECT 1 FROM t_launch l WHERE l.session_ref = r.session_ref AND l.wi IS NOT NULL
                    AND l.occurred_at <= r.occurred_at) THEN 'before_event'
       ELSE 'after_event' END AS launch_evidence,
  r.model_key,
  CASE WHEN r.rates IS NULL OR r.input_uncached IS NULL OR r.cache_read IS NULL
            OR r.cache_write IS NULL OR r.output IS NULL THEN NULL
       ELSE pm_amount(r.rates, r.input_uncached, r.cache_read, r.cache_write, r.output) END AS usd_e12,
  CASE WHEN r.model IS NULL OR r.model = '' THEN 'model_unknown'
       WHEN r.input_uncached IS NULL OR r.cache_read IS NULL OR r.cache_write IS NULL OR r.output IS NULL
            THEN 'quantity_unknown'
       WHEN r.rates IS NULL THEN 'price_unavailable'
       WHEN pm_amount(r.rates, r.input_uncached, r.cache_read, r.cache_write, r.output) IS NULL
            THEN 'cache_price_unavailable'
       END AS unpriced_reason,
  CASE WHEN r.rates IS NULL OR r.input_uncached IS NULL OR r.cache_read IS NULL OR r.cache_write IS NULL
            OR r.output IS NULL
            OR pm_amount(r.rates, r.input_uncached, r.cache_read, r.cache_write, r.output) IS NULL THEN 'unpriced'
       WHEN r.wi_pick IS NULL OR substr(r.wi_pick, 2, 1) <> ':' THEN 'unlinked'
       ELSE 'known' END AS state
FROM v_event_raw r;

-- 用量所在会话没有任何 WI 证据、也不是定时任务（未声明 WI，要处理的异常，目标趋近于零；金额照计）：wi='undeclared'、wi_source='undeclared'、
-- state='undeclared'，与真正未关联（wi='unassigned'、state='unlinked'）分开；其余列不变。
-- 四种状态 known / unlinked / undeclared / unpriced 互斥、覆盖全部事件。
CREATE TEMP VIEW v_event AS SELECT
  b.node, b.runtime, b.event_id, b.request_id, b.source, b.granularity, b.session_id, b.session_ref,
  b.agent_id, b.turn_id, b.occurred_at, b.day, b.model, b.cwd,
  b.input_uncached, b.cache_read, b.cache_write, b.output, b.final, b.agent, b.entrypoint,
  CASE WHEN b.unlinked_reason = 'session_undeclared' THEN 'undeclared' ELSE b.wi END AS wi,
  CASE WHEN b.unlinked_reason = 'session_undeclared' THEN 'undeclared' ELSE b.wi_source END AS wi_source,
  b.unlinked_reason, b.launch_evidence, b.model_key, b.usd_e12, b.unpriced_reason,
  CASE WHEN b.state = 'unlinked' AND b.unlinked_reason = 'session_undeclared' THEN 'undeclared'
       ELSE b.state END AS state
FROM v_event_base b;

CREATE TEMP VIEW v_session_parent_evidence AS
  SELECT session_ref, parent_ref, NULL AS started_at, 'notify' AS basis FROM session_parents
  UNION ALL
  -- 排除上版保留的续接记录：启动证据必须早于任何已知的子会话用量。
  SELECT p.session_ref, p.parent_ref, p.started_at, 'tool_result' AS basis FROM session_tool_parents p
  WHERE NOT EXISTS (SELECT 1 FROM usage_events u
                     WHERE u.session_ref = p.session_ref AND u.occurred_at < p.started_at);

-- t_session_parent 的行（含义见该表）。
CREATE TEMP VIEW v_session_parent AS
  WITH RECURSIVE links AS MATERIALIZED (
         SELECT session_ref, min(parent_ref) AS parent_ref, min(started_at) AS started_at
           FROM v_session_parent_evidence GROUP BY session_ref HAVING count(DISTINCT parent_ref) = 1),
       born AS MATERIALIZED (
         SELECT l.session_ref, l.parent_ref, COALESCE(l.started_at,
                (SELECT min(u.occurred_at) FROM usage_events u WHERE u.session_ref = l.session_ref)) AS start
           FROM links l WHERE l.parent_ref <> l.session_ref),
       -- 自己的主线程有切换证据，即使证据不可用，也不沿用 WI。
       own AS MATERIALIZED (
         SELECT session_ref FROM t_session_evidence
         UNION SELECT session_ref FROM t_claims WHERE scope = 'turn' AND agent_id = ''
                  AND status IN ('accepted', 'pending') AND wi <> 'none'
         UNION SELECT session_ref FROM wi_evidence WHERE tool = 'declare' AND ok = 1 AND agent_id = '' AND wi <> 'none'
         UNION SELECT session_ref FROM t_launch WHERE (wi IS NOT NULL AND wi <> 'none') OR kind = 'scheduled_session'
         UNION SELECT session_ref FROM t_thread_writes WHERE agent_id = '' AND verified = 1),
       -- 父会话各条用量的 Agent 一次取齐，IN 条件推进 v_usage 各支以使用 usage_session 索引。
       probe AS MATERIALIZED (
         SELECT r.session_ref, r.occurred_at, r.agent FROM v_event_raw r
          WHERE r.session_ref IN (SELECT parent_ref FROM born WHERE start IS NOT NULL)),
       edges AS MATERIALIZED (
         SELECT b.*,
           b.session_ref NOT IN (SELECT session_ref FROM own) AS inherit_wi,
           COALESCE(
             (SELECT e.kind || ':' || e.wi FROM t_session_evidence e
               WHERE e.session_ref = b.parent_ref AND e.at <= b.start ORDER BY e.at DESC, e.rank, e.wi LIMIT 1),
             (SELECT e.kind || ':' || e.wi FROM t_session_evidence e
               WHERE e.session_ref = b.parent_ref ORDER BY e.at, e.rank, e.wi LIMIT 1)) AS pick,
           (SELECT p.pick FROM t_session_wi p WHERE p.session_ref = b.parent_ref AND substr(p.pick, 2, 1) = ':') AS fallback,
           NULLIF(COALESCE(
             (SELECT r.agent FROM probe r
               WHERE r.session_ref = b.parent_ref AND r.occurred_at <= b.start
               ORDER BY r.occurred_at DESC, r.agent LIMIT 1),
             (SELECT r.agent FROM probe r WHERE r.session_ref = b.parent_ref ORDER BY r.occurred_at, r.agent LIMIT 1)),
             'unassigned') AS agent
         FROM born b WHERE b.start IS NOT NULL),
       -- 从唯一父链的顶端向下走。循环与挂在循环上的会话没有起点。
       -- 每条边在自己的启动时刻求值，父会话的工作区兜底排在它已沿用的 WI 之后。
       resolved(session_ref, parent_ref, start, pick, agent) AS (
         SELECT e.session_ref, e.parent_ref, e.start,
                CASE WHEN e.inherit_wi THEN COALESCE(e.pick, e.fallback) END, e.agent
           FROM edges e WHERE NOT EXISTS (SELECT 1 FROM edges p WHERE p.session_ref = e.parent_ref)
         UNION ALL
         SELECT e.session_ref, e.parent_ref, e.start,
                CASE WHEN e.inherit_wi THEN COALESCE(e.pick, p.pick, e.fallback) END, COALESCE(e.agent, p.agent)
           FROM resolved p JOIN edges e ON e.parent_ref = p.session_ref)
  SELECT * FROM resolved;
