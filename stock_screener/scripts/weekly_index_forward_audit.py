"""Run the read-only HAR forward audit and send its weekly summary."""

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path

from scripts.audit_pivot_forward import export_reports, run

MARKETS = {"A": "上证", "HK": "恒指", "US": "纳指 100"}
BLOCKERS = {
    "shadow_missing": "缺 HAR 字段",
    "shadow_insufficient_history": "历史不足",
    "shadow_error": "HAR 计算失败",
    "missing_actual_or_previous_variance": "缺本日或前日实绩",
    "invalid_or_late": "时点无效或已开盘",
    "invalid_actual_prices": "实绩点位无效",
    "invalid_numeric": "指标输入无效",
}
GATES = {"insufficient_data": "样本不足", "passed": "通过", "failed": "未通过"}


def format_summary(result):
    lines = ["指数 HAR 前向审计"]
    for market, name in MARKETS.items():
        counts = result[market]["audit"]
        metrics = result[market]["metrics"]
        reports = counts.get("preopen_reports", 0)
        ready = counts.get("ready_unique_days", 0)
        pairs = metrics["sessions"]
        sample = "已达 20 日" if pairs >= 20 else "未达 20 日"
        gate = GATES.get(metrics["gate"], metrics["gate"])
        lines.append(f"{name}：盘前 {reports} 份，HAR 就绪 {ready} 日，实绩配对 {pairs} 日（{sample}，{gate}）")
        missing = [f"{label} {counts[key]}" for key, label in BLOCKERS.items() if counts.get(key)]
        missing.extend(f"{key.removeprefix('shadow_')} {count}" for key, count in sorted(counts.items())
                       if key.startswith("shadow_") and key != "shadow_ready" and key not in BLOCKERS)
        if not reports:
            missing.append("暂无合格盘前报告")
        if missing:
            lines.append("  " + "、".join(missing))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="Replay a saved forecast export instead of reading production")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--notify", action="store_true")
    args = parser.parse_args()
    reports = json.loads(args.input.read_text()) if args.input else list(export_reports())
    result = run(reports, args.output)
    (args.output / "forecasts.json").write_text(json.dumps(reports, indent=2) + "\n")
    summary = format_summary(result)
    print(summary, flush=True)
    if args.notify:
        from feishu_notifier import send_feishu_text

        webhook = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
        if not webhook:
            print("Feishu webhook missing. Audit artifacts saved.")
            return
        # The existing notifier can include the webhook URL in transport errors.
        with redirect_stdout(StringIO()):
            delivered = send_feishu_text(webhook, summary)
        if not delivered:
            parser.exit(1, "Feishu audit notification failed. Audit artifacts saved.\n")
        print("Feishu audit notification delivered.")


if __name__ == "__main__":
    main()
