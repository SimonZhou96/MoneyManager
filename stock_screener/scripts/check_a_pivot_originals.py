"""Check archived income values against the publisher's original financial report."""

import argparse
from pathlib import Path
import re

import pandas as pd
from pypdf import PdfReader
from pypdf.errors import PdfReadError

LABEL = re.compile(r"归\s*属\s*于\s*(?:上市公司|本行|本公司)\s*股东(?:的)?\s*净\s*利\s*润")
AMOUNT = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
UNITS = {"万元": 10000, "百万元": 1000000, "亿元": 100000000}


def candidates(pdf):
    values = set()
    for page in PdfReader(pdf).pages[:8]:
        text = page.extract_text() or ""
        multipliers = {1, *(size for unit, size in UNITS.items()
                            if re.search(r"单位[：:\s]*(?:人民币)?\s*" + unit, text))}
        for label in LABEL.finditer(text):
            section = text[label.end():label.end() + 120]
            amounts = [float(amount.replace(",", "")) for amount in AMOUNT.findall(section)]
            values.update(amount * unit for amount in amounts for unit in multipliers)
    return values


def run(archive, disclosures):
    rows = pd.read_csv(archive / "filings.csv", dtype={"code": str})
    ref = pd.read_parquet(disclosures).query("event_type == 'report'")
    for field in ("announce_date", "period_end"):
        ref[field] = pd.to_datetime(ref[field]).dt.strftime("%Y-%m-%d")
    ref = ref.groupby(["code", "period_end", "announce_date"]).profit.agg(
        lambda values: set(values.dropna())).to_dict()
    results = []
    for item in rows.itertuples(index=False):
        values = ref.get((item.code, item.period_end, item.announce_date), set())
        amount = None
        status = "missing_original"
        if pd.notna(item.sha256):
            status = "requires_original_table_review" if values else "missing_date_matched_snapshot"
            if values:
                try:
                    visible = candidates(archive / item.path)
                except (OSError, ValueError, PdfReadError) as exc:
                    status = f"parse_error:{type(exc).__name__}"
                else:
                    matches = [number for number in visible if any(abs(number - ref) <= .02 for ref in values)]
                    if len(matches) == 1:
                        amount, status = matches[0], "original_contains_snapshot_value"
        results.append({"code": item.code, "period_end": item.period_end, "announce_date": item.announce_date,
                        "source": item.source, "matched_amount": amount, "status": status})
    result = pd.DataFrame(results)
    result.to_csv(archive / "value-check.csv", index=False)
    print(result.groupby(["code", "status"]).size().to_string())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--disclosures", required=True, type=Path)
    run(**vars(parser.parse_args()))
