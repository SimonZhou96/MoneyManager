"""MySQL persistence and bilingual text search for task reports."""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Any

import jieba

from web.business import BusinessError


_TOKEN_PARTS = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[A-Za-z0-9]+")
_REPORT_COLUMNS = (
    "report_id", "task_id", "task_type", "title", "summary", "markets_json", "codes_json",
    "names_json", "passed_count", "generated_at", "task_date", "timeframe", "chain_key",
    "content_json", "content_text", "search_tokens", "revision",
)
PUBLISHED_INDEX_FORECAST = "published_index_forecast"


class ReportTextAnalyzer:
    """Normalize report text and queries into the same MySQL FULLTEXT tokens."""

    @staticmethod
    def flatten(value: Any) -> str:
        if isinstance(value, dict):
            return " ".join(ReportTextAnalyzer.flatten(item) for item in value.values())
        if isinstance(value, (list, tuple, set)):
            return " ".join(ReportTextAnalyzer.flatten(item) for item in value)
        if value is None or isinstance(value, bool):
            return "" if value is None else str(value)
        return str(value)

    def tokenize(self, value: str) -> list[str]:
        tokens = []
        for part in _TOKEN_PARTS.findall(value or ""):
            if _contains_cjk(part):
                tokens.extend(token.strip().lower() for token in jieba.cut(part) if token.strip())
            else:
                tokens.append(part.lower())
        return tokens

    def report_tokens(self, report: dict) -> str:
        searchable = " ".join((
            str(report.get("report_id") or ""), str(report.get("task_id") or ""),
            str(report.get("title") or ""), str(report.get("summary") or ""),
            self.flatten(report.get("names") or []), self.flatten(report.get("codes") or []),
            self.flatten(report.get("content") or {}),
        ))
        return " ".join(self.tokenize(searchable))


