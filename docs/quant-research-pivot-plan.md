# 从"单标的日线方向预测"转向三条可验证路线：实现方案与落地路径

输入、计算口径、交付物和验收以[量化研究交付规格](quant-research-pivot-spec.md)为准。

## 1. Context（为什么做）

现状：仓库的预测模型在"单个指数 × 次日方向"上准确率约 50%。上一轮结论是问题出在**问法**而不是模型：
应改为 ①截面排序 ②预测波动/区间 ③只在事件窗口下注。本方案把这三步落到仓库里，并给每一步设定**可证伪的验收门槛**，不过门槛就停，不做产品化。

### 摸底后与原假设不同的四个事实（方案据此调整）

| 发现 | 证据 | 对方案的影响 |
|---|---|---|
| 没有个股层面的预测模型，现有 ML 全是 3 个指数的时序模型（Ridge / Huber / sklearn `HistGradientBoostingRegressor`），LightGBM 未被任何代码使用，`.venv` 里也没装 | `scripts/run_index_next_session_backtest.py:43-48` | 第一步不是"改标签"，而是新建个股截面面板；默认模型用已在用的 sklearn HGB，LightGBM 作为可选 |
| DB 里**没有 K 线历史表**（`stock_kline_cache` 已不存在，`db.get_kline_cache` 等方法不存在），K 线全靠按需抓取 | `db.py` 中 grep 0 命中；`tests/backtest_momentum_rotation.py` 调用的方法不存在 | 必须先建一个研究用的本地行情面板（阶段 0） |
| 次日高低价是"60 日滚动中位数比例"启发式，评估只有 MAE；仓库无任何区间型波动率估计量 | `web/index_outlook.py:90-134` | 第二步先补评估体系，再上 HAR 类模型 |
| 盈利修正/热点/政策信号都是筛选当时的实时快照（Tavily + 关键词），没有时点历史；没有任何结构化财报数据源 | `strategizers.py:673-793`，`scoring/market_cache.py:702-801` | 第三步要先建带披露日的财报事件表；新闻类信号只能做前推检验 |

顺带发现一个影响回测可信度的问题：`MomentumRotationRunner` 接收了 `commission_rate/slippage_rate` 但从未扣费（`quant_lab/strategies/momentum_rotation.py:356-357, 472`），现有动量轮动回测结果是零成本的。本方案在阶段 4 修复，不在前面顺手改。

---

## 2. 总体结构

新增一个与线上链路隔离的研究包，沿用现有脚本约定（文件快照输入 → `--output-dir` 输出，见 `scripts/run_index_*_backtest.py`）：

```
stock_screener/research/            # 新建，纯函数为主，不 import web/、不写线上表
  panel_store.py                    # 阶段0：行情面板下载/增量/读取
  universe.py                       # 阶段0：按日期的可交易股票池过滤
  features.py                       # 步骤1：截面因子（向量化）
  labels.py                         # 步骤1：前瞻收益标签
  xs_eval.py                        # 步骤1：IC / 分组 / 组合模拟 / 显著性
  walkforward.py                    # 步骤1：带 purge+embargo 的滚动前推
  vol_estimators.py                 # 步骤2：Parkinson/GK/RS/Yang-Zhang
  range_models.py                   # 步骤2：HAR-X + 分位数 + 共形校准
  range_eval.py                     # 步骤2：QLIKE/覆盖率/区间得分
  earnings_events.py                # 步骤3：财报事件抓取与 SUE/EAR
  event_study.py                    # 步骤3：CAR 事件研究
stock_screener/scripts/
  build_research_panel.py           # 阶段0 入口
  run_xsection_backtest.py          # 步骤1 入口
  run_index_range_backtest.py       # 步骤2 入口
  sync_earnings_events.py           # 步骤3 入口（写 DB）
  run_event_study.py                # 步骤3 入口
  eval_live_signal_forward.py       # 步骤3d 入口（检验已有实盘打分）
stock_screener/requirements-research.txt   # pyarrow（必需），lightgbm（可选）
```

研究阶段不动线上三种运行模式（desktop / web / shell）。只有通过验收门槛的部分才在阶段 4 接入线上。

---

## 3. 阶段 0：研究用行情面板（三步共用的地基）

