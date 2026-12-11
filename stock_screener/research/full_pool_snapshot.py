"""Archive the inputs of an A-share Top20 task for forward research."""

from datetime import datetime
import gzip
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import pandas as pd


SHANGHAI = ZoneInfo("Asia/Shanghai")
BAR_COLUMNS = ("date", "open", "high", "low", "close", "volume", "turnover_rate")


class FullPoolSnapshot:
    def __init__(self, directory, task_id, check_date, codes, pool_types):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
            raise ValueError("Invalid screening task identifier")
        self.path = Path(directory) / f"{task_id}.json.gz"
        self.task_id = task_id
        self.date = str(check_date)
        self.codes = sorted(codes)
        self.pool_types = list(pool_types)
        self.quotes = {}

    def capture(self, code, frame, source):
        available = datetime.now(SHANGHAI)
        columns = [column for column in BAR_COLUMNS if column in frame]
        if "date" not in columns:
            return
        dates = pd.to_datetime(frame["date"], errors="coerce")
        if dates.dt.tz is not None:
            dates = dates.dt.tz_convert(SHANGHAI).dt.tz_localize(None)
        through_task_day = dates.lt(pd.Timestamp(self.date) + pd.Timedelta(days=1))
        bars = frame.loc[through_task_day, columns].copy()
        bars["date"] = dates[through_task_day].to_numpy()
        bars = bars.sort_values("date").tail(250)
        self.quotes[code] = {
            "source": source,
            "available_at": available.isoformat(),
            "bars": json.loads(bars.to_json(orient="records", date_format="iso")),
        }

    def publish(self, selected, expected_count):
        if len(set(self.codes)) != len(self.codes) or len(self.codes) != expected_count:
            raise ValueError("The run does not cover the original full pool")
        if len(set(selected)) != len(selected) or not set(selected) <= set(self.codes):
            raise ValueError("The selected candidates must belong to the full pool")
        payload = {
            "version": 1,
            "market": "A",
            "task_id": self.task_id,
            "date": self.date,
            "captured_at": datetime.now(SHANGHAI).isoformat(),
            "pool_types": self.pool_types,
            "pool_codes": self.codes,
            "top20_codes": selected,
            "quotes": self.quotes,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            try:
                with gzip.open(temporary, "wt", encoding="utf-8") as output:
                    json.dump(payload, output, ensure_ascii=False, allow_nan=False)
                temporary.flush()
                try:
                    os.link(temporary_path, self.path)
                except FileExistsError:
                    pass
            finally:
                temporary_path.unlink(missing_ok=True)


def mark_abnormal_turnover(snapshot, qualified_codes, turnover_ratios):
    """Mark candidates after a caller has verified month-end H11 eligibility."""
    codes = set(qualified_codes)
    if (len(codes) < 5 or len(codes) != len(qualified_codes)
            or codes != turnover_ratios.keys() or not codes <= set(snapshot["pool_codes"])):
        raise ValueError("Expected an exact set of H11-eligible pool members and ratios")
    if not all(not isinstance(value, bool) and isinstance(value, (int, float))
               and 0 < value < float("inf") for value in turnover_ratios.values()):
        raise ValueError("H11 turnover ratios must be finite and positive")
    ranked = sorted(codes, key=lambda code: (turnover_ratios[code], code))
    flagged = set(ranked[-(len(ranked) // 5):])
    return [
        {"code": code, "h11": code in flagged if code in codes else None}
        for code in snapshot["top20_codes"]
    ]
