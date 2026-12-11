"""Audit the preregistered 30 H4 forecast rows against CNINFO originals."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import time
import unicodedata

import pandas as pd
import requests

from scripts.fetch_a_pivot_originals import HOST, STATIC

SIGNS = {"预增", "扭亏", "预减", "首亏"}
EXCLUDES = ("修正", "更正", "补充", "取消")
AMOUNTS = re.compile(r"(?<![\d.])[-+−－]?[\d,]+(?:\.\d+)?\s*(亿元|百万元|万元|元)")


def sample(path):
    rows = pd.read_parquet(path)
    candidates = rows.loc[rows.event_type.eq("forecast") & rows.forecast_type.isin(SIGNS)].copy()
    for field in ("period_end", "announce_date"):
        candidates[field] = pd.to_datetime(candidates[field])
    candidates = candidates.dropna(subset=["forecast_low", "forecast_high", "period_end", "announce_date"])
    candidates = candidates.sort_values(["announce_date", "code", "period_end"])
    candidates = candidates.drop_duplicates(["code", "period_end"], keep="first")
    candidates["segment"] = candidates.announce_date.dt.year.ge(2024).astype(int)
    selected = []
    for _, era in candidates.groupby("segment"):
        ranked = []
        for _, group in era.groupby("forecast_type"):
            count = 3 if len(group) < 4 else 4
            positions = [int((i + .5) * len(group) / count) for i in range(count)]
            ranked.extend(group.iloc[positions].to_dict("records"))
        ranked.sort(key=lambda row: (row["code"], row["period_end"]))
        selected.extend(ranked[:15])
    if len(selected) != 30:
        raise ValueError("The two eras must supply 15 records each")
    return pd.DataFrame(selected)


def cached(session, path, url, *, form=None):
    if path.exists():
        return path.read_bytes()
    response = (session.post(url, data=form, timeout=12) if form is not None else session.get(url, timeout=12))
    response.raise_for_status()
    content = response.content
    if path.suffix == ".json":
        json.loads(content)
    elif not content.startswith(b"%PDF-"):
        raise ValueError("CNINFO attachment is not PDF")
    path.write_bytes(content)
    time.sleep(.3)
    return content


def find_announcements(session, folder, code, org, end, announced):
    start = end + pd.Timedelta(days=1)
    seen_through = announced + pd.Timedelta(days=1)
    form = {"stock": f"{code},{org}", "column": "szse", "tabName": "fulltext",
            "pageSize": 30, "pageNum": 1, "plate": "", "searchkey": "业绩预告",
            "secid": "", "trade": "", "sortName": "", "sortType": "",
            "category": "", "seDate": f"{start:%Y-%m-%d}~{seen_through:%Y-%m-%d}", "isHLtitle": "true"}
    data = cached(session, folder / "directory.json", HOST + "/new/hisAnnouncement/query", form=form)
    result = json.loads(data)
    if result.get("hasMore") or (result.get("totalAnnouncement") or 0) > 30:
        raise ValueError("Directory pagination exceeds the sample request budget")
    events = result.get("announcements") or []
    labels = {3: ("年第一季度", "年一季度"), 6: ("年半年度", "年中期"),
              9: ("年第三季度", "年前三季度", "年三季度"), 12: ("年年度", "年度")}[end.month]
    matches = []
    for event in events:
        title = re.sub(r"<[^>]*>|\s+", "", event["announcementTitle"])
        if not any(f"{end.year}{label}" in title for label in labels) or "业绩预告" not in title:
            continue
        timestamp = pd.to_datetime(event["announcementTime"], unit="ms", utc=True).tz_convert("Asia/Shanghai")
        matches.append((timestamp, title, event["adjunctUrl"]))
    matches.sort()
    originals = [event for event in matches if not any(word in event[1] for word in EXCLUDES)]
    return originals, len(matches) - len(originals)


def check_amounts(text, low, high):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    # Isolate attributable net-profit paragraphs from adjusted profit and revenues.
    paragraphs = re.split(r"归属于(?:上市)?公司股东的净利润|归母净利润", text)
    for part in paragraphs[1:]:
        segment = re.split(r"扣除非经常性损益|营业收入|每股收益|利润总额", part, maxsplit=1)[0]
        segment = segment[:180]
        # A range separator after a unit does not negate the next amount.
        segment = re.sub(r"元-(?=\d)", "元至", segment)
        loss = segment.startswith(("亏损", ":亏损"))
        values = []
        for match in AMOUNTS.finditer(segment):
            number = re.match(r"[-+−－]?[\d,]+(?:\.\d+)?", match[0])[0]
            amount = float(number.replace(",", "").replace("−", "-").replace("－", "-"))
            if loss:
                amount = -abs(amount)
            values.append(amount * {"亿元": 1e8, "百万元": 1e6, "万元": 1e4, "元": 1}[match[1]])
        if all(any(abs(value - expected) <= .01 for value in values) for expected in (low, high)):
            return True
    return False


def run(disclosures, output, stock_master):
    from pypdf import PdfReader

    output.mkdir(parents=True, exist_ok=True)
    orgs = {item["code"]: item["orgId"] for item in json.loads(stock_master.read_text())["stockList"]}
    records = []
    with requests.Session() as session:
        session.headers["Referer"] = HOST + "/"
        for sample_row in sample(disclosures).itertuples(index=False):
            end, announced = sample_row.period_end, sample_row.announce_date
            code = sample_row.code
            folder = output / f"{code}-{end:%Y%m%d}"
            folder.mkdir(exist_ok=True)
            result = {"code": code, "period_end": end.date(), "announce_date": announced.date(),
                      "segment": sample_row.segment, "forecast_type": sample_row.forecast_type,
                      "forecast_low": sample_row.forecast_low, "forecast_high": sample_row.forecast_high}
            try:
                originals, corrected = find_announcements(session, folder, code, orgs[code], end, announced)
                result["corrections"] = corrected
                if not originals:
                    raise ValueError("No matching first announcement in CNINFO directory")
                timestamp, title, adjunct = originals[0]
                source = STATIC + "/" + adjunct.lstrip("/")
                pdf = folder / "original.pdf"
                content = cached(session, pdf, source)
                text = "".join(page.extract_text() or "" for page in PdfReader(pdf).pages)
                (folder / "text.txt").write_text(text)
                cleaned = re.sub(r"\s+", "", text)
                kind = sample_row.forecast_type
                aliases = {"预增": ("预增", "同向上升"), "扭亏": ("扭亏",),
                           "预减": ("预减", "同向下降"), "首亏": ("首亏", "首次亏损")}
                # CNINFO forms may list every possible type with checkbox marks.
                # Require the chosen label to have a selected mark or prose evidence.
                type_evidence = any(re.search(rf"(?:[√✓☑]|为){word}|{word}[√✓☑]", cleaned)
                                    for word in aliases[kind])
                result.update(source=source, title=title, sha256=hashlib.sha256(content).hexdigest(),
                              first_document_date=timestamp.date(),
                              date_match=timestamp.date() == announced.date(),
                              amount_match=check_amounts(text, sample_row.forecast_low, sample_row.forecast_high),
                              type_match=type_evidence)
                result["verified"] = all(result[key] for key in ("date_match", "amount_match", "type_match"))
            except (KeyError, ValueError, requests.RequestException) as exc:
                status = exc.response.status_code if isinstance(exc, requests.HTTPError) else None
                result.update(verified=False, issue=f"HTTP {status}" if status else str(exc))
            records.append(result)
    evidence = pd.DataFrame(records)
    evidence.to_csv(output / "crosscheck.csv", index=False)
    report = {"sample": len(evidence), "verified": int(evidence.verified.sum()),
              "fields_matched": {key: int(evidence[key].eq(True).sum()) if key in evidence else 0
                                 for key in ("date_match", "amount_match", "type_match")},
              "pdfs": int(evidence.source.notna().sum()) if "source" in evidence else 0,
              "input_gate": bool(evidence.verified.all())}
    (output / "summary.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disclosures", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--stock-master", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.disclosures, args.output, args.stock_master), ensure_ascii=False))
