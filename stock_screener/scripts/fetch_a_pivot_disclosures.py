"""Archive date-stamped Eastmoney A-share disclosures for exploratory replay."""

import argparse
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
import time

import pandas as pd
import requests

API = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORTS = {
    "report": ("RPT_LICO_FN_CPD", "REPORTDATE", "PARENT_NETPROFIT,UPDATE_DATE"),
    "forecast": ("RPT_PUBLIC_OP_NEWPREDICT", "REPORT_DATE", "PREDICT_TYPE,PREDICT_AMT_LOWER,PREDICT_AMT_UPPER"),
    "flash": ("RPT_FCI_PERFORMANCEE", "REPORT_DATE", "PARENT_NETPROFIT,UPDATE_DATE"),
}
BATCH_SIZE = 350


def fetch(session, params, path):
    if path.exists():
        return json.loads(path.read_text())["result"]
    for attempt in range(3):
        try:
            response = session.get(API, params=params, timeout=12)
            response.raise_for_status()
            payload = response.json()
            if not payload.get("success") and payload.get("message") != "返回数据为空":
                raise ValueError(payload.get("message"))
        except (requests.RequestException, ValueError):
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
        else:
            path.write_bytes(response.content)
            time.sleep(.12)
            return payload["result"]


def run(membership, archive):
    codes = sorted(pd.read_csv(membership, dtype={"code": str}).code.unique())
    raw = archive / "eastmoney-raw"
    raw.mkdir(parents=True, exist_ok=True)
    rows, versions = [], {}
    with requests.Session() as session:
        for kind, (dataset, date_field, extras) in REPORTS.items():
            start = "2018-12-31" if kind == "report" else "2021-12-31"
            for period in pd.date_range(start, "2025-06-30", freq="QE"):
                day = period.date().isoformat()
                for start_index in range(0, len(codes), BATCH_SIZE):
                    selected = ",".join(json.dumps(code) for code in codes[start_index:start_index+BATCH_SIZE])
                    args = {"reportName": dataset, "columns": f"SECURITY_CODE,{date_field},NOTICE_DATE,{extras}",
                            "filter": f"(SECURITY_TYPE_CODE=\"058001001\")({date_field}='{day}')(SECURITY_CODE in ({selected}))",
                            "pageSize": 500, "sortColumns": "SECURITY_CODE,NOTICE_DATE", "sortTypes": "1,1"}
                    cache_kind = kind
                    if kind == "forecast":
                        args["filter"] += '(PREDICT_FINANCE_CODE="004")'
                        cache_kind = "forecast-parent-profit"
                    page, pages = 1, 1
                    while page <= pages:
                        path = raw / f"{cache_kind}-{day}-{start_index}-{page}.json"
                        data = fetch(session, {**args, "pageNumber": page}, path)
                        with path.open("rb") as stream:
                            versions[path.name] = file_digest(stream, "sha256").hexdigest()
                        for row in (data or {}).get("data") or []:
                            rows.append({"market": "A", "code": row["SECURITY_CODE"], "period_end": row[date_field],
                                         "announce_date": row["NOTICE_DATE"], "announce_session": "unknown",
                                         "event_type": kind, "profit": row.get("PARENT_NETPROFIT"),
                                         "forecast_low": row.get("PREDICT_AMT_LOWER"),
                                         "forecast_high": row.get("PREDICT_AMT_UPPER"),
                                         "forecast_type": row.get("PREDICT_TYPE"),
                                         "provider_update": row.get("UPDATE_DATE"), "source": dataset,
                                         "retrieved_at": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc),
                                         "point_in_time": False})
                        pages = (data or {}).get("pages", 0)
                        page += 1
    output = pd.DataFrame(rows).drop_duplicates()
    output["profit"] = pd.to_numeric(output.profit, errors="coerce")
    # Exclude ambiguous values for the same issuer, fiscal period, event, and release day.
    keys = ["code", "period_end", "event_type", "announce_date"]
    values = ["profit", "forecast_low", "forecast_high", "forecast_type"]
    variants = output.drop_duplicates(keys + values)
    ambiguous = variants.duplicated(keys, keep=False)
    accepted = variants.loc[~ambiguous]
    accepted.to_parquet(archive / "a-eastmoney-disclosures.parquet", index=False)
    (archive / "eastmoney-audit.json").write_text(json.dumps({
        "requests_before_retries": len(versions), "candidate_codes": len(codes), "rows": len(accepted),
        "ambiguous_rows": int(ambiguous.sum()), "raw_sha256": versions,
    }, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--membership", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    run(**vars(parser.parse_args()))