**输入**
- 股票池：`MarketDatabase.get_stocks(market)`（`db.py:1391`）与 `stock_index_constituents` 表。首期范围：A = 沪深300+中证500（约 800 只），US = S&P500+纳指100（约 520 只），HK = 恒指+国企+恒科（约 150 只，广度小，排最后）。
- 行情：2019-01-01 至今的日线前复权 OHLCV。

**实现**
- `panel_store.py` 用 `yf.download` 分批抓取，严格遵守 Fix Log 的频控约定：每批 ≤25 只、`yf_sleep()`、`@retry_on_rate_limit`、crumb 失效时 `reset_yf_session()`（均在 `yf_ratelimit.py`）；代码转换复用 `kline_fetcher.py` 的 `_to_yf_code()`（港股 4 位补零等坑已处理）。
- 资源生命周期：整个下载过程复用一个受管理的 session，在最外层 `finally` 关闭；脚本单线程，不触发 akshare/V8 并发问题。
- 调用量估算：约 1470 只 ÷ 25 = 59 次批量请求，按市场分三次运行（每次 <950 只，低于 Yahoo 单会话上限），每批间隔 3s+，全量约 5–8 分钟。之后只做增量（每日 59 次请求以内）。
- 存储：`data/research/bars/{market}.parquet`（加入 `.gitignore`），长表 `date, code, open, high, low, close, volume`。不进 MySQL，理由：历史上 DB K 线缓存因过期挡住新鲜数据出过问题（Fix Log 2026-06-22 P0），研究数据与线上缓存分离更安全。
- 质量校验：`(code,date)` 去重；剔除 OHLC 非正或 high<low 的行；记录每只股票的首末日期与缺失率到 `panel_meta.json`。

**输出**：parquet 面板 + `panel_meta.json`（覆盖只数、日期范围、缺失统计）。

**`universe.py`：按日期的可交易过滤**（全部只用当日及之前的数据）
- 上市满 250 个交易日；近 20 日成交额中位数高于阈值（A ≥ 5000 万元，US ≥ 500 万美元，HK ≥ 2000 万港元，阈值做成参数）。
- A 股额外剔除成交额最低的 30%，作为"壳价值"小票的近似剔除（Liu, Stambaugh & Yuan 2019 的做法是按市值剔除最小 30%，这里没有时点市值，用成交额代替）。
- 停牌近似：当日成交量为 0。涨停不可买近似：A 股当日涨幅 ≥ 9.8%（创业板 300/科创板 688 为 ≥ 19.8%）且收盘=最高。

**必须写进每份报告的已知偏差**
- **幸存者偏差**：成分股表只有当前成分，没有历史进出记录，已退市/被剔除的股票不在面板里，多头收益会被高估。缓解手段只有两个：重点看多空 IC 而非多头绝对收益；验收门槛按偏高设定。
- **前复权**：价格水平会随除权变化，所以因子只用比值/收益率类，不用绝对价格。
- **市值、PE、PB、行业**：`stock_pools` 里只有当前快照，不是时点数据。市值/估值类因子在第一版**不进入回测**；行业只用于中性化并注明。

---

## 4. 步骤 1：截面排序研究

### 4.1 思路
不预测"某只股票明天涨不涨"，预测"同一天里哪些股票未来 5 日相对更强"。评估单位是每天一个截面的秩相关（Rank IC），收益来自大量弱信号的分散下注。

### 4.2 输入 → 输出

| | 内容 |
|---|---|
| 输入 | 阶段 0 面板；`universe.py` 的逐日股票池；可选的行业映射 |
| 特征矩阵 | 行 = (date, code)，列 = 约 40 个因子，逐日截面做 1%/99% 缩尾后映射为 [-0.5, 0.5] 的秩（Gu, Kelly & Xiu 2020 的做法），缺失填 0 |
| 标签 | `fwd_ret_h = open[t+1+h] / open[t+1] − 1`，h ∈ {1, 5, 10, 20}，主目标 h=5；逐日减去截面均值后取秩。用 t+1 开盘成交，避免"收盘算信号、收盘成交"的前视 |
| 输出目录 | `output/xsection/{market}/{run_id}/`：`factor_ic.csv`（单因子 IC 表）、`ic_daily.csv`、`quantile_returns.csv`、`portfolio_equity.csv`、`summary.json`、`report.md` |

