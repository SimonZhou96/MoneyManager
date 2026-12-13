"""Serve one H35 factor over local MCP stdio."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from scripts import run_h35_probability as h35
from scripts import run_stock_avoidance as avoidance

TOOLS = {
    "R": ("h35-avoidance", "get_avoidance_factor", "读取 Top20 的月末异常换手与回避因子。"),
    "F": ("h35-fundamentals", "get_fundamental_factor", "读取 Top20 的盈利、现金流和偿债能力同行分位。"),
    "B": ("h35-entry", "get_entry_factor", "读取 Top20 的 RSI(14) 和超卖买入触发。"),
}


def create_server(factor, root, database, snapshots):
    name, tool, description = TOOLS[factor]
    server = FastMCP(name)

    @server.tool(name=tool, description=description, annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
    ))
    def query(market: Literal["A", "HK", "US"], codes: list[str] | None = None,
              as_of: str | None = None) -> dict[str, Any]:
        """默认查询最新已收盘任务；as_of 接收带时区的 ISO 8601 时间。"""
        cutoff = avoidance.timestamp(as_of) if as_of else datetime.now(timezone.utc)
        symbols = list(dict.fromkeys(avoidance.normalize_code(market, code) for code in codes or []))
        return h35.run(market, symbols, cutoff, root, database, snapshots, factor=factor)

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("factor", choices=TOOLS)
    parser.add_argument("--root", type=Path, default=h35.ROOT)
    parser.add_argument("--database", type=Path, default=avoidance.DEFAULT_DATABASE)
    parser.add_argument("--snapshots", type=Path, default=avoidance.DEFAULT_SNAPSHOTS)
    args = parser.parse_args()
    create_server(args.factor, args.root, args.database, args.snapshots).run(transport="stdio")


if __name__ == "__main__":
    main()
