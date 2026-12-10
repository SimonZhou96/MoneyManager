"""Archive original A-share periodic reports from CNINFO's public issuer directory."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import time

import pandas as pd
import requests

HOST = "https://www.cninfo.com.cn"
STATIC = "https://static.cninfo.com.cn"
PERIODS = {"第一季度": "03-31", "半年度": "06-30", "第三季度": "09-30", "年度": "12-31"}
CATEGORIES = ";".join(f"category_{key}_szsh" for key in ("ndbg", "yjdbg", "bndbg", "sjdbg"))
TITLE = re.compile(
    r"(?P<year>\d{4})\s*年\s*(?P<period>第?一季度|第?三季度|半年度|年度)报告(?:全文)?$"
)


def cached_request(session, path, url, *, form=None, pdf=False):
    if path.is_file():
        return path.read_bytes()
    for attempt in range(3):
        try:
            reply = (session.post(url, data=form, timeout=20) if form is not None
                     else session.get(url, timeout=30))
            reply.raise_for_status()
            content = reply.content
            if pdf and not content.startswith(b"%PDF-"):
                raise ValueError("附件未返回 PDF")
            if not pdf:
                json.loads(content)
        except (requests.RequestException, ValueError):
            if attempt == 2:
                raise
            time.sleep(1 + attempt)
        else:
            temporary = path.with_suffix(".part")
            temporary.write_bytes(content)
            temporary.replace(path)
            time.sleep(.25)
            return content


def first_reports(events, first_year):
    earliest = {}
    for event in sorted(events, key=lambda row: (row["announcementTime"], row["adjunctUrl"])):
        title = re.sub(r"<[^>]*>", "", event["announcementTitle"]).strip()
        matched = TITLE.search(title)
        if not matched or int(matched["year"]) < first_year:
            continue
        kind = matched["period"]
        if kind in ("一季度", "三季度"):
            kind = "第" + kind
        period = f'{matched["year"]}-{PERIODS[kind]}'
        earliest.setdefault(period, (title, event))
    return earliest


def announcements(session, code, org, folder, first_year, end):
    found = {}
    form = {"stock": f"{code},{org}", "column": "szse", "tabName": "fulltext", "pageSize": 30,
            "plate": "", "searchkey": "", "secid": "", "trade": "", "sortName": "", "sortType": "",
            "category": CATEGORIES + ";", "seDate": f"{first_year}-01-01~{end}", "isHLtitle": "false"}
    page = 1
    while True:
        raw = cached_request(session, folder / f"page-{page:02}.json", HOST + "/new/hisAnnouncement/query",
                             form={**form, "pageNum": page})
        result = json.loads(raw)
        events = result.get("announcements") or []
        new = {item["adjunctUrl"] for item in events if item.get("adjunctUrl")} - found.keys()
        found.update((item["adjunctUrl"], item) for item in events if item.get("adjunctUrl"))
        if not events or page * 30 >= int(result.get("totalAnnouncement") or 0):
            return found.values()
        if not new:
            raise ValueError(f"{code} 第 {page} 页重复，无法确认目录覆盖")
        page += 1


def run(codes, archive, first_year, end):
    archive.mkdir(parents=True, exist_ok=True)
    rows, issues = [], []
    with requests.Session() as session:
        session.headers["Referer"] = HOST + "/"
        master = json.loads(cached_request(session, archive / "stock-master.json", HOST + "/new/data/szse_stock.json"))
        orgs = {item["code"]: item["orgId"] for item in master["stockList"]}
        for code in codes:
            folder = archive / code
            folder.mkdir(exist_ok=True)
            try:
                reports = first_reports(announcements(session, code, orgs[code], folder, first_year, end), first_year)
            except (KeyError, ValueError, requests.RequestException) as exc:
                issues.append({"code": code, "stage": "listing", "reason": type(exc).__name__, "detail": str(exc)})
                continue
            for period, (title, event) in sorted(reports.items()):
                source = STATIC + "/" + event["adjunctUrl"].lstrip("/")
                attachment = Path(event["adjunctUrl"]).stem
                file = folder / f"{period}-{attachment}.pdf"
                checksum = None
                try:
                    checksum = sha256(cached_request(session, file, source, pdf=True)).hexdigest()
                except (ValueError, requests.RequestException) as exc:
                    issues.append({"code": code, "period_end": period, "stage": "pdf", "reason": type(exc).__name__})
                stamp = pd.to_datetime(event["announcementTime"], unit="ms", utc=True).tz_convert("Asia/Shanghai")
                rows.append({"code": code, "period_end": period, "announce_date": stamp.date().isoformat(),
                             "raw_local_timestamp": stamp.isoformat(), "announce_session": "unknown",
                             "title": title, "source": source, "path": str(file.relative_to(archive)),
                             "sha256": checksum})
    pd.DataFrame(rows).to_csv(archive / "filings.csv", index=False)
    (archive / "issues.json").write_text(json.dumps(issues, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"issuers": len(codes), "filings": len(rows),
                      "pdfs": sum(row["sha256"] is not None for row in rows), "issues": len(issues)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codes", nargs="+", required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--first-year", type=int, default=2018)
    parser.add_argument("--end", default="2025-08-22")
    run(**vars(parser.parse_args()))
