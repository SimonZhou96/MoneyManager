"""Cache the BaoStock forecast and flash records needed by H13."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
import socket

import pandas as pd


def download(job):
    import baostock as bs

    output, codes = job
    socket.setdefaulttimeout(18)
    login = bs.login()
    if login.error_code != "0":
        raise RuntimeError(login.error_msg)
    query = {"forecast": bs.query_forecast_report, "flash": bs.query_performance_express_report}
    try:
        for index, code in enumerate(codes, 1):
            path = output / f"{code}.json"
            if path.exists():
                continue
            symbol = ("sh." if code.startswith("6") else "sz.") + code
            result = {}
            for kind, method in query.items():
                reply = method(symbol, "2018-01-01", "2026-09-24")
                frame = reply.get_data() if reply.error_code == "0" else pd.DataFrame()
                result[kind] = {"fields": reply.fields, "rows": frame.to_dict(orient="records"),
                                "error_code": reply.error_code, "error_message": reply.error_msg}
                if reply.error_code == "10002007":
                    raise RuntimeError(f"BaoStock connection interrupted at {code} {kind}")
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(result, ensure_ascii=False) + "\n")
            temp.replace(path)
            if index % 25 == 0:
                print(index, code, flush=True)
    finally:
        bs.logout()


def run(disclosures, output, workers):
    output.mkdir(parents=True, exist_ok=True)
    events = pd.read_parquet(disclosures, columns=["code", "event_type"])
    codes = sorted(events.loc[events.event_type.isin(["forecast", "flash"]) & events.code.str.match(r"^[036]\d{5}$"),
                              "code"].unique())
    missing = [code for code in codes if not (output / f"{code}.json").exists()]
    print(len(codes), len(missing), flush=True)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        list(pool.map(download, [(output, missing[index::workers]) for index in range(workers) if missing[index::workers]]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disclosures", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=3)
    run(**vars(parser.parse_args()))