class MySqlReportRepository:
    """Stores reports and executes indexed full-text queries on a shared DB connection."""

    def __init__(self, database, analyzer: ReportTextAnalyzer | None = None):
        self.database = database
        self.analyzer = analyzer or ReportTextAnalyzer()

    def save(self, report: dict) -> None:
        content = report.get("content") or {}
        values = (
            report["report_id"], report["task_id"], report["task_type"], report["title"], report["summary"],
            _json(report.get("markets") or []), _json(report.get("codes") or []),
            _json(report.get("names") or []), int(report.get("passed_count") or 0),
            _mysql_datetime(report.get("generated_at")), _mysql_date(report.get("task_date")),
            report.get("timeframe") or "", report.get("chain_key") or "", _json(content),
            self.analyzer.flatten(content), self.analyzer.report_tokens(report), int(report.get("revision") or 1),
        )
        sql = """INSERT INTO screening_reports (
                    report_id, task_id, task_type, title, summary, markets_json, codes_json, names_json,
                    passed_count, generated_at, task_date, timeframe, chain_key, content_json,
                    content_text, search_tokens, revision)
                 VALUES (%s, %s, %s, %s, %s, CAST(%s AS JSON), CAST(%s AS JSON), CAST(%s AS JSON),
                         %s, %s, %s, %s, %s, CAST(%s AS JSON), %s, %s, %s)
                 ON DUPLICATE KEY UPDATE
                    task_id=VALUES(task_id), task_type=VALUES(task_type), title=VALUES(title),
                    summary=VALUES(summary), markets_json=VALUES(markets_json), codes_json=VALUES(codes_json),
                    names_json=VALUES(names_json), passed_count=VALUES(passed_count),
                    generated_at=VALUES(generated_at), task_date=VALUES(task_date), timeframe=VALUES(timeframe),
                    chain_key=VALUES(chain_key), content_json=VALUES(content_json),
                    content_text=VALUES(content_text), search_tokens=VALUES(search_tokens), revision=VALUES(revision)"""
        try:
            with self.database.conn.cursor() as cursor:
                cursor.execute(sql, values)
        except Exception as exc:
            raise BusinessError("REPORT_STORE_UNAVAILABLE", "报告写入 MySQL 失败，已保留草稿，可重试入库") from exc

    @staticmethod
    def _visibility(user_id):
        return """(task_type <> 'index_outlook' OR chain_key=%s OR EXISTS (
            SELECT 1 FROM index_outlook_jobs
            WHERE job_id=screening_reports.task_id AND user_id=%s AND status='succeeded'
        ))""", [PUBLISHED_INDEX_FORECAST, user_id]

    def get(self, report_id: str, *, user_id=None) -> dict | None:
        visibility, params = self._visibility(user_id)
        try:
            with self.database.conn.cursor() as cursor:
                cursor.execute(
                    f"SELECT {', '.join(_REPORT_COLUMNS)} FROM screening_reports WHERE report_id=%s AND {visibility}",
                    (report_id, *params),
                )
                row = cursor.fetchone()
        except Exception as exc:
            raise BusinessError("REPORT_STORE_UNAVAILABLE", "报告详情读取暂不可用，请稍后重试") from exc
        return _row_to_report(row) if row else None

    def index_range_coverage(self, report_prefix, target, issued):
        """Coverage over the latest distinct settled dates for one published index."""
        with self.database.conn.cursor() as cursor:
            cursor.execute(
                """SELECT JSON_EXTRACT(content_json, '$.index_forecast.range_shadow_review'),
                          JSON_UNQUOTE(JSON_EXTRACT(content_json, '$.index_forecast.base_date'))
                   FROM screening_reports
                   WHERE chain_key=%s AND report_id LIKE %s AND task_date<=%s
                     AND generated_at<%s
                     AND JSON_TYPE(JSON_EXTRACT(content_json, '$.index_forecast.range_shadow_review'))='OBJECT'
                   ORDER BY task_date DESC, generated_at DESC, report_id DESC""",
                (PUBLISHED_INDEX_FORECAST, report_prefix + "%", _mysql_date(target), _mysql_datetime(issued)),
            )
            settled = {}
            for raw_review, base_date in cursor:
                review = _decode_json(raw_review)
                day, covered = review.get("date"), review.get("har_covered")
                if isinstance(day, str) and day == base_date and day < target and isinstance(covered, bool):
                    settled.setdefault(day, covered)
        recent = sorted(settled, reverse=True)[:252]
        return sum(settled[day] for day in recent) / len(recent) if recent else None

    def recent_for_instrument(self, task_type, user_id, market, code, before, *, timeframe=None,
                              keywords="", additional_indexes=(), limit=3, generated_before=None,
                              since=None, include_reference_date=False):
        """Find owned reports for exact instrument codes. Without a baseline date, return newest first."""
        if not user_id:
            return []
        codes = [code]
        if task_type == "index_outlook":
            owner = """SELECT 1 FROM index_outlook_jobs WHERE job_id=r.task_id COLLATE utf8mb4_unicode_ci
                       AND user_id=%s AND status='succeeded'"""
            codes.extend(additional_indexes)
        elif task_type == "single_stock":
            # Older reports and stock-run tables can have different utf8mb4 collations.
            owner = """SELECT 1 FROM single_stock_runs WHERE run_id=r.task_id COLLATE utf8mb4_0900_ai_ci AND user_id=%s
                       AND market=%s AND normalized_code=%s AND status='completed'"""
            codes.append(code.split(".", 1)[-1] if code.startswith(("SH.", "SZ.", "BJ.", "HK.", "US.")) else code)
        else:
            return []
        owner_params = [user_id] if task_type == "index_outlook" else [user_id, market, code]
        period_clause = " AND r.timeframe=%s" if timeframe else ""
        date_operator = "<=" if include_reference_date else "<"
        date_clause = f" AND r.task_date {date_operator} %s" if before is not None else ""
        generated_clause = " AND r.generated_at < %s" if generated_before else ""
        since_clause = " AND r.task_date >= %s" if since else ""
        columns = ", ".join("r." + column for column in _REPORT_COLUMNS)
        tokens = " ".join(dict.fromkeys(self.analyzer.tokenize(keywords))) if before is not None else ""
        select_score = ", MATCH(r.search_tokens) AGAINST (%s IN NATURAL LANGUAGE MODE)" if tokens else ""
        order_score = f"{len(_REPORT_COLUMNS) + 1} DESC, " if tokens else ""
        order_date = "r.task_date DESC, " if before is not None else ""
        limit = min(50, max(1, int(limit)))
        with self.database.conn.cursor() as cursor:
            cursor.execute(
                f"""SELECT {columns}{select_score} FROM screening_reports r
                    WHERE r.task_type=%s{date_clause}
                      AND JSON_CONTAINS(r.markets_json, CAST(%s AS JSON))
                      AND JSON_OVERLAPS(r.codes_json, CAST(%s AS JSON))
                      {period_clause}{generated_clause}{since_clause} AND EXISTS ({owner})
                    ORDER BY {order_score}{order_date}r.generated_at DESC, r.report_id DESC LIMIT {limit}""",
                (*([tokens] if tokens else []), task_type, *([before] if before is not None else []),
                 _json(market), _json(codes),
                 *([timeframe] if timeframe else []),
                 *([_mysql_datetime(generated_before)] if generated_before else []),
                 *([since] if since else []), *owner_params),
            )
            return [
                {**_row_to_report(row), "keyword_relevance": float(row[-1] or 0)}
                if tokens else _row_to_report(row) for row in cursor.fetchall()
            ]

    def index_news_trials(self, user_id, symbol, version, method_version):
        with self.database.conn.cursor() as cursor:
            cursor.execute("""
                SELECT JSON_EXTRACT(r.content_json, '$.index_news_trial'), r.generated_at
                FROM index_outlook_jobs j
                JOIN screening_reports r ON r.report_id=j.report_id COLLATE utf8mb4_0900_ai_ci
                WHERE j.user_id=%s AND j.symbol=%s AND j.status='succeeded'
                  AND JSON_UNQUOTE(JSON_EXTRACT(r.content_json, '$.index_news_trial.version'))=%s
                  AND COALESCE(
                      JSON_UNQUOTE(JSON_EXTRACT(r.content_json, '$.index_news_trial.baseline_method_version')),
                      JSON_UNQUOTE(JSON_EXTRACT(r.content_json, '$.index_outlook.method_version'))
                  )=%s
                  AND JSON_UNQUOTE(JSON_EXTRACT(r.content_json, '$.index_news_trial.adjusted.direction'))
                      IN ('涨','跌','持平')
                ORDER BY r.generated_at, r.report_id
            """, (user_id, symbol, version, method_version))
            return [(json.loads(trial), stamp.replace(tzinfo=timezone.utc)) for trial, stamp in cursor.fetchall()]

    def search(self, q: str = "", page: int = 1, page_size: int = 20, *, user_id=None, task_type=None, generated_date=None) -> dict:
        if page < 1 or not 1 <= page_size <= 100 or page * page_size > 10000:
            raise BusinessError("INVALID_REPORT_PAGINATION", "报告分页参数超出范围")

        query = q.strip()
        tokens = " ".join(self.analyzer.tokenize(query))
        exact_clause = "(report_id=%s OR task_id=%s OR JSON_CONTAINS(codes_json, CAST(%s AS JSON)))"
        exact_params = [query, query, _json(query)]
        relevance_select = "0 AS relevance"
        rank_select = "0 AS exact_match"
        where = "1=1"
        select_params: list[Any] = []
        where_params: list[Any] = []
        rank_params: list[Any] = []
        if query:
            rank_select = f"CASE WHEN {exact_clause} THEN 1 ELSE 0 END AS exact_match"
            rank_params = list(exact_params)
            if tokens:
                relevance_select = "MATCH(search_tokens) AGAINST (%s IN NATURAL LANGUAGE MODE) AS relevance"
                where = f"(MATCH(search_tokens) AGAINST (%s IN NATURAL LANGUAGE MODE)>0 OR {exact_clause})"
                select_params = [tokens]
                where_params = [tokens, *exact_params]
            else:
                where = exact_clause
                where_params = list(exact_params)

        visibility, visible_params = self._visibility(user_id)
        where = f"({where}) AND {visibility}"
        where_params.extend(visible_params)
        if task_type:
            where += " AND task_type=%s"
            where_params.append(task_type)
        if generated_date:
            start = datetime.combine(generated_date, datetime.min.time(), tzinfo=ZoneInfo("Asia/Shanghai"))
            where += " AND generated_at >= %s AND generated_at < %s"
            where_params.extend((_mysql_datetime(start), _mysql_datetime(start + timedelta(days=1))))

        offset = (page - 1) * page_size
        sql = f"""SELECT report_id, task_id, task_type, title, summary, markets_json, codes_json,
                         names_json, passed_count, generated_at, task_date, timeframe, chain_key,
                         content_text, {relevance_select}, {rank_select}
                  FROM screening_reports WHERE {where}
                  ORDER BY exact_match DESC, relevance DESC, generated_at DESC, report_id ASC
                  LIMIT %s OFFSET %s"""
        count_sql = f"SELECT COUNT(*) FROM screening_reports WHERE {where}"
        try:
            with self.database.conn.cursor() as cursor:
                cursor.execute(count_sql, where_params)
                total = int((cursor.fetchone() or (0,))[0])
                cursor.execute(sql, [*select_params, *rank_params, *where_params, page_size, offset])
                reports = [_row_to_list_report(row) for row in cursor.fetchall() or []]
        except BusinessError:
            raise
        except Exception as exc:
            raise BusinessError("REPORT_STORE_UNAVAILABLE", "报告搜索暂不可用，请稍后重试") from exc

        if query:
            for report in reports:
                report["highlights"] = self._highlights(report, query)
        else:
            for report in reports:
                report.pop("content_text", None)
        return {"reports": reports, "total": total, "page": page, "page_size": page_size}

    def _highlights(self, report: dict, query: str) -> dict:
        tokens = list(dict.fromkeys(self.analyzer.tokenize(query)))
        highlights = {}
        for field in ("title", "summary", "task_id"):
            parts = _highlight_segments(str(report.get(field) or ""), tokens)
            if any(part["matched"] for part in parts):
                highlights[field] = [parts]
        for field in ("names", "codes"):
            text = " · ".join(report.get(field) or [])
            parts = _highlight_segments(text, tokens)
            if any(part["matched"] for part in parts):
                highlights["company_names" if field == "names" else "codes"] = [parts]
        snippets = _highlight_snippets(str(report.pop("content_text", "") or ""), tokens)
        if snippets:
            highlights["content_text"] = snippets
        return highlights