### 4.3 因子清单（全部由日线 OHLCV 计算）

| 组 | 因子 | 出处 |
|---|---|---|
| 动量 | 20/60/120 日收益，12-1 月动量（252 日跳过最近 21 日） | Jegadeesh & Titman (1993) |
| 短期反转 | 1 日、5 日收益 | Jegadeesh (1990)；A 股反转强、动量弱见 Liu, Stambaugh & Yuan (2019) |
| 波动 | 20/60 日波动率、下行波动、对等权市场回归的特质波动 | Ang, Hodrick, Xing & Zhang (2006) |
| 彩票特征 | 过去 20 日最大单日涨幅（MAX） | Bali, Cakici & Whitelaw (2011) |
| 流动性 | Amihud 非流动性（20 日 \|ret\|/成交额均值）、成交额对数、量比（成交量/60 日均量） | Amihud (2002)；Leippold, Wang & Zhou (2022) 发现 A 股最重要的是流动性类信号 |
| 日内结构 | 隔夜跳空、日内收益、振幅、收盘在当日区间的位置及其 3/5/20 日滚动和 | **复用** `scripts/run_index_next_session_backtest.py:20` 的 `local_history()` |
| 技术指标 | RSI14、MACD 柱/收盘价、ATR/收盘价、布林带 %b | **复用** `strategy.py` 的 `calculate_rsi`(1219)、`calculate_macd`(133)、`calculate_atr`(161)、`calculate_bollinger_bands`(148) |
| 能量相位 | `ke_path`、`ke_consistency`、`pe_norm`、`epr`、`delta_e_5` | 你自己的框架（`strategy.py:1326 analyze_energy_phases`）。该函数按单日调用，面板上要调 ~190 万次，所以在 `features.py` 里写向量化版本，并用一致性测试对齐原函数 |

把能量相位放进来的目的，是用同一把尺子检验现有规则体系里的指标到底有没有截面信息。

### 4.4 模型阶梯（后一级必须显著胜过前一级才保留）

1. 单因子 IC 表（不建模）。
2. 等权合成：对验证期 IC 方向一致的因子按符号等权相加。这是必须被击败的基准。
3. Ridge（`sklearn`，沿用 `make_pipeline(StandardScaler(), Ridge)` 写法）。
4. `HistGradientBoostingRegressor`（已是仓库约定；浅树、强正则，参数从现有 `builders` 出发）。
5. 可选：LightGBM `lambdarank`。前提是 Python 3.14 下能装上 wheel，装不上就跳过，不阻塞。

### 4.5 验证协议

- 滚动前推：每月重训，训练窗为此前 3 年（滚动）；与现有脚本的按月 walk-forward 一致。
- **Purge + Embargo**：标签跨 h 天，训练集末尾 h+1 个交易日的样本丢弃，避免标签重叠泄漏（López de Prado 2018, 第 7 章）。
- 时间切分：训练起点 2019；**超参与因子方向只在 2022–2023 上选**；2024-01 至今为不可触碰的测试集，只跑一次。沿用现有脚本 `VAL_START/TEST_START` 的约定。
- 记录"试验次数"（跑过多少组配置），用于后面的多重检验校正。

### 4.6 指标与参考值

| 指标 | 定义 | 参考值 / 门槛 |
|---|---|---|
| Rank IC 均值 | 每日截面 Spearman(预测, 前瞻收益) 的均值 | Qlib 官方基准：LightGBM+Alpha158 在沪深300 上 IC 0.045、Rank IC 0.047 |
| ICIR | IC 均值 / IC 标准差（按日，不年化） | Qlib 同基准 0.37–0.39 |
| IC t 值 | Newey-West 校正，滞后 h−1 | Harvey, Liu & Zhu (2016) 建议新因子 t > 3.0 |
| IC 衰减 | h = 1/5/10/20 的 IC 曲线 | 用来定调仓频率 |
| 分组收益 | 按预测分 5 组的平均前瞻收益 | 要求单调；看 Q5−Q1 与 Q5 相对等权池的超额 |
| 组合模拟 | 每周调仓，Top 30 等权，t+1 开盘成交，涨停买不进、停牌不可交易 | 年化超额、信息比率、最大回撤、年化换手 |
| 成本 | A：佣金万 2.5 双边 + 印花税万 5 卖出 + 滑点 10bp/边；US：5bp/边；HK：印花税 0.1% 双边 + 约 3bp 规费 + 滑点 10bp/边（均为参数） | 同时报告"盈亏平衡成本" |
| 显著性 | 区组自助法置信区间（**复用** `run_index_next_session_backtest.py:64 improvement_interval` 的区组抽样写法）；Deflated Sharpe Ratio | Bailey & López de Prado (2014) |
| 理论换算 | IR ≈ IC × √(独立下注数) | Grinold (1989)；Grinold & Kahn (2000) |

