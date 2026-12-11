"""Cache the prior session's BaoStock valuation snapshot for each H10 signal."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import socket
import time

import duckdb
import pandas as pd


def download(job):
    import baostock as bs

    output, dates = job
    from baostock.common import context

    socket.setdefaulttimeout(75)

    def login():
        existing = getattr(context, "default_socket", None)
        if existing is not None:
            existing.close()
        reply = bs.login()
        if reply.error_code != "0":
            raise RuntimeError(reply.error_msg)

    login()
    try:
        for signal, quote in dates:
            path = output / f"{signal}.parquet"
            if path.exists():
                continue
            started = time.monotonic()
            result = bs.query_daily_history_k_AStock(quote)
            if result.error_code in {"10002007", "10001001"}:
                login()
                result = bs.query_daily_history_k_AStock(quote)
            frame = pd.DataFrame(result.data, columns=result.fields)
            if result.error_code != "0" or frame.empty or "peTTM" not in frame:
                (output / f"{signal}.error.json").write_text(json.dumps(
                    {"quote": quote, "code": result.error_code, "message": result.error_msg}, ensure_ascii=False))
                print(signal, result.error_code, result.error_msg, flush=True)
                if result.error_code != "0" and not result.data:
                    return
                continue
            data = frame[["date", "code", "peTTM"]].copy()
            if not data.date.eq(quote).all() or data.code.duplicated().any():
                raise ValueError(f"Unexpected quotation date or duplicate security in {quote}")
            data["code"] = data.code.str.rsplit(".", n=1).str[-1]
            data["peTTM"] = pd.to_numeric(data.peTTM, errors="coerce")
            data["signal_date"] = signal
            temp = path.with_suffix(f".{os.getpid()}.tmp")
            data.to_parquet(temp, index=False)
            temp.replace(path)
            (output / f"{signal}.error.json").unlink(missing_ok=True)
            print(signal, len(data), round(time.monotonic() - started, 2), flush=True)
    finally:
        bs.logout()


def run(database, output, workers):
    output.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(database), read_only=True) as db:
        days = db.sql("""
            SELECT calendar_date FROM trade_calendar WHERE is_trading_day=1
             AND calendar_date BETWEEN DATE '2011-01-01' AND DATE '2026-09-24' ORDER BY calendar_date
        """).df().calendar_date
    last_days = days.groupby(days.dt.to_period("M")).tail(1).iloc[:-1]
    previous = days.shift()
    pairs = [(str(day.date()), str(previous.loc[index].date())) for index, day in last_days.items()]
    missing = [(signal, quote) for signal, quote in pairs if not (output / f"{signal}.parquet").exists()]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        list(pool.map(download, [(output, missing[index::workers]) for index in range(workers) if missing[index::workers]]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=3)
    run(**vars(parser.parse_args()))
