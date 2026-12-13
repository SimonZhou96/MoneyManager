---
name: stock-buy-probability
description: 按评估时间计算市场 Top20 候选的回避、基本面及买入因子，查询 H35 验收通过的 20 日买入概率，或复核待核原因。
---

# 三因子买入概率

从仓库的 `stock_screener/` 目录运行 `python -m scripts.run_h35_probability --market A --codes 600519`。港股用 `HK`，美股用 `US`。省略代码显示当日 Top20，历史查询传入带时区的 `--as-of`。数据位置和训练用法见 [H35 实现规格](../../../docs/quant-research-h35-plan.md)。

报告列出 R、F、B、候选和数据日期。概率表示在指定开盘成交后，持有 20 个交易日、扣费盈利且跑赢本市场基准的估计机会。显示概率时同时列出支持档的实际成功率、样本数及模型版本。概率为空时转述待核原因，并展示已算出的分项。

若当前会话有项目的 H35 MCP，问题只涉及换手、基本面或买入触发时，分别调用 `get_avoidance_factor`、`get_fundamental_factor` 或 `get_entry_factor`。跨因子分析用同一带时区的 `as_of`，核对任务 ID、策略版本和代码。查询组合概率时运行上述完整入口。