**Gate 1（通过才进入产品化）**：测试集上 5 日 Rank IC ≥ 0.03、ICIR ≥ 0.25、IC t 值 ≥ 3、分组收益单调、Top 组扣成本后超额的信息比率 ≥ 0.5，且 ML 模型相对等权合成的改进的自助法区间不含 0（否则直接用等权合成）。
预期：只用量价、池子是大中盘，IC 落在 0.02–0.04 是合理结果；低于 0.02 说明这套特征在截面上信息不足，需要补基本面/时点数据而不是换模型。

---

## 5. 步骤 2：把次日高低价改造成波动率/区间预测

### 5.1 思路
收益方向几乎不可预测，但波动有聚集性、可预测。现在的 `estimate_next_range()` 输出的是 high/close 与 low/close 的 60 日**中位数**，含义是"一半的日子最高价会超过它"，它不是一个有覆盖率含义的区间。改造成两个产品：
- **次日波动率预测 σ̂**（给仓位和止损用）；
- **有名义覆盖率的价格区间**（如 80%：次日最高/最低落在区间内的概率约 80%）。

### 5.2 分三小步

**2a 先建评估（不改模型）**：`scripts/run_index_range_backtest.py`，沿用 `--daily-dir`（SSE/HSI/NDX 的 JSON 快照）与 `--output-dir` 约定，把现有 v1 启发式作为基线跑一遍。

**2b 模型**
1. 区间型波动率估计量（`vol_estimators.py`）：Parkinson (1980)、Garman-Klass (1980)、Rogers-Satchell (1991)、Yang-Zhang (2000)。Yang-Zhang 显式处理隔夜跳空，对上证/恒指这种隔夜信息（美股时段）占比高的指数更合适。
2. HAR 回归（Corsi 2009），对数形式：
   `log σ[t+1] = b0 + b1·log σ_日[t] + b2·log σ_周(5日均)[t] + b3·log σ_月(22日均)[t] + γ·X[t]`
   用 `sklearn.linear_model.LinearRegression` 即可，不需要引入 statsmodels/arch。
3. HAR-X 的外生项 X **全部复用现有特征管线**：VIX 对数水平与变化（`daily_features()` 第 73 行）、另外两个市场的最近一个时段收益绝对值、盘前期货/汇率变动（`run_index_premarket_backtest.py` 的 NQ/CNH/HKD 特征）。时点对齐直接复用 `align()`（第 33 行，`merge_asof` 防前视）。
4. 从 σ̂ 到高低价：`log(H/C_prev)` 与 `log(L/C_prev)` 分别除以 σ̂ 得到标准化残差，用滚动 250 日的经验分位数给出 10/50/90 分位。挑战者：`HistGradientBoostingRegressor(loss="quantile")` 直接做分位数回归，以 pinball loss 比较。
5. 共形校准：对区间做 Conformalized Quantile Regression（Romano, Patterson & Candès 2019），并用自适应版本在线修正名义水平以应对分布漂移（Gibbs & Candès 2021）。

**2c 使用**
- 发布：`range_forecast` 增加 `sigma_forecast`、`interval_80: {low, high}`、`expected_high/low`、`coverage_252`（近 252 日实际覆盖率），`RANGE_MODEL_VERSION` 升为 `next-session-range-v2`；保留旧的 `high/low` 字段以兼容 `evaluate_previous_ranges()`（`web/index_outlook.py:137`）与前端 `PublishedForecasts`。
- 仓位：波动率目标 `w = min(w_max, σ_target / σ̂)`。依据是 Moreira & Muir (2017)，但 Cederburg, O'Doherty, Wang & Yan (2020) 指出其样本外收益提升不稳健，所以这里只把它当**风险控制**，不计入 alpha。
- 步骤 1 的组合模拟增加"按 σ̂ 反比加权"的对照组。

