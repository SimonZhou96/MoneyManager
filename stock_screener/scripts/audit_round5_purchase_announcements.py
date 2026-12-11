"""Audit the fixed H12 Eastmoney sample against original CNINFO announcements."""

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from scripts.audit_pivot_forecast_originals import cached
from scripts.fetch_a_pivot_originals import HOST, STATIC

SHANGHAI = ZoneInfo("Asia/Shanghai")


def take_evenly(rows, size):
    if len(rows) < size:
        raise ValueError(f"Expected at least {size} candidates, got {len(rows)}")
    return [rows[(2 * index + 1) * len(rows) // (2 * size)] for index in range(size)]


def load_sample(probe):
    repurchases = json.loads((probe / "repurchase.json").read_text())["result"]["data"]
    holders = json.loads((probe / "shareholder.json").read_text())["result"]["data"]
    selected = []
    for status in sorted({row["REPURPROGRESS"] for row in repurchases}):
        pool = sorted((row for row in repurchases if row["REPURPROGRESS"] == status and row["DIM_DATE"]),
                      key=lambda row: (row["DIM_SCODE"], row["DIM_DATE"], row["REPURCODE"]))
        for row in take_evenly(pool, 3):
            selected.append({"kind": "repurchase", "code": row["DIM_SCODE"], "provider_id": row["REPURCODE"],
                             "candidate_date": row["DIM_DATE"][:10], "provider_latest_date": row["UPD"][:10],
                             "provider_status": status, "holder": ""})
    holder_pool = sorted((row for row in holders if row["DIRECTION"] == "增持" and row["NOTICE_DATE"]),
                         key=lambda row: (row["SECURITY_CODE"], row["NOTICE_DATE"], row["HOLDER_NAME"]))
    distinct = {}
    for row in holder_pool:
        distinct.setdefault((row["SECURITY_CODE"], row["NOTICE_DATE"][:10]), row)
    for row in take_evenly(list(distinct.values()), 15):
        selected.append({"kind": "shareholder", "code": row["SECURITY_CODE"], "provider_id": "",
                         "candidate_date": row["NOTICE_DATE"][:10], "provider_latest_date": "",
                         "provider_status": "", "holder": row["HOLDER_NAME"]})
    if len(selected) != 30:
        raise ValueError("The fixed audit requires 15 candidates per source")
    return selected


def classify(title, keyword):
    if any(word in title for word in ("法律意见", "核查意见", "持股情况", "承诺函")):
        return "other"
    if any(word in title for word in ("终止", "取消", "未实施", "停止实施")):
        return "terminated"
    if any(word in title for word in ("完成", "结果", "届满", "期满", "实施完毕")):
        return "completed"
    if any(word in title for word in ("进展", "实施情况", "首次回购", "首次增持", "达到1%")):
        return "progress"
    if "提议" in title:
        return "proposal"
    if any(word in title for word in ("调整", "变更", "修订", "补充", "更正", "延期")):
        return "other"
    return "plan" if re.search(rf"{keyword}.{{0,20}}(?:方案|预案|报告书|计划)", title) else "other"


def fetch(session, path, url, form=None):
    try:
        return cached(session, path, url, form=form)
    except (requests.RequestException, ValueError):
        return cached(session, path, url, form=form)


def audit_row(job):
    from pypdf import PdfReader

    row, folder, orgs = job
    folder.mkdir(parents=True, exist_ok=True)
    target = date.fromisoformat(row["candidate_date"])
    start, end = target - timedelta(days=1), target + timedelta(days=1)
    keyword = "回购" if row["kind"] == "repurchase" else "增持"
    result = {**row, "match_date": "", "category": "unverified", "title": "", "url": "", "sha256": "",
              "prior_plan_reference": "", "holder_found": "", "status": "no_matching_document"}
    org = orgs.get(row["code"])
    if not org:
        return {**result, "status": "missing_issuer_id"}
    form = {"stock": f"{row['code']},{org}", "column": "szse", "tabName": "fulltext", "pageSize": 30,
            "pageNum": 1, "searchkey": "", "category": "", "seDate": f"{start}~{end}", "isHLtitle": "false"}
    try:
        with requests.Session() as session:
            session.headers["Referer"] = HOST + "/"
            data = json.loads(fetch(session, folder / "directory.json", HOST + "/new/hisAnnouncement/query", form))
            if data.get("hasMore"):
                return {**result, "status": "incomplete_directory"}
            candidates = []
            for item in data.get("announcements") or []:
                title = re.sub(r"<[^>]*>|\s+", "", item.get("announcementTitle", ""))
                relevant = keyword in title or keyword == "增持" and "权益变动" in title
                if item.get("secCode") != row["code"] or not relevant or not item.get("adjunctUrl"):
                    continue
                day = datetime.fromtimestamp(item["announcementTime"] / 1000, tz=SHANGHAI).date()
                candidates.append((abs((day - target).days), day, title, item["adjunctUrl"]))
            if not candidates:
                return result
            rank = {"plan": 0, "terminated": 1, "completed": 2, "progress": 3, "proposal": 4, "other": 5}
            _, day, title, attachment = min(candidates, key=lambda item: (item[0], rank[classify(item[2], keyword)], item[2:]))
            url = STATIC + "/" + attachment.lstrip("/")
            result.update(match_date=str(day), category=classify(title, keyword), title=title, url=url)
            file = folder / f"{Path(attachment).stem}.pdf"
            raw = fetch(session, file, url)
            result["sha256"] = hashlib.sha256(raw).hexdigest()
            text = "\n".join(page.extract_text() or "" for page in PdfReader(file).pages)
            (folder / "text.txt").write_text(text)
            compact = re.sub(r"\s+", "", text)
            holder = re.sub(r"[\s()（）\-—]", "", row["holder"])
            named = re.sub(r"(?:[()（）]代表|[()（）]|[\-—])", "", compact)
            result["holder_found"] = holder in named if holder else ""
            if keyword == "增持" and result["category"] == "other" and "权益变动" in title:
                if result["holder_found"] and re.search(r"增持[^。]{0,20}(?:股份|股票|股)|增持数量|增持比例", compact):
                    result["category"] = "equity_change"
            result["prior_plan_reference"] = bool(re.search(
                rf"(?:前期|此前|曾|已)披露[^。]{{0,50}}{keyword}[^。]{{0,30}}(?:计划|方案|报告书)|"
                rf"\d{{4}}年\d{{1,2}}月\d{{1,2}}日披露[^。]{{0,50}}{keyword}[^。]{{0,30}}(?:计划|方案|报告书)", compact))
            result["status"] = "original_archived" if compact else "original_text_unavailable"
    except (requests.RequestException, ValueError, KeyError) as error:
        result.update(status=f"request_or_document_error:{type(error).__name__}")
    return result


def run(probe, stock_master, output):
    output.mkdir(parents=True, exist_ok=True)
    sample = load_sample(probe)
    (output / "sample.json").write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n")
    orgs = {row["code"]: row["orgId"] for row in json.loads(stock_master.read_text())["stockList"]}
    jobs = [(row, output / "originals" / f"{index:02}-{row['code']}", orgs)
            for index, row in enumerate(sample, start=1)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = list(pool.map(audit_row, jobs))
    with (output / "audit.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    counts = {}
    for kind in ("repurchase", "shareholder"):
        part = [row for row in rows if row["kind"] == kind]
        exact = [row for row in part if row["match_date"] == row["candidate_date"] and row["status"] == "original_archived"]
        counts[kind] = {"sample": len(part), "originals_archived": sum(bool(row["sha256"]) for row in part),
                        "exact_date_by_title_category": dict(Counter(row["category"] for row in exact)),
                        "archive_status": dict(Counter(row["status"] for row in part))}
    (output / "summary.json").write_text(json.dumps(counts, ensure_ascii=False, indent=2) + "\n")
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("probe", "stock-master", "output"):
        parser.add_argument(f"--{key}", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.probe, args.stock_master, args.output), ensure_ascii=False))
