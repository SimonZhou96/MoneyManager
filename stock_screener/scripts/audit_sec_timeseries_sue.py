"""Validate SEC Company Facts as input for historical quarterly diluted EPS SUE."""

import argparse
import hashlib
import json
from pathlib import Path
import time

import numpy as np
import pandas as pd
import requests

CIKS = {"AAPL": "0000320193", "MSFT": "0000789019", "NVDA": "0001045810"}
FORMS = {"10-Q", "10-K"}
CONCEPT = "EarningsPerShareDiluted"
UNIT = "USD/shares"
FIELDS = ["filed", "start", "end", "period", "eps", "form", "accession"]


def fetch_facts(session, path, cik):
    if path.is_file():
        return path.read_bytes()
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    response = session.get(url, timeout=20)
    response.raise_for_status()
    content = response.content
    data = json.loads(content)
    if int(data["cik"]) != int(cik):
        raise ValueError("Company Facts response CIK mismatch")
    path.write_bytes(content)
    time.sleep(1)
    return content


def quarterly_facts(data, through):
    fact = data.get("facts", {}).get("us-gaap", {}).get(CONCEPT, {}).get("units", {}).get(UNIT, [])
    rows = []
    for value in fact:
        if value.get("form") not in FORMS or not all(value.get(field) for field in ("start", "end", "filed", "accn")):
            continue
        start, end, filed = (pd.Timestamp(value[field]) for field in ("start", "end", "filed"))
        if not (70 <= (end - start).days <= 112 and end <= filed <= through):
            continue
        eps = float(value["val"])
        if np.isfinite(eps):
            rows.append({"filed": filed, "start": start, "end": end, "period": end.to_period("Q").ordinal,
                         "eps": eps, "form": value["form"], "accession": value["accn"]})
    return pd.DataFrame(rows, columns=FIELDS).drop_duplicates()


def historical_scores(rows):
    history, scores = {}, []
    ambiguous = 0
    for day, filed in rows.groupby("filed", sort=True):
        updates = {}
        for period, values in filed.groupby("period"):
            if values[["start", "end", "eps"]].drop_duplicates().shape[0] != 1:
                ambiguous += 1
                continue
            row = values.sort_values("accession").iloc[0]
            if period not in history:
                previous = history.get(period - 4, np.nan)
                prior = [history.get(period - lag, np.nan) - history.get(period - lag - 4, np.nan)
                         for lag in range(1, 9)]
                scale = np.std(prior, ddof=1) if np.isfinite(prior).all() else np.nan
                scores.append({"period_end": row.end, "filed": day, "announce_session": "unknown",
                               "accession": row.accession, "first_eps": row.eps,
                               "sue": (row.eps - previous) / scale if scale > 0 else None})
            updates[period] = row.eps
        history.update(updates)
    cols = ["period_end", "filed", "announce_session", "accession", "first_eps", "sue"]
    return pd.DataFrame(scores, columns=cols), ambiguous


def run(output, contact, through):
    output.mkdir(parents=True, exist_ok=True)
    issuers = {}
    with requests.Session() as session:
        session.headers["User-Agent"] = f"MoneyManager research ({contact})"
        for ticker, cik in CIKS.items():
            path = output / f"{ticker}.companyfacts.json"
            try:
                content = fetch_facts(session, path, cik)
            except requests.HTTPError as exc:
                status = exc.response.status_code
                issuers[ticker] = {"cik": cik, "access": f"HTTP {status}"}
                if status in (403, 429):
                    break
                continue
            except (requests.RequestException, ValueError) as exc:
                issuers[ticker] = {"cik": cik, "access": type(exc).__name__}
                continue
            rows = quarterly_facts(json.loads(content), through)
            scores, ambiguous = historical_scores(rows)
            rows.to_csv(output / f"{ticker}.quarterly.csv", index=False)
            scores.to_csv(output / f"{ticker}.sue.csv", index=False)
            issuers[ticker] = {"cik": cik, "access": "ok", "sha256": hashlib.sha256(content).hexdigest(),
                               "qualified_facts": len(rows), "quarters": len(scores),
                               "computed_sue": int(scores.sue.notna().sum()),
                               "first_filed": str(rows.filed.min()) if len(rows) else None,
                               "last_filed": str(rows.filed.max()) if len(rows) else None,
                               "ambiguous_same_day_groups": ambiguous}
    for ticker, cik in CIKS.items():
        issuers.setdefault(ticker, {"cik": cik, "access": "not_attempted_after_access_limit"})
    ready = all(row["access"] == "ok" and row["qualified_facts"] > 0 for row in issuers.values())
    report = {"through": through.date().isoformat(), "field_gate": ready, "issuers": issuers}
    (output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--contact", required=True, help="Project contact for SEC fair-access User-Agent")
    parser.add_argument("--through", type=pd.Timestamp, default=pd.Timestamp("2025-08-22"))
    args = parser.parse_args()
    print(json.dumps(run(args.output, args.contact, args.through)))
