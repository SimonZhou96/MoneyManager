"""Archive paginated CNINFO title searches for the H12 return study."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
from pathlib import Path

import requests

from scripts.fetch_a_pivot_originals import HOST, cached_request

KEYWORDS = {"repurchase": "回购股份方案", "shareholder": "增持计划"}


def read_page(task):
    output, kind, start, end, page = task
    folder = output / kind / start[:4]
    folder.mkdir(parents=True, exist_ok=True)
    form = {"stock": "", "column": "szse", "tabName": "fulltext", "pageSize": 30, "pageNum": page,
            "searchkey": KEYWORDS[kind], "category": "", "seDate": f"{start}~{end}", "isHLtitle": "true",
            "plate": "", "secid": "", "trade": "", "sortName": "time", "sortType": "asc"}
    with requests.Session() as session:
        session.headers.update(Referer=HOST + "/", **{"User-Agent": "Mozilla/5.0"})
        data = json.loads(cached_request(session, folder / f"page-{page:03}.json",
                                        HOST + "/new/hisAnnouncement/query", form=form))
    if "totalpages" not in data or "announcements" not in data:
        raise ValueError(f"Unrecognized provider response for {kind} {start} page {page}")
    return data


def read_year(job):
    output, kind, start, end = job
    first = read_page((*job, 1))
    pages = ceil(int(first["totalAnnouncement"]) / 30)
    results = [first] if pages else []
    with ThreadPoolExecutor(max_workers=3) as pool:
        results.extend(pool.map(read_page, [(*job, page) for page in range(2, pages + 1)]))
    records = [item for result in results for item in result.get("announcements") or []]
    distinct = {item["announcementId"]: item for item in records}
    return {"kind": kind, "start": start, "end": end, "pages": pages, "provider_total": first["totalAnnouncement"],
            "records": len(records), "unique_records": len(distinct), "items": list(distinct.values())}


def run(output):
    jobs = [(output, kind, "2018-11-01" if year == 2018 else f"{year}-01-01",
             "2026-09-24" if year == 2026 else f"{year}-12-31")
            for kind in KEYWORDS for year in range(2018, 2027)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(read_year, jobs))
    (output / "catalog.json").write_text(json.dumps(results, ensure_ascii=False) + "\n")
    for result in results:
        print({key: result[key] for key in result if key != "items"}, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    run(parser.parse_args().output)
