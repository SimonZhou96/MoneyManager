"""Read A-share dated market cap and industry from a pinned Qlib ZIP."""

import argparse
from hashlib import file_digest
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pandas as pd


def load_metadata(archive, codes, eligible):
    with ZipFile(archive) as source:
        sessions = pd.to_datetime(source.read("cn_data/calendars/day.txt").decode().split())
        elig_by_code = {code: pd.Index(group.date) for code, group in eligible.groupby("code")}
        caps = []
        intervals = []
        for path in source.namelist():
            if path.endswith("/total_mv.day.bin"):
                symbol = path.split("/")[-2]
                code, exchange = symbol.split(".")
                if exchange not in ("SZ", "SH") or code not in elig_by_code or codes.get(code) != symbol:
                    continue
                raw = np.frombuffer(source.read(path), dtype="<f4")
                start = int(raw[0])
                if raw[0] != start or start < 0 or start + len(raw) - 1 > len(sessions):
                    raise ValueError(f"{symbol}: 市值与交易日历下标不匹配")
                dates = sessions[start:start + len(raw) - 1]
                values = pd.Series(raw[1:], index=dates).reindex(elig_by_code[code]).dropna()
                caps.append(pd.DataFrame({"code": code, "date": values.index, "market_cap": values.to_numpy()}))
            elif path.startswith("cn_data/industry/") and path.endswith(".txt"):
                sector = Path(path).stem
                frame = pd.read_csv(BytesIO(source.read(path)), sep="\t", header=None,
                                    names=["symbol", "begin", "end"], parse_dates=["begin", "end"])
                intervals.append(frame.assign(industry=sector))
    caps = pd.concat(caps, ignore_index=True).query("market_cap > 0")
    industries = pd.concat(intervals, ignore_index=True)
    industries["code"] = industries.symbol.str.split(".").str[0]
    industries = industries.loc[industries.code.map(codes).eq(industries.symbol)]
    admissible = caps.merge(industries[["code", "begin", "end", "industry"]], on="code")
    admissible = admissible.loc[admissible.date.between(admissible.begin, admissible.end)]
    admissible = admissible[["code", "date", "industry"]].drop_duplicates()
    conflicts = admissible.duplicated(["code", "date"], keep=False)
    return caps.merge(admissible.loc[~conflicts], on=["code", "date"], how="left", validate="one_to_one"), int(conflicts.sum())


def run(archive, panel, master, out):
    universe = pd.read_parquet(panel)
    eligible = universe.loc[universe.eligible, ["code", "date"]]
    security = pd.read_csv(master, dtype={"symbol": str})
    codes = {row.symbol: f"{row.symbol}.{'SH' if row.symbol.startswith('6') else 'SZ'}"
             for row in security.itertuples(index=False)}
    metadata, conflicts = load_metadata(archive, codes, eligible)
    out.parent.mkdir(parents=True, exist_ok=True)
    metadata.to_csv(out, index=False)
    with archive.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    audit = {"archive_sha256": digest, "eligible": len(eligible), "market_cap": len(metadata),
             "market_cap_and_industry": int(metadata.industry.notna().sum()), "ambiguous_industry_rows": conflicts}
    out.with_suffix(".json").write_text(json.dumps(audit, indent=2) + "\n")
    return audit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "panel", "master", "out"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    print(json.dumps(run(**vars(parser.parse_args()))))