def _highlight_snippets(text: str, tokens: list[str], *, fragment_size: int = 160, limit: int = 2) -> list[list[dict]]:
    spans = _matching_spans(text, tokens)
    if not spans:
        return []
    fragments = []
    used_until = -1
    for start, end in spans:
        fragment_start = max(0, start - fragment_size // 2)
        fragment_end = min(len(text), fragment_start + fragment_size)
        if fragment_start < used_until:
            continue
        clipped = [(max(a, fragment_start) - fragment_start, min(b, fragment_end) - fragment_start)
                   for a, b in spans if a < fragment_end and b > fragment_start]
        fragments.append(_segments_from_spans(text[fragment_start:fragment_end], clipped))
        used_until = fragment_end
        if len(fragments) >= limit:
            break
    return fragments


def _highlight_segments(text: str, tokens: list[str]) -> list[dict]:
    return _segments_from_spans(text, _matching_spans(text, tokens))


def _matching_spans(text: str, tokens: list[str]) -> list[tuple[int, int]]:
    spans = []
    for token in tokens:
        if not token:
            continue
        needle = re.escape(token)
        spans.extend((match.start(), match.end()) for match in re.finditer(needle, text, re.IGNORECASE))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _segments_from_spans(text: str, spans: list[tuple[int, int]]) -> list[dict]:
    segments = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            segments.append({"text": text[cursor:start], "matched": False})
        if end > start:
            segments.append({"text": text[start:end], "matched": True})
        cursor = max(cursor, end)
    if cursor < len(text):
        segments.append({"text": text[cursor:], "matched": False})
    return segments or ([{"text": text, "matched": False}] if text else [])


def _contains_cjk(value: str) -> bool:
    return any("\u3400" <= char <= "\u9fff" or "\uf900" <= char <= "\ufaff" for char in value)


def _json(value: Any) -> str:
    return json.dumps(_json_safe(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _json_safe(value: Any):
    """Convert report values to the JSON types supported by MySQL JSON columns."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        items = sorted(value, key=str) if isinstance(value, set) else value
        return [_json_safe(item) for item in items]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    # Accept NumPy and similar scalar values without depending on that library.
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _json_safe(item())
        except (TypeError, ValueError):
            pass
    return str(value)


def _mysql_datetime(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        result = value
    else:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return result.astimezone(timezone.utc).replace(tzinfo=None) if result.tzinfo else result


def _mysql_date(value: str | date) -> date:
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _serialize_report_dates(report: dict) -> None:
    generated_at = report.get("generated_at")
    if isinstance(generated_at, datetime):
        # MySQL DATETIME drops the zone; report writes are normalized to UTC.
        utc = generated_at if generated_at.tzinfo else generated_at.replace(tzinfo=timezone.utc)
        report["generated_at"] = utc.astimezone(timezone.utc).isoformat()
    task_date = report.get("task_date")
    if isinstance(task_date, date):
        report["task_date"] = task_date.isoformat()


def _row_to_report(row, *, include_content: bool = True) -> dict:
    if not row:
        return {}
    report = dict(zip(_REPORT_COLUMNS, row))
    for field in ("markets_json", "codes_json", "names_json", "content_json"):
        value = report.get(field)
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8")
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                value = {} if field == "content_json" else []
        report[field] = value if value is not None else ({} if field == "content_json" else [])
    for source, target in (("markets_json", "markets"), ("codes_json", "codes"),
                           ("names_json", "names"), ("content_json", "content")):
        report[target] = report.pop(source)
    _serialize_report_dates(report)
    report.pop("search_tokens", None)
    if not include_content:
        report.pop("content", None)
        report.pop("revision", None)
    report.pop("content_text", None)
    return report


def _row_to_list_report(row) -> dict:
    names = (
        "report_id", "task_id", "task_type", "title", "summary", "markets_json", "codes_json",
        "names_json", "passed_count", "generated_at", "task_date", "timeframe", "chain_key",
        "content_text", "relevance", "exact_match",
    )
    report = dict(zip(names, row))
    for source, target in (("markets_json", "markets"), ("codes_json", "codes"), ("names_json", "names")):
        report[target] = _decode_json(report.pop(source))
    _serialize_report_dates(report)
    report.pop("relevance", None)
    report.pop("exact_match", None)
    return report


def _decode_json(value):
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    return json.loads(value) if isinstance(value, str) else value
