"""Check cached BaoStock forecasts against the fixed D11 originals."""

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from decimal import Decimal
from pathlib import Path
from unicodedata import normalize

from scripts.audit_pivot_forecast_originals import check_amounts

PROFIT = re.compile(r"归属于上市公司股东的净利润(?:盈利|亏损)?(?:约)?:?([^,，。]+)")
AMOUNT = re.compile(r"([-−]?[\d,]+(?:\.\d+)?)\s*(亿元|万元|元)")
MULTIPLIER = {"亿元": 100_000_000, "万元": 10_000, "元": 1}


def bounds(abstract):
    abstract = normalize("NFKC", abstract)
    # Thousands separators within amounts are distinct from clause separators.
    abstract = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", abstract)
    profit = PROFIT.search(abstract)
    if profit is None:
        return None
    amounts = [Decimal(value.replace("−", "-")) * MULTIPLIER[unit]
               for value, unit in AMOUNT.findall(profit[1])]
    if not 1 <= len(amounts) <= 2:
        return None
    clause = profit[0]
    if "亏损" in clause:
        amounts = [-abs(value) for value in amounts]
    return min(amounts), max(amounts)


def run(originals, cache, output):
    with (originals / "crosscheck.csv").open() as source:
        samples = list(csv.DictReader(source))
    if len(samples) != 30 or len({(row["code"], row["period_end"]) for row in samples}) != 30:
        raise ValueError("Expected the 30 fixed D11 samples")
    requests = json.loads(cache.read_text())["requests"]
    rows = []
    for sample in samples:
        code, period = sample["code"], sample["period_end"]
        candidates = [item for item in requests.get(code, {}).get("rows", [])
                      if item["profitForcastExpStatDate"] == period and item["profitForcastExpPubDate"]]
        first = min((item["profitForcastExpPubDate"] for item in candidates), default="")
        amounts = {bounds(item["profitForcastAbstract"]) for item in candidates
                   if item["profitForcastExpPubDate"] == first}
        amount = next(iter(amounts)) if len(amounts) == 1 else None
        date_ok = bool(first and first == sample["first_document_date"])
        amount_ok = None
        if amount is not None and sample["sha256"]:
            folder = originals / f"{code}-{period.replace('-', '')}"
            if hashlib.sha256((folder / "original.pdf").read_bytes()).hexdigest() != sample["sha256"]:
                raise ValueError(f"Original PDF does not match D11 hash for {code} {period}")
            original = re.sub(r"\s+", "", normalize("NFKC", (folder / "text.txt").read_text()))
            original = re.sub(r"归属于母公司(?:所有者|股东)的?净利润", "归母净利润", original)
            original = re.sub(r"净利润预计(?=亏损)", "净利润", original)
            original = re.sub(r"([\d,.]+)(至|到)([\d,.]+)(亿元|百万元|万元|元)", r"\1\4\2\3\4", original)
            amount_ok = check_amounts(original, *(float(value) for value in amount))
        rows.append({"code": code, "period_end": period, "segment": sample["segment"],
                     "original_date": sample["first_document_date"], "original_url": sample["source"],
                     "baostock_first_date": first, "published_dates": "|".join(sorted({
                         item["profitForcastExpPubDate"] for item in candidates})),
                     "baostock_low_yuan": amount[0] if amount is not None else None,
                     "baostock_high_yuan": amount[1] if amount is not None else None,
                     "date_match": date_ok, "amount_match": amount_ok, "verified": date_ok and amount_ok is True})

    output.mkdir(parents=True, exist_ok=True)
    with (output / "audit.csv").open("w", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    verified = sum(row["verified"] for row in rows)
    report = {"sample": len(rows), "requests": len(requests),
              "request_status": dict(Counter(source["error_code"] for source in requests.values())),
              "matched_report_period": sum(bool(row["baostock_first_date"]) for row in rows),
              "parsed_amount": sum(row["baostock_low_yuan"] is not None for row in rows),
              "has_original": sum(bool(row["original_url"]) for row in rows),
              "date_matches": sum(row["date_match"] for row in rows),
              "amount_matches": sum(row["amount_match"] is True for row in rows),
              "verified": verified, "verified_by_segment": dict(Counter(
                  row["segment"] for row in rows if row["verified"])),
              "input_gate": verified >= 27, "minimum_verified": 27,
              "event_study_run": False, "abnormal_return": None}
    (output / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("originals", "cache", "output"):
        parser.add_argument(f"--{argument}", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.originals, args.cache, args.output)))