### 5.3 输入 → 输出

| | 内容 |
|---|---|
| 输入 | 三个指数的日线 OHLC 快照、VIX、现有盘前特征 |
| 输出 | `output/range/{index}/`：`predictions.csv`（date, sigma_hat, q10/q50/q90 的 high 与 low, 实际值）、`metrics.json`、`report.md` |

### 5.4 指标与参考值

| 指标 | 定义 | 参考值 / 门槛 |
|---|---|---|
| QLIKE | `mean(σ²/σ̂² − log(σ²/σ̂²) − 1)`，σ² 用 Parkinson 方差作代理 | Patton (2011) 证明 QLIKE 与 MSE 对有噪声的波动率代理仍给出一致排序 |
| R²（对数波动） | Mincer-Zarnowitz 回归，同时检验截距≈0、斜率≈1 | 文献中带高频已实现波动的 HAR 可达 0.5–0.6；这里只有日线区间代理，预期 0.25–0.45（这是我的预期，不是文献数字） |
| 高/低点 MAE | 以昨日收盘的百分比表示，便于跨指数比较 | 必须优于 v1 中位数基线 |
| 覆盖率 | 实际高/低点落入 80% 区间的比例 | 80% ± 3%（约 500 个测试日）；Kupiec (1995) 无条件覆盖检验 p > 0.05；Christoffersen (1998) 独立性检验 |
| 区间得分 | Winkler / interval score（宽度 + 越界惩罚） | Gneiting & Raftery (2007)；越低越好 |
| Pinball loss | 各分位数的分位损失 | 用于分位数模型之间的比较 |
| 显著性 | 相对基线的损失差，Diebold-Mariano (1995) 或区组自助法 | 区间不含 0 |

**Gate 2**：测试集（2025-01 至今，沿用现有切分）上 QLIKE 与区间得分相对 v1 基线的改进显著，覆盖率通过 Kupiec 检验。通过才改线上发布。

---

## 6. 步骤 3：事件条件信号

### 6.1 思路
只在有明确行为学成因的窗口下注。最稳健的是财报后漂移（PEAD）：市场对盈利意外反应不足，价格在公告后数十日继续朝同方向漂移（Ball & Brown 1968；Bernard & Thomas 1989，按标准化盈利意外分十组，60 日多空价差约 4%）。两点现实约束要先说清：
- 异象发表后会衰减：McLean & Pontiff (2016) 测得样本外收益平均下降约 26%，发表后下降约 58%。
- 新闻/LLM 信号**不能可靠回测**：LLM 对历史新闻打分存在前视（训练数据里包含事后走势），见 Glasserman & Lin (2023)；Lopez-Lira & Tang (2023) 的正面结果也主要在模型知识截止之后的样本上成立。所以这类信号只做前推检验。

### 6.2 分四小步

**3a 财报事件表（时点数据）**
- 新表 `earnings_events`：`market, code, period_end, announce_date, announce_session(盘前/盘后/未知), event_type(预告/快报/正式), eps_actual, eps_estimate, net_profit_yoy, forecast_type(预增/预减/扭亏/首亏…), source, fetched_at`，唯一键 `(market, code, period_end, event_type)`。
- 按仓库约定**同步两处**：`sql/023_earnings_events.sql` 与 `db.py` 的建表初始化（幂等，旧库可 ALTER）。
- 数据源：
  - A 股：akshare 的业绩预告 / 业绩快报 / 业绩报表接口（按报告期一次返回全市场）。6 年 × 4 个报告期 × 3 类 ≈ 72 次调用。这些接口在当前锁定的 akshare 版本（`>=1.20.27,<1.21`）下的函数名和"公告日期"字段需在实现第一步实测确认，我没有在本次摸底中验证。
  - 美股：yfinance `Ticker.earnings_dates`（含一致预期 EPS、实际 EPS、意外幅度），逐只调用约 520 次，必须加 `per_ticker_sleep()`，约 15–20 分钟，季度更新一次即可。
  - 港股：覆盖差，第一版不做。

