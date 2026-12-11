# 业绩预告与 SEC 时间序列 SUE

## H4 数据核验

- D6 源文件为 `stock_screener/data/research/archives/pivot-2025-08-22/earnings-sources/a-eastmoney-disclosures.parquet`，含 4,360 行预告。供应商快照可能含事后修订，原始版本尚待验证。
- H4 原件核验样本 D11 来自[巨潮资讯网](https://www.cninfo.com.cn/)。原始目录、PDF、哈希和逐条核验表落到 `stock_screener/data/research/archives/2026-12-11-h4-h9/h4/`。先按 2022–2023 和 2024–2025 两段各固定 15 条，覆盖正负预告类型，样本不按行情或收益选取。
- 逐条核验原件的公告日期、类型、报告期以及归母净利润上下限，金额归一到人民币元。修正件单列。能取得较早原件时回到首次公告，无法确定为首次或字段不一致时记录差异。30 条都应满足才进入 CAR 阶段。样本不足或核验不通过则停在数据验证。
- 预算最多一次证券目录、30 次公告目录、30 份 PDF，单次运行不重试，缓存后重跑零请求。行情、板块、搜索 API 和 LLM 调用均为零。
- 通过后采用个股和同池等权的开盘到开盘异常收益。时段未知以次一交易日开盘为入场，按 2022–2023 边界分组，输出 20、40、60 日 CAR、事件数、Q5−Q1 和日期聚类 t 值。2024 至 2025-08-22 已用于研究，收益仅作诊断。正式结果还需要独立留出期和规格 §5 的组合增量条件。

## H9 SEC 三公司样本

- D12 数据来自 [SEC Company Facts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) 的 Apple、Microsoft、NVIDIA XBRL 记录，归档路径为 `stock_screener/data/research/archives/2026-12-11-h4-h9/h9/`。试点覆盖源文件中的历史事实，研究时间截止 2025-08-22。SEC 的 `filed` 代表申报日期，事件名称和统计均使用申报口径。仅凭申报日期无法判定盘中时间或更早的业绩发布时点，故按时段未知处理。
- 第一步验证每家公司都有可用的美元每股 GAAP 稀释 EPS、季度起止和申报日期。仅接收正式 10-Q 或 10-K 的事实。截止日之后申报的事实不可参与任何历史信号。以各季度 EPS 的首次有效值为信号值，历史可见版本按日期处理，同日更新仅在次日可用。
- 保持同一财务口径，不拿全年稀释 EPS 减前三季推算第四季（季度加权股数会变）。第四季度若无直接季度披露，按缺失处理，严格的八期滚动历史需要足够完整的差额。拆股前后事实的口径如无法核实，样本标记为诊断。
- 用 `(EPS_q - EPS_{q-4}) / sd(此前 8 个季度的同比 EPS 差额)`，样本标准差用 `ddof=1`，同日更正不得进入当前分母，历史不足和零方差不补值。三证券只验证字段和信号计算，事件数无法支撑正式五组验收。扩大至 537 家前，须先确认 CIK 对历史证券身份的映射和适用覆盖。
- SEC 试点每公司一份 Company Facts JSON，顺序请求，间隔至少 1 秒，不重试 403／429。正式批次按一家公司一份、537 家约 537 个请求并缓存，只补未取得的文件。行情、板块、搜索 API 和 LLM 调用均为零。请求标明研究项目及联系渠道，并遵守 [SEC Fair Access](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)。

## 2026-12-11 核验结果

| 市场 | 样本 | 结果 | 后续条件 |
| --- | --- | --- | --- |
| A 股 H4 | 30 条预告，2022–2023 和 2024–2025 各 15 条 | 30 个目录查询取得 22 份 PDF。公告日期匹配 21 条，归母净利润上下限匹配 18 条，5 条能从正文确认类型。三项同时确认 5 条，输入门槛未过 | 8 条没在本次目录检索里匹配首次原件。仍需按公告版本补原件、人工核对类型和金额。未跑 CAR |
| 港股 | 本轮两项研究的对象分别为 A 股和美股 | 无本轮样本 | 港股业绩披露另立试验 |
| 美股 H9 | 计划 AAPL、MSFT、NVDA 三家 | 第一份 Apple Company Facts 请求返回 HTTP 403，按访问门槛停止。0 家取得可用事实。未跑 CAR | 从获准的 SEC 接入验证三家字段，再核对 CIK 与历史证券代码映射 |

H4 的日期冲突来自韶钢松山 000717，供应商快照日期为 2024-04-20，巨潮目录同时显示修正版和 2024-01-18 的首次原件。2024-04-20 的快照日期不能作为首次公告处理。[首次原件](https://static.cninfo.com.cn/finalpage/2024-01-18/1218933024.PDF)

两项均验证了离线计算部件。H4 检查了小数位、中文千分符、负盈利区间及归母净利润栏目隔离。H9 用合成季度事实验证了 10-K 全年值排除、同日比较数据更新、8 期差额和最早可用日期。试点没有产生可归因的收益或组合结论。

在 `stock_screener/` 下用项目研究环境复跑 H4（需安装 `pypdf`）和 H9。H9 的 `SEC_RESEARCH_CONTACT` 由调用方填入获得授权的联系地址。403 后应待获准接入再重跑。

```sh
python -m scripts.audit_pivot_forecast_originals \
  --disclosures data/research/archives/pivot-2025-08-22/earnings-sources/a-eastmoney-disclosures.parquet \
  --stock-master data/research/archives/pivot-a-originals-2026-12-10/stock-master.json \
  --output data/research/archives/2026-12-11-h4-h9/h4

python -m scripts.audit_sec_timeseries_sue \
  --contact "$SEC_RESEARCH_CONTACT" \
  --output data/research/archives/2026-12-11-h4-h9/h9
```
