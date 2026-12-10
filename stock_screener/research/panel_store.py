"""Validate offline research OHLCV snapshots and calculate data coverage."""
import numpy as np
import pandas as pd

BAR_FIELDS = ["open", "high", "low", "close", "volume"]
OPTIONAL_FIELDS = ["turnover", "unadjusted_close"]


def session_dates(values):
    """Parse ISO dates and CSV timestamps as their exchange-local date labels."""
    date_text = values.astype("string").str.extract(r"^(\d{4}-\d{2}-\d{2})(?:$|[ T])", expand=False)
    return pd.to_datetime(date_text, format="%Y-%m-%d", errors="coerce")


def read_membership(path, codes):
    frame = pd.read_csv(path, dtype=str)
    fields = {"code", "index_code", "effective_from", "effective_to"}
    if frame.empty or not fields.issubset(frame.columns):
        raise ValueError("历史成分 CSV 为空或缺少字段")
    frame["code"] = frame.code.str.strip()
    frame["index_code"] = frame.index_code.str.strip()
    ends_present = frame.effective_to.notna() & frame.effective_to.str.strip().ne("")
    for field in ("effective_from", "effective_to"):
        frame[field] = session_dates(frame[field])
    if (not frame.code.isin(codes).all() or frame.index_code.fillna("").eq("").any()
            or frame.effective_from.isna().any()
            or (ends_present & frame.effective_to.isna()).any()
            or frame.effective_to.le(frame.effective_from).any()):
        raise ValueError("历史成分含未知股票、缺失指数代码或无效生效区间")
    return frame.drop_duplicates()


def clean_bars(raw, sessions, codes):
    frame = raw.copy()
    frame["date"] = session_dates(frame.date)
    fields = BAR_FIELDS + [field for field in OPTIONAL_FIELDS if field in frame]
    frame[fields] = frame[fields].apply(pd.to_numeric, errors="coerce")
    frame["code"] = frame.code.str.strip()
    valid_key = frame.date.isin(sessions) & frame.code.isin(codes)
    prices = frame[["open", "high", "low", "close"]]
    valid_prices = (np.isfinite(prices).all(axis=1) & prices.gt(0).all(axis=1)
                    & frame.low.le(frame[["open", "close"]].min(axis=1))
                    & frame.high.ge(frame[["open", "close"]].max(axis=1)))
    valid_volume = np.isfinite(frame.volume) & frame.volume.ge(0)
    valid = frame.loc[valid_key & valid_prices & valid_volume, ["date", "code", *fields]]
    deduped = valid.drop_duplicates(["code", "date"], keep="last").sort_values(["date", "code"])
    quality = {"input_rows": len(raw), "invalid_rows": len(raw) - len(valid),
               "duplicate_rows": len(valid) - len(deduped), "accepted_rows": len(deduped)}
    by_code = {}
    for code, observed in deduped.groupby("code"):
        first, last = observed.date.iloc[[0, -1]]
        expected = int(((sessions >= first) & (sessions <= last)).sum())
        by_code[code] = {"first": str(first.date()), "last": str(last.date()), "bars": len(observed),
                         "missing_sessions": expected - len(observed),
                         "missing_rate": 1 - len(observed) / expected}
    quality["symbols"] = {code: by_code.get(code, {"bars": 0, "missing_rate": None}) for code in codes}
    return deduped, quality