**3b 事件研究**（`event_study.py`）
- 盈利意外的三种度量：
  - 美股：`(实际 EPS − 一致预期) / |一致预期|`。
  - A 股（无免费一致预期）：季节性随机游走 SUE = `(E_q − E_{q−4}) / std(近 8 期同比变动)`（Foster, Olsen & Shevlin 1984）；外加业绩预告类型。
  - 通用：公告窗口异常收益 EAR = 公告日前后 3 日相对等权池的超额收益（Brandt, Kishore, Santa-Clara & Venkatachalam 2008）。它只依赖价格面板，不依赖财务数据质量。
- 入场：公告后首个可交易日开盘（盘后公告顺延到次日）。
- 按意外分 5 组，计算 `CAR[+1, +20/+40/+60]`（相对等权池）。

**3c 与步骤 1 结合**
- 把 `距上次公告天数、sue_rank、ear_rank、是否在公告后 N 日窗口内` 作为附加特征，检验增量 IC。
- 条件检验：步骤 1 的基础模型在"事件窗口内 vs 窗口外"的 IC 是否不同。
- 过滤器形式：只买"基础模型 Top 组 ∩ 近 N 日正向盈利意外"；并剔除未来 3 日内有财报披露的标的（规避事件风险，仅当披露日历可提前获得时启用）。
- 画"覆盖率—收益"曲线：按置信度从高到低逐步放宽，观察超额如何衰减（选择性预测，El-Yaniv & Wiener 2010）。

**3d 检验已有的实盘打分（成本最低、信息量大）**
- `screening_results` 从 2026-06 起每个交易日落库了 `entry_score / holding_score / filter_details`，`screening_signal_analysis` 落了 `signal_bias / hot_sector_mark` 等，都带 `check_date`。
- `scripts/eval_live_signal_forward.py`：把这些历史打分与阶段 0 面板的前瞻收益按 `(check_date, code)` 连接，算每个打分的前推 Rank IC 和分组收益。
- 这直接回答"现有双评分体系和 LLM 复核有没有预测力"。局限：宏观类规则只对每日 Top20 计算，样本有选择偏差且量小；报告里必须写明样本量，样本不足时只报描述统计、不下结论。

### 6.3 输入 → 输出

| | 内容 |
|---|---|
| 输入 | `earnings_events` 表、阶段 0 面板、步骤 1 的预测分、历史 `screening_results` |
| 输出 | `output/events/{market}/`：`car_by_quintile.csv`、`car_curve.csv`（逐日累计）、`conditional_ic.json`、`coverage_curve.csv`、`live_signal_ic.csv`、`report.md` |

### 6.4 指标与参考值

| 指标 | 定义 | 参考值 / 门槛 |
|---|---|---|
| CAR 价差 | 意外最高组 − 最低组的累计超额收益，20/40/60 日 | Bernard & Thomas (1989) 十分组 60 日约 4%；考虑发表后衰减，现在的合理预期显著更低 |
| t 值 | 按公告日聚类的标准误 | ≥ 2.5 |
| 事件数 | 每组事件个数 | 每组 ≥ 200 才下结论 |
| 增量 IC | 加入事件特征前后 Rank IC 之差，区组自助法区间 | 区间不含 0 |
| 条件 IC | 窗口内 / 窗口外的 IC | 差异显著才值得做成过滤器 |
| 扣成本收益 | 事件组合的净超额与换手 | 上一轮调研的结论是 PEAD 对散户成本水平"偏边际"，所以必须看净值 |

**Gate 3**：Q5−Q1 的 60 日 CAR 在测试期为正且 t ≥ 2.5，并且作为过滤器叠加到步骤 1 后，净信息比率有提升。

---

## 7. 落地路径

| 阶段 | 内容 | 依赖 | 规模 | 产出 / 门槛 |
|---|---|---|---|---|
| 0 | 行情面板 + 股票池过滤 + 数据质量报告 | 无 | 小 | parquet 面板、`panel_meta.json` |
| 1a | 因子、标签、单因子 IC 表 | 0 | 中 | `factor_ic.csv`（最早能看到结论的地方） |
| 1b | 滚动前推模型 + 组合模拟 + 显著性 | 1a | 中 | **Gate 1** |
| 2a | 区间预测评估脚本，现有 v1 作基线 | 无（只用指数数据，可与 0/1 并行） | 小 | 基线指标 |
| 2b | 波动率估计量 + HAR-X + 分位数 + 共形校准 | 2a | 中 | **Gate 2** |
| 3d | 检验已有实盘打分 | 0 | 小 | `live_signal_ic.csv` |
| 3a–3c | 财报事件表、事件研究、与步骤 1 结合 | 0、1b | 中 | **Gate 3** |
| 4 | 产品化（仅限过门槛的部分） | 各 Gate | 中 | 见下 |

