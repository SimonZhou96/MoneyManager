"""Archive the frozen H26 ROE and H27 investor-relations source checks."""

import argparse
from collections import Counter
import csv
from datetime import date, datetime
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo


def roe(filings, output):
    import baostock as bs

    groups = {}
    for row in csv.DictReader(filings.open()):
        groups.setdefault(row["code"], []).append(row)
    sample = []
    for position, group in enumerate(sorted(groups.items())):
        _, rows = group
        rows = sorted(rows, key=lambda row: row["period_end"])
        size = 8 if position < 2 else 7
        sample.extend(rows[i * (len(rows) - 1) // (size - 1)] for i in range(size))
    assert len(sample) == 30
    login = bs.login()
    if login.error_code != "0":
        raise RuntimeError(f"BaoStock login: {login.error_msg}")
    captured = []
    try:
        for row in sample:
            code = row["code"]
            period = date.fromisoformat(row["period_end"])
            provider = ("sh." if code.startswith("6") else "sz.") + code
            result = bs.query_profit_data(provider, year=period.year, quarter=(period.month+2)//3)
            delivered = []
            while result.error_code == "0" and result.next():
                delivered.append(dict(zip(result.fields, result.get_row_data(), strict=True)))
            matched = [item for item in delivered if item["statDate"] == row["period_end"]]
            captured.append({
                "code": code, "period_end": row["period_end"], "original_date": row["announce_date"],
                "source": row["source"], "error_code": result.error_code, "rows": delivered,
                "date_matches": len(matched) == 1 and matched[0]["pubDate"] == row["announce_date"],
                "roe_available": len(matched) == 1 and bool(matched[0].get("roeAvg")),
            })
    finally:
        bs.logout()
    summary = {"queries": len(captured), "date_matches": sum(item["date_matches"] for item in captured),
               "roe_available": sum(item["roe_available"] for item in captured),
               "first_release_version_fields": sorted({field for item in captured for row in item["rows"]
                   for field in row if re.search(r"update|version|revision", field, re.I)})}
    (output/"roe-audit.json").write_text(json.dumps(captured, indent=2)+"\n")
    return summary


def visits(output):
    import io

    import requests
    from pypdf import PdfReader

    endpoint = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    windows = ("2014-05-01~2014-06-30", "2019-05-01~2019-06-30", "2024-05-01~2024-06-30")
    rows, catalog = [], []
    with requests.Session() as session:
        session.headers.update({"Referer":"https://www.cninfo.com.cn/","User-Agent":"Mozilla/5.0"})
        for window in windows:
            query = {"stock":"","column":"szse","tabName":"fulltext","pageSize":30,"pageNum":1,
                     "searchkey":"投资者关系活动记录表","category":"","seDate":window,"isHLtitle":"false",
                     "plate":"","secid":"","trade":"","sortName":"time","sortType":"asc"}
            response = session.post(endpoint, data=query, timeout=20)
            response.raise_for_status()
            data = response.json()
            catalog.append({"window":window,"provider_total":data.get("totalAnnouncement"),
                            "rows":data.get("announcements") or []})
        (output/"catalog.json").write_text(json.dumps(catalog,ensure_ascii=False,indent=2)+"\n")
        for slot in catalog:
            eligible = [row for row in slot["rows"] if row.get("adjunctUrl","").lower().endswith(".pdf")
                        and str(row.get("secCode","")).startswith(("0","3"))]
            for item in eligible[:10]:
                stamp = datetime.fromtimestamp(item["announcementTime"]/1000, ZoneInfo("Asia/Shanghai"))
                url = "https://static.cninfo.com.cn/" + item["adjunctUrl"]
                out = {"window":slot["window"],"id":item["announcementId"],"code":item["secCode"],
                       "disclosed":stamp.date().isoformat(),"source":url}
                try:
                    reply=session.get(url,timeout=15)
                    reply.raise_for_status()
                    (output/f"{out['id']}.pdf").write_bytes(reply.content)
                    content=" ".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(reply.content)).pages[:2])
                    content=re.sub(r"\s+","",content)
                    evidence=re.findall(r"[☑√■●✓][　 ]*(特定对象调研|现场参观|分析师会议|业绩说明会|路演活动|电话会议|其他)",content)
                    activity=re.search(r"(?:时间|日期)[：:]?(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})",content)
                    out["record_date"]=(date(*map(int,activity.groups())).isoformat() if activity else None)
                    out["category"]=evidence
                    out["readable"]=bool(content)
                except (requests.RequestException,ValueError,TypeError) as exc:
                    out["error"]=str(exc)
                rows.append(out)
    (output/"visit-audit.json").write_text(json.dumps(rows,ensure_ascii=False,indent=2)+"\n")
    return {"windows":{slot["window"]:slot["provider_total"] for slot in catalog},
            "sample":len(rows),"readable":sum(bool(row.get("readable")) for row in rows),
            "with_disclosure_date":sum(row.get("readable",False) and bool(row["disclosed"]) for row in rows),
            "with_activity_date":sum(bool(row.get("record_date")) for row in rows),
            "categories":dict(Counter(kind for row in rows for kind in row.get("category",[])))}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=("roe","visits"))
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--filings",type=Path)
    args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    summary=roe(args.filings,args.output) if args.mode=="roe" else visits(args.output)
    (args.output/"summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2)+"\n")
    print(json.dumps(summary,ensure_ascii=False))
