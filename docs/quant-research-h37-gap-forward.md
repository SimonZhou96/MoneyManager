# H37 数据缺口、前向记录与提醒运行核查（Phase 1+2 报告）

> 状态：**Phase 1+2 核查已完成，H37-LIVE 前向待验证**。Phase 1 完成数据新鲜度、独立副本、8 处 16 根历史缺口的官方证据核验与分类；Phase 2 完成本机提醒运行证据、前向记录核查、原验收标准与当前 0 笔状态审计，仅登记可审计前向记录方案，未修改 H37-LIVE 规则、提醒、`live.json`、生产配置、原 D40 或已有 `reg_ext_20261231` 副本；未 commit、未 push。

## 1. 方案与范围

本阶段遵循正式 spec 中的[核查方案](quant-research-h37-spec.md#h37-数据缺口前向记录与提醒运行核查方案2026-12-31)。规则是：不插值、不前向填充、不假设无交易；未经官方证据核实的根不得进入分析；所有结果先写入研究文档与项目内产物；原 D40 和已有扩展副本必须逐字节保留。

Phase 1 回答两个问题：最新已收盘 4h 柱是否已被独立副本覆盖，以及 8 处 16 根历史缺根是否可由 Binance 官方 4h/1h/5m/1m 接口或官方 Public Data 归档核实补回。后续执行并已在第 7–10 节写入 Phase 2：本机提醒安装/运行证据、真实前向记录、当前样本进度、原验收标准和可审计前向记录方案；Phase 2 不改提醒或线上。

复现脚本：[verify_h37_gaps.py](../stock_screener/scripts/verify_h37_gaps.py)。本次只读原 D40、现有扩展副本和 Binance 官方公开源；脚本不写线上或提醒文件。

## 2. 最新已收盘柱与独立副本

核查时间：**2026-12-31 07:18:28 UTC（15:18:28 北京时间）**。按 `close_time < now` 规则，最新已收盘 4h 柱为 **2026-12-31 00:00:00 至 03:59:59.999 UTC**，即北京时间 **2026-12-31 08:00:00 至 11:59:59.999**。

| 数据集 | 起止（open_time，UTC） | 行数 | SHA256 | 检查 |
| --- | --- | ---: | --- | --- |
| 原 D40（只读） | 2017-08-17 04:00 至 2026-12-28 00:00 | 20,504 | `0cc55522eb9bae4a8b15de7f1a76aaaee40851c16b6c606e8509305ac4768569` | 运行前后哈希一致；保留 16 个历史缺根；未写入 |
| 现有独立扩展副本 | 2017-08-17 04:00 至 2026-12-31 00:00 | 20,522 | `4553ea1c91c7d5c8517eee352a3311258bb8382f7ba33e8289f818eb0db8d983` | 已覆盖最新已收盘柱；无重复、全部 4h 对齐；运行前后哈希一致；未写入 |
| 本次新独立副本 | — | 0 | — | 无需新建：现有扩展副本已覆盖最新已收盘柱，未触发补拉 |

现有扩展副本比原 D40 多 18 根，新增段无缺口、无重复；原 D40 保留的 16 根历史缺根在扩展副本中仍为 16 根、8 个缺口。原始检索与哈希证据见 [data_audit.json](h37-gap-forward/data_audit.json)。

## 3. 官方证据的获取方式与结果

### 3.1 Binance Data API（4h/1h/5m/1m）

对每个缺口调用 `https://data-api.binance.vision/api/v3/klines`，参数固定为 `symbol=BTCUSDT`、`limit=1000`：4h 查询从缺口前一现有柱到后一现有柱，覆盖缺口前后；1h/5m/1m 查询覆盖全部缺失范围。4 个时间粒度和 8 个缺口共 32 次请求，全部 HTTP 200；8 次 4h 响应各返回**缺口前后 2 根现有边界柱**、在目标缺失窗口内返回 0 行，24 次 1h/5m/1m 响应均返回 0 行。每次请求的 URL、HTTP 状态、原始响应和 SHA256 保存在 [api_manifest.csv](h37-gap-forward/api_manifest.csv) 与 [evidence/api/](h37-gap-forward/evidence/api/) 下的 32 个原始 JSON 文件。

### 3.2 Binance Public Data 官方归档

下载并解析 33 个 Binance Public Data 现货官方 ZIP，全部 HTTP 200、无错误：4h 月度归档 8 个、4h 日度归档 9 个、1h 月度归档 8 个、1m 月度归档 8 个。逐个归档记录 URL、大小、SHA256、行数和解析状态于 [archive_manifest.csv](h37-gap-forward/archive_manifest.csv)；边界附近的 4h/1h/1m 原始行保存在 [archive_boundary_rows.csv](h37-gap-forward/archive_boundary_rows.csv)。

在每个缺失 4h 柱的目标窗口内，官方 4h/1h/1m 归档行数均为 **0**；5m 未另下载归档，但 5m 官方 API 也全部返回 0 行。1m 月度归档在缺口边界存在原始时间戳与日度归档/API 的规整化差异（例如缺口 1 的月度 1m 从 `2018-02-09 09:59:14.789 UTC` 恢复，而 API/日度 1m 首条规整为 `10:00:00 UTC`），但两者在待判定的 4h 缺失窗口内都没有任何行，因此不影响分类，也没有可聚合的完整子周期。

### 3.3 官方维护/停机公告检索

尝试访问 Binance Support 公告页 `https://www.binance.com/en/support/announcement` 与 `https://status.binance.com/`，前者连接失败、后者连接被重置，均未取得官方公告证据；记录见 [announcement_checks.csv](h37-gap-forward/announcement_checks.csv)。因此本报告将 16 根都归为“交易所无数据/停机”中的**交易所无数据**：依据是 Binance 多个官方数据接口与官方归档在目标窗口一致无行，**不声称已由维护公告确认停机原因**。

## 4. 逐处缺口与逐根分类

### 4.1 8 处缺口汇总

下表 UTC 时间为 `open_time`；实际无成交窗口由官方 1m 归档中相邻的最后一根与第一根可用分钟柱计算，用来解释缺口是否只是恰好缺少整 4h 柱。API 列顺序为 4h/1h/5m/1m；归档列顺序为 4h/1h/1m。

| 缺口 | 前一现有柱 → 后一现有柱（UTC） | 缺 4h 根数 | 官方 1m 实际无数据窗口（UTC） | 无数据分钟 | API 行数 | 归档行数 | 分类 | 可补回 |
|---:|---|---:|---|---:|---:|---:|---|---:|
| 1 | 2018-02-08 00:00 → 2018-02-09 08:00 | 7 | 2018-02-08 00:29 → 2018-02-09 09:59:14.789 | 2,010 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |
| 2 | 2018-06-26 00:00 → 2018-06-26 12:00 | 2 | 2018-06-26 02:00 → 12:00 | 600 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |
| 3 | 2018-07-04 00:00 → 2018-07-04 08:00 | 1 | 2018-07-04 00:23 → 08:00 | 457 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |
| 4 | 2018-11-14 00:00 → 2018-11-14 08:00 | 1 | 2018-11-14 02:00 → 09:00 | 420 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |
| 5 | 2019-03-12 00:00 → 2019-03-12 08:00 | 1 | 2019-03-12 02:00 → 08:00 | 360 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |
| 6 | 2019-05-15 00:00 → 2019-05-15 12:00 | 2 | 2019-05-15 03:00 → 13:00 | 600 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |
| 7 | 2019-08-15 00:00 → 2019-08-15 08:00 | 1 | 2019-08-15 02:00 → 10:00 | 480 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |
| 8 | 2020-02-19 08:00 → 2020-02-19 16:00 | 1 | 2020-02-19 11:36 → 17:30 | 354 | 0/0/0/0 | 0/0/0 | 交易所无数据/停机 | 0 |

每个缺口的可检索汇总表在 [gap_summary.csv](h37-gap-forward/gap_summary.csv)。实际无数据窗口比“缺失的完整 4h 柱数”更长，说明缺口两侧的现有 4h 柱也可能是截短柱（D40 的 `close_time` 也记录了 2018-02-08 00:28:14.788、2018-07-04 00:22:25.551、2020-02-19 11:35:32.286 等短柱）。

### 4.2 逐根分类

逐根证据文件 [missing_bar_classification.csv](h37-gap-forward/missing_bar_classification.csv) 有 16 行，每行含目标柱 open/close（UTC/CST）、4 个 API 粒度行数、3 个归档粒度行数与分类。16 根均为 `交易所无数据/停机`（官方无数据），未确定 0 根，本地漏采 0 根。

| 缺口 | 缺失的 4h 柱 open（UTC） | 逐根分类 |
|---:|---|---|
| 1 | 2018-02-08 04:00、08:00、12:00、16:00、20:00；2018-02-09 00:00、04:00 | 7 根均为交易所无数据/停机 |
| 2 | 2018-06-26 04:00、08:00 | 2 根均为交易所无数据/停机 |
| 3 | 2018-07-04 04:00 | 交易所无数据/停机 |
| 4 | 2018-11-14 04:00 | 交易所无数据/停机 |
| 5 | 2019-03-12 04:00 | 交易所无数据/停机 |
| 6 | 2019-05-15 04:00、08:00 | 2 根均为交易所无数据/停机 |
| 7 | 2019-08-15 04:00 | 交易所无数据/停机 |
| 8 | 2020-02-19 12:00 | 交易所无数据/停机 |

**补回情况：0 根。** 没有任何一根缺失 4h 柱同时得到官方 4h 数据，或由连续完整的 1h/1m 官方子柱聚合成可核验 4h 柱；因此没有创建 gap-filled 独立副本，也没有新的补齐后账户重放。`verified_replacement_rows.csv` 为空表，`summary.json` 的 `verified_recoverable_bars=0`。

## 5. 残余风险与影响范围

16 根缺根都约等于官方多粒度数据共同缺失的交易所无数据窗口，不是当前可以安全合成的本地漏采。保留原 D40 与现有扩展副本的缺根后，残余风险如下：

- A1 的 20 根 SMA 窗口有 1 个信号直接跨过缺口；A6 的 60 根直接回看窗口没有直接跨缺口，但 EMA/MACD 的递归历史在缺口之后仍按压紧后的现有行计算，无法恢复真实连续时间下的数值。
- 原 D40 的 103 笔基准中有 2 笔持仓跨越缺口：2018-07-04（A1，MA 离场，原净收益 +2.35%）和 2020-02-19（A6，MA 离场，原净收益 -0.68%）。这两笔在无交易窗口内没有可成交价格，但真实盘中止损/开盘跳空仍不可观察。
- 先前完整体检的保守缺口压力（跨缺口即假定缺失期间触及 8% 止损）曾使 1 笔原盈利转亏、基准夏普降至 0.822、最大回撤扩至 -22.93%；因为本次补回 0 根，该压力情景仍然是残余上界，不能从基准中删除。[健康检查结果](h37-healthcheck/gap_impact.csv) 可作交叉引用。
- 若后续 Phase 2 使用前向样本或提醒状态，不得把本次“无数据”缺根合成成交易，也不得把无交易窗口当成可交易时段；新的前向与提醒审计必须与本次缺口结论分开报告。

## 6. Phase 1 结论与归档

Phase 1 已完成：最新已收盘柱覆盖检查通过；原 D40 与现有扩展副本均未改动；8 处 16 根缺根全部有 Binance 官方 API 与官方归档证据支持，全部归为 **交易所无数据/停机（无可用官方行情）**，本地漏采 0、未确定 0、可补回 0；没有新建 gap-filled 副本，没有运行补齐后重放。官方维护公告站点在当前网络不可访问，因此未确认具体停机/维护公告原因。Phase 2 结果见下文。

产物索引：

- 数据与副本：[data_audit.json](h37-gap-forward/data_audit.json)
- 缺口与逐根分类：[gap_summary.csv](h37-gap-forward/gap_summary.csv)、[missing_bar_classification.csv](h37-gap-forward/missing_bar_classification.csv)、[archive_boundary_rows.csv](h37-gap-forward/archive_boundary_rows.csv)
- 请求与归档证据：[api_manifest.csv](h37-gap-forward/api_manifest.csv)、[archive_manifest.csv](h37-gap-forward/archive_manifest.csv)、[evidence/api/](h37-gap-forward/evidence/api/)、[announcement_checks.csv](h37-gap-forward/announcement_checks.csv)
- 汇总：[summary.json](h37-gap-forward/summary.json)、[verified_replacement_rows.csv](h37-gap-forward/verified_replacement_rows.csv)（0 行）
- 脚本：[verify_h37_gaps.py](../stock_screener/scripts/verify_h37_gaps.py)

## 7. Phase 2：本机提醒与真实前向证据

Phase 2 只读核查时间：**2026-12-31 07:33:59 UTC（15:33:59 北京时间）**。复现脚本：[audit_h37_forward_reminder.py](../stock_screener/scripts/audit_h37_forward_reminder.py)。以 `PYTHONDONTWRITEBYTECODE=1 python3 stock_screener/scripts/audit_h37_forward_reminder.py` 从项目根目录复核。只读取运行文件的必要字段和安全元数据。`.env` 仅查存在性。

| 检查项 | 路径/对象 | 结果 |
| --- | --- | --- |
| 提醒运行目录 | `~/Library/Application Support/MoneyManager/h37/` | **不存在** |
| `live.json` | 上述目录/live.json | **不存在**，无 position/events 可解析 |
| `worker.log` | 上述目录/worker.log | **不存在**，无最近成功运行或错误日志 |
| `worker.lock` | 上述目录/worker.lock | **不存在** |
| `state.json` | 上述目录/state.json | **不存在** |
| `code/.env` | 上述目录/code/.env | **不存在**；只查存在性，内容从未打开 |
| LaunchAgent plist | `~/Library/LaunchAgents/com.moneymanager.h37.plist` | **不存在** |
| launchd 服务 | `launchctl print gui/502/com.moneymanager.h37` / `launchctl list` | print 返回 113（未找到），list 返回 0、无匹配。当前用户未加载，PID、最后退出码均不可得 |
| 相关进程 | 当前用户进程名匹配 `worker.h37_alert` 或 `h37_alert.py` | 无匹配进程 |
| H37 命名状态/日志搜索 | `~/Library/Application Support/MoneyManager/`、`~/Library/Logs/`、`~/Library/LaunchAgents/` 及项目目录，按文件名分目录、限定深度检索 | 未找到对应运行日志或状态 |

表内缺失文件的时间戳、大小和内容均不可得。**本环境可核实的真实前向记录为 0 条**，最近运行、最近成功时间、成功或失败次数、实际仓位、事件和成交均不可核实。结论仅覆盖本机当前用户与所列路径。安全元数据见 [phase2_reminder_audit.json](h37-gap-forward/phase2_reminder_audit.json) 和 [phase2_audit_summary.csv](h37-gap-forward/phase2_audit_summary.csv)。

## 8. 冻结规则、原验收标准与当前前向样本

### 8.1 规则与边界

线上规则保持 [H37-LIVE 线上生效版](quant-research-h37-spec.md#h37-live-线上生效版2026-12-28)不变：BTCUSDT 现货 4h；A1 为 SMA20 上穿 EMA50 且信号柱买盘占比 >50%，A6 为 MACD 柱三重底近似；信号 t 收盘确认，t+1 4h 开盘买入；8% 硬止损先于收盘跌破 SMA20 的次根开盘离场；单仓不重叠、不设止盈和到期、每边 13bp（10bp 费 + 3bp 固定滑点）。生效柱为 2026-12-28 00:00 UTC 的 4h K 线；前向样本从 **2026-12-28 04:00 UTC 之后买入**的交易算起，生效前交易均为样本内。

### 8.2 原验收标准（未改变）

正式 spec [生效后的约定](quant-research-h37-spec.md#h37-live-线上生效版2026-12-28)原文为：

> 规则和参数自本节起不再修改；任何改动须新开编号登记，并且不得用生效后的前向交易来选参数。前向样本从 2026-12-28 04:00 UTC 之后买入的交易算起，逐笔记录信号时间、买卖价和净收益。满 30 笔或满 12 个月（先到者）时评估：前向每笔均值为正且夏普不低于同期持有，视为获得前向支持；否则停止使用。在此之前该规则状态为"样本内候选，样本外未通过，前向待验证"，不建议投入超过可以承受全部损失的资金。

该原文在本次 Phase 2 核查中保持不变。群主已取消“提高胜率”的目标，胜率和“原 45 赢家最多丢 4 笔”只作描述，**不是**验收标准；它们不能替代上述“前向样本满 30 笔或满 12 个月先到者、前向每笔均值为正且夏普不低于同期持有”的原条款。

### 8.3 当前样本状态：离线重算与真实前向分开

核查时最新已收盘 4h 柱仍为 **2026-12-31 00:00–03:59:59.999 UTC**，Phase 1 核验过的现有扩展副本覆盖到该柱且哈希仍为 `4553ea1c91c7d5c8517eee352a3311258bb8382f7ba33e8289f818eb0db8d983`。以 H37-LIVE A1/A6 和已有账户回放入口重算 Phase 1 已验证的扩展副本，基准复现 103 笔。生效柱（2026-12-28 00:00 UTC）及之后至最新收盘：**0 个原始 A1/A6 信号、0 笔前向交易、0 个未平仓**。前向观察时间约 **3.00 天（2 天 23:59:59.999）**，约 0.10 个月。

| 口径 | 结果 | 可支持什么结论 |
| --- | --- | --- |
| 离线重算（扩展副本、H37-LIVE 固定规则） | 0 个原始信号、0 笔交易、0 未平仓 | 只能说明该历史窗口在回放数据中没有触发信号 |
| 真正前向记录（本机提醒实际运行） | 本环境无 live.json/worker.log/LaunchAgent/进程，可核实真实前向事件为 0 条，真实持仓和成交未知 | 未取得当前用户实际运行的证据 |
| 原验收进度 | **0/30 笔**；整月进度 **0/12 个月**（约 0.10 个月） | 远未达到评估时点，均值、夏普均不可评估 |

当前没有有效前向样本，无法估计每笔均值、日净值与相对同期持有的夏普。约 3 天是行情覆盖窗口，真实记录覆盖时长未知。短观察期与日志缺失限制了结论范围，原评估时点尚未到达。详见 [phase2_forward_state.json](h37-gap-forward/phase2_forward_state.json)。

## 9. 可审计的前向记录方案（仅方案，未实施）

本节只提出方案；不创建或修改 `live.json`、提醒文件、服务或任何配置。若后续批准实施，目标是让每个原始信号和每次状态变化都可从不可变事件日志中重放并独立对账，而不是依赖可覆盖的单文件状态。

### 9.1 只追加事件日志与校验链

采用 `forward_events.jsonl` 只追加记录，每条包含 `seq`、`run_id`、`schema_version`、`recorded_at_utc`、`event_type`、`payload`、`prev_hash`、`record_hash`；`record_hash = sha256(canonical_json({prev_hash, payload, header}))`，前一条哈希作为后一条 `prev_hash`。每次运行写 `run_id` 和起止清单；每日把末条哈希和条数保存到独立、只读的校验清单，供复核者发现日志回改或截尾。事件不得原地修改；纠错只能追加 `correction` 事件引用原 `seq`，保留原记录。只追加数据与计算代码分离；任何缺失字段写 `null` 并另记 `anomaly`，不得补造。

### 9.2 必填记录字段

| 组 | 必填字段 | 说明 |
| --- | --- | --- |
| 规则版本 | `rule_version`、`rule_spec_hash`、`code_commit`、`params_hash`、`evaluation_cycle_id` | 对 H37-LIVE 规则文本、参数和执行代码做规范化哈希；评估期内不得改哈希 |
| 时间与标的 | `signal_time_utc/cst`、`decision_time_utc/cst`、`symbol`、`interval`、`bar_open_time`、`bar_close_time` | 决策必须发生在 K 线已收盘之后；UTC/CST 双写，禁止用未来柱 |
| 行情快照 | `data_source`、请求参数、HTTP 状态、`snapshot_sha256`、`raw_snapshot_path`、`bar_closed` | 每次拉取的原始响应或规范化文件按内容寻址保存；不得用事后重拉替换当时快照 |
| 信号判定 | `signal_id`、`A1/A6` 布尔值、`signal_fired`、各指标当时值（SMA20、EMA50、买盘占比、A6 三低点柱值与价格低点、ATR14） | 所有原始信号（包括未成交）都记录；指标值来自该快照，不只存布尔结果 |
| 跳过/阻断 | `decision`、`skip_reason`（如持仓占用、单仓、数据缺失、边界不足、人工否决）、阻塞仓位引用 | 区分“没有信号”“有信号但因持仓被阻挡”“数据缺测不能判” |
| 执行与成本 | `execution_mode`（paper_next_open/actual_order）、`order_time`、`fill_time`、`order_price`、`fill_price`、`fee`、`slippage`、`cost_bps`、滑点假设或成交回执引用 | 现提醒是模拟次根开盘价，不得标成交易所真实成交；实际下单另存交易所回执号 |
| 仓位与退出 | `position_id`、`quantity`、`entry_price`、`stop_price`、`exit_trigger_time`、`exit_reason`、`exit_price`、`holding_bars`、`gross_return`、`net_return` | 止损、收盘跌破 SMA20、期末未平分别编码；硬止损优先与 SMA20 的判定次序可复算 |
| 权益与对账 | `equity_before`、`equity_after`、`cash`、`position_mark`、`cumulative_equity`、`reconcile_status` | 逐笔净收益与账户净值链路核对；不只在状态文件中保存末值 |
| 通知与运行 | `run_id`、`check_time`、`delivery_channel`、`delivery_status`、`sent_at_utc`、`acknowledged_at_utc`、`delivery_receipt_id`、`failure_retry_count` | 只存渠道类型、状态与回执 ID；不写 webhook、token、cookie、`.env` 内容 |
| 校验 | `prev_hash`、`record_hash`、`source_snapshot_sha256`、`reconcile_diff` | 支持重放、逐条完整性校验和差异定位 |

每条原始信号记录必须有唯一 `signal_id`（如 `symbol+interval+bar_close_time+rule_version`）；成交/跳过/离场均通过 `signal_id` 关联。`offline_backtest` 记录必须带 `evidence_class=offline_replay` 和回放快照哈希，`true_forward` 必须带 `evidence_class=true_forward`、运行 `run_id` 和实际时钟，另标在时处理或事后补查，并保留通知状态。回执缺失显式标明，不能据此删去已记录的原始信号。事后补查和离线结果不得补入及时运行的样本。模型成交和交易所实际成交分别统计。

### 9.3 预先冻结的评估与独立复核

1. 评估开始前冻结规则版本/参数哈希、执行时点、数据口径、费用 13bp/边、8% 止损、SMA20 离场、单仓无重叠，以及原验收原文“满 30 笔或满 12 个月（先到者），前向每笔均值为正且夏普不低于同期持有”。提高胜率及“原 45 赢家最多丢 4 笔”仅作描述，不进入验收门槛。
2. 拟以第 30 笔完整交易或前向起算满 12 个月先到者为固定评估时点。每笔均值取已平仓交易扣费后收益的算术均值，未平仓另列并按末次已收盘价格盯市。策略与同期 BTC 买入持有采用同一 UTC 窗口、初始资金、日末估值及成本口径。日收益含空仓日，按 365 天年化、无风险利率为零。评估前固定计算定义。夏普所需序列缺失或方差为零时记不可评估。
3. 同时输出离线回放和真实前向两套表，真实前向为主，另列每个原始信号（含跳过）的原因、缺失/异常、发送失败重试和未平仓；不把离线结果填进真实前向样本。
4. 由未参与运行的复核者从不可变事件日志、原始行情快照和固定代码重新计算每个信号、每笔净收益、累计权益、日频夏普及同期 BTC 持有基准；差异逐条记录并保留，不覆盖原始日志。若样本量、事件链或数据快照不完整，结论写为“不可评估/证据不足”，不宣称通过。
5. 评估若未达到原条款，按原文停止使用；若达到，只形成“获得前向支持”的审计结论，不自动改变线上规则。任何后续规则变更须新开编号、新版本哈希和新前向样本，不能倒用本批样本选参。

## 10. Phase 1+2 结论与验收状态

- Phase 1 的 16 根历史缺根核验结果保留：16/16 为交易所无数据/停机，可补回 0，原 D40 与现有扩展副本均未改。
- Phase 2 在本环境未找到提醒安装目录、`live.json`、`worker.log`、`worker.lock`、`code/.env`、LaunchAgent plist、加载服务或运行进程；没有真实前向运行证据，不能确认提醒是否在其他环境运行。
- 离线扩展副本在生效后窗口仍为 0 原始信号、0 笔交易、0 未平仓；原验收进度 **0/30 笔、0/12 个月**（观察约 3 天），均值和夏普不可评估，未达到原前向验收时点。
- 原 H37-LIVE 规则和原前向验收标准未改；提高胜率目标已取消，胜率/最多丢 4 个原赢家仅作描述，不作为验收。可审计前向记录方案已写明但未实施，未新建或修改任何提醒/配置文件。

Phase 2 产物：[phase2_reminder_audit.json](h37-gap-forward/phase2_reminder_audit.json)、[phase2_forward_state.json](h37-gap-forward/phase2_forward_state.json)、[phase2_audit_summary.csv](h37-gap-forward/phase2_audit_summary.csv)、[audit_h37_forward_reminder.py](../stock_screener/scripts/audit_h37_forward_reminder.py)。