建议执行顺序：0 → 1a → 2a（并行）→ 1b → 3d → 2b → 3a–3c → 4。1a 和 3d 最便宜，且最先告诉你"现有特征和现有打分有没有信息"。

**阶段 4 产品化清单（每项都需对应 Gate 通过）**
- 区间预测 v2 接入 `web/index_outlook.py` 与 `web/published_index_forecasts.py`，前端 `PublishedForecasts` 展示 80% 区间和近一年覆盖率。
- 每周截面排序榜：新增定时任务生成 Top N 名单，走现有 Feishu 文件投递（`feishu_notifier.send_screening_result`）；模型产物用 `joblib` 冻结，参照 `scripts/freeze_asia_next_session.py`。
- 截面预测分作为一条新规则进入 `RULE_TO_MODULE_MAP`（`scoring/constants.py`，list-of-tuples 格式）或替换 Top20 的排序键，带 Feature flag。
- 修复 `MomentumRotationRunner` 不扣交易成本的问题，并追加 CLAUDE.md Fix Log。
- 以上涉及后端的改动都要过三模式兼容检查（`python3 desktop.py` 能起、`curl localhost:8000/api/...` 有数据、交互 shell 可用），新增入口点若有线程访问 akshare 需加 V8 预初始化；交付时注明需重启的 worker。

---

## 8. 验证方式

**单元测试**（`stock_screener/tests/test_research_*.py`，用合成数据，不联网）
- 植入信号恢复：合成面板中人为植入 IC≈0.05 的因子，`xs_eval` 应恢复出相近的 IC。
- 安慰剂：把标签在截面内随机打乱，IC 应 ≈ 0；把特征整体提前一天（人为制造前视），IC 应明显上升——用来证明测试能抓到前视。
- 截断不变性：删除 t 之后的所有行，t 日的因子值不变（防前视的硬约束）。
- Purge 检查：任一训练样本的标签窗口不与测试期重叠。
- 能量相位向量化版本与 `analyze_energy_phases()` 在抽样日期上数值一致。
- 波动率估计量：对已知波动率的模拟几何布朗运动，各估计量无偏；共形区间在独立同分布合成数据上覆盖率达到名义值。
- 事件研究：公告日对齐（盘后公告顺延）与 CAR 计算在手工小样本上逐项核对。

**端到端运行**
```
rtk .venv/bin/pip install -r requirements-research.txt
rtk .venv/bin/python scripts/build_research_panel.py --market A --start 2019-01-01
rtk .venv/bin/python scripts/run_xsection_backtest.py --market A --horizon 5 --output-dir output/xsection/A
rtk .venv/bin/python scripts/run_index_range_backtest.py --daily-dir <现有快照目录> --vix <vix.csv> --output-dir output/range
rtk .venv/bin/python scripts/sync_earnings_events.py --market A
rtk .venv/bin/python scripts/run_event_study.py --market A --output-dir output/events/A
rtk .venv/bin/python scripts/eval_live_signal_forward.py --output-dir output/events/live
rtk .venv/bin/python -m pytest tests/test_research_*.py tests/test_index_outlook.py tests/test_published_index_forecasts.py
```
对照检查：每份 `report.md` 顶部必须列出样本区间、股票只数、试验次数、已知偏差，以及对应 Gate 的逐项通过/未通过。

---

## 9. 待实现时确认的事项（不阻塞方案）

- Python 3.14 下 `pyarrow` 能否安装；不能则面板退回 pickle。`lightgbm` 同理，装不上就只用 sklearn HGB。
- akshare 业绩类接口在锁定版本下的确切函数名与公告日期字段。
- `screening_results` 实际累计的行数与日期覆盖，决定 3d 能下多强的结论。
- 指数日线快照（`--daily-dir`）的生成方式，步骤 2 沿用同一份。

---

## 10. 参考文献

**截面收益预测与因子**
- Gu, Kelly & Xiu (2020). Empirical Asset Pricing via Machine Learning. *Review of Financial Studies* 33(5).
- Leippold, Wang & Zhou (2022). Machine learning in the Chinese stock market. *Journal of Financial Economics* 145(2), 64–82.
- Liu, Stambaugh & Yuan (2019). Size and value in China. *Journal of Financial Economics* 134(1), 48–69.
- Jegadeesh & Titman (1993). Returns to Buying Winners and Selling Losers. *Journal of Finance* 48(1).
- Jegadeesh (1990). Evidence of Predictable Behavior of Security Returns. *Journal of Finance* 45(3).
- Amihud (2002). Illiquidity and stock returns. *Journal of Financial Markets* 5(1).
- Ang, Hodrick, Xing & Zhang (2006). The Cross-Section of Volatility and Expected Returns. *Journal of Finance* 61(1).
- Bali, Cakici & Whitelaw (2011). Maxing out: Stocks as lotteries. *Journal of Financial Economics* 99(2).
- Grinold (1989). The Fundamental Law of Active Management. *Journal of Portfolio Management* 15(3)；Grinold & Kahn (2000). *Active Portfolio Management*.
- Yang et al. (2020). Qlib: An AI-oriented Quantitative Investment Platform（Alpha158 与基准数字见其 benchmarks README）.

**回测方法与多重检验**
- López de Prado (2018). *Advances in Financial Machine Learning*（purged CV 与 embargo）.
- Bailey & López de Prado (2014). The Deflated Sharpe Ratio. *Journal of Portfolio Management* 40(5).
- Harvey, Liu & Zhu (2016). …and the Cross-Section of Expected Returns. *Review of Financial Studies* 29(1).
- McLean & Pontiff (2016). Does Academic Research Destroy Stock Return Predictability? *Journal of Finance* 71(1).

**波动率与区间预测**
- Corsi (2009). A Simple Approximate Long-Memory Model of Realized Volatility. *Journal of Financial Econometrics* 7(2).
- Parkinson (1980). *Journal of Business* 53(1)；Garman & Klass (1980). *Journal of Business* 53(1)；Rogers & Satchell (1991). *Annals of Applied Probability* 1(4)；Yang & Zhang (2000). *Journal of Business* 73(3).
- Patton (2011). Volatility forecast comparison using imperfect volatility proxies. *Journal of Econometrics* 160(1).
- Gneiting & Raftery (2007). Strictly Proper Scoring Rules, Prediction, and Estimation. *JASA* 102(477).
- Kupiec (1995). *Journal of Derivatives* 3(2)；Christoffersen (1998). *International Economic Review* 39(4)；Diebold & Mariano (1995). *Journal of Business & Economic Statistics* 13(3).
- Romano, Patterson & Candès (2019). Conformalized Quantile Regression. *NeurIPS*；Gibbs & Candès (2021). Adaptive Conformal Inference Under Distribution Shift. *NeurIPS*.
- Moreira & Muir (2017). Volatility-Managed Portfolios. *Journal of Finance* 72(4)；Cederburg, O'Doherty, Wang & Yan (2020). On the performance of volatility-managed portfolios. *Journal of Financial Economics* 138(1).

**事件与文本信号**
- Ball & Brown (1968). *Journal of Accounting Research* 6(2)；Bernard & Thomas (1989). Post-Earnings-Announcement Drift. *Journal of Accounting Research* 27.
- Foster, Olsen & Shevlin (1984). Earnings Releases, Anomalies, and the Behavior of Security Returns. *Accounting Review* 59(4).
- Brandt, Kishore, Santa-Clara & Venkatachalam (2008). Earnings Announcements are Full of Surprises（工作论文）.
- El-Yaniv & Wiener (2010). On the Foundations of Noise-free Selective Classification. *JMLR* 11.
- Glasserman & Lin (2023). Assessing Look-Ahead Bias in Stock Return Predictions Generated by GPT Sentiment Analysis（arXiv）；Lopez-Lira & Tang (2023). Can ChatGPT Forecast Stock Price Movements?（SSRN）.

说明：经联网核实过题录的有 Gu-Kelly-Xiu、Leippold-Wang-Zhou、Liu-Stambaugh-Yuan、Moreira-Muir、Cederburg 等、Romano 等、Patton、Qlib 基准数字；其余为经典文献，卷期凭记忆给出，引用进正式文档前建议再核对一次。
