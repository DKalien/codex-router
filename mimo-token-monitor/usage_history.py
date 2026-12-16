"""保存监控器成功获得的额度观测值。只写入允许的数值和窗口元数据。"""

import math
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import astuple, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import _project_data_dir

OFFICIAL = "openai"
WLB = "wlb-relay"
SUPER = "supergpt-relay"
LABELS = {OFFICIAL: "官方", WLB: "WLB", SUPER: "SuperGPT"}
DAY = 86400


@dataclass(frozen=True)
class Sample:
    at: float
    provider: str
    seconds: int              # 余额没有重置窗口，记为 0
    value: float              # 已用额度、已用百分比或可用余额
    cap: float | None
    unit: str
    reset: float | None
    source: str
    plan: str
    series: str               # 进程启动和设置修改后重新取基线，不保存账号或密钥


def new_series():
    return uuid.uuid4().hex


def parse_reset(reset_at, reset_after=None, *, now=None):
    """优先解析绝对重置时间，缺失时采用相对秒数。"""
    parsed = reset_at if isinstance(reset_at, datetime) else None
    if parsed is None and isinstance(reset_at, (int, float)) and not isinstance(reset_at, bool):
        try:
            parsed = datetime.fromtimestamp(float(reset_at), timezone.utc)
        except (OSError, OverflowError, ValueError):
            parsed = None
    if parsed is None:
        raw_value = str(reset_at or "").strip()
        if raw_value:
            try:
                parsed = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
            except ValueError:
                try:
                    parsed = datetime.fromtimestamp(float(raw_value), timezone.utc)
                except (OSError, OverflowError, ValueError):
                    parsed = None
    if parsed is not None:
        try:
            return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed
        except (OverflowError, OSError, ValueError):
            pass

    try:
        seconds = float(reset_after)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    if now is None:
        now = datetime.now()
    try:
        return now + timedelta(seconds=seconds)
    except OverflowError:
        return None


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def samples(provider, result, at, series):
    if not result.get("ok"):
        return []
    if provider == SUPER:
        balance, unit = result.get("balance"), result.get("currency")
        if _number(balance) and unit in ("USD", "CNY"):
            return [Sample(at, SUPER, 0, balance, None, unit, None, "live", "", series)]
        return []
    data = result.get("data")
    if not isinstance(data, dict) or data.get("stale"):
        return []
    if provider == WLB:
        windows = [(data.get("daily"), DAY), (data, 7 * DAY)]
        source, plan = "live", ""
    elif provider == OFFICIAL:
        source = data.get("source")
        if source not in ("local_codex_auth", "session_cookie", "history"):
            return []
        windows = [(data.get("primary"), 18000), (data.get("secondary"), 7 * DAY)]
        plan = data.get("plan_type") or ""
        if not isinstance(plan, str) or len(plan) > 24 or not plan.replace("-", "").replace("_", "").isalnum():
            plan = ""
    else:
        return []
    points = []
    for window, seconds in windows:
        if not isinstance(window, dict) or window.get("invalid_measurement"):
            continue
        if provider == WLB:
            if not window.get("has_rate_limit"):
                continue
            value, cap, unit = window.get("measured_used", window.get("used")), window.get("limit"), "额度"
        else:
            value, cap, unit = window.get("used_percent"), 100, "%"
            seconds = window.get("window_seconds") or seconds
        if not (_number(value) and _number(cap) and cap > 0 and 0 <= value <= cap
                and type(seconds) is int and 0 < seconds <= 366 * DAY):
            continue
        reset = parse_reset(window.get("reset_at"), window.get("reset_after_seconds"),
                            now=datetime.fromtimestamp(at))
        try:
            reset_at = reset.timestamp() if reset is not None else None
        except (ValueError, OverflowError, OSError):
            reset_at = None
        points.append(Sample(at, provider, seconds, value, cap, unit, reset_at, source, plan, series))
    return points


def _database():
    return Path(_project_data_dir()) / "usage-history.db"


def save_samples(points):
    if not points:
        return
    path = _database()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS samples(
            at REAL, provider TEXT, seconds INTEGER, value REAL, cap REAL,
            unit TEXT, reset REAL, source TEXT, plan TEXT, series TEXT,
            PRIMARY KEY(at, provider, seconds))""")
        db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)",
                       [astuple(point) for point in points])
        db.execute("DELETE FROM samples WHERE at < ?", (points[0].at - 93 * DAY,))


def load_samples(start, end):
    path = _database()
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return [Sample(*row) for row in db.execute(
            "SELECT at,provider,seconds,value,cap,unit,reset,source,plan,series "
            "FROM samples WHERE at BETWEEN ? AND ? ORDER BY at", (start, end))]


def record_result(provider, result, series):
    """在查询线程记录，统计库不可用时仍交付原有用量。"""
    data = result.get("data")
    if not result.get("ok") or (isinstance(data, dict) and data.get("source") == "local_jsonl"):
        return
    try:
        points = samples(provider, result, time.time(), series)
        if points:
            save_samples(points)
        else:
            result["history_error"] = "缺少有效额度，未采样"
    except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error):
        result["history_error"] = "保存额度快照失败，请检查数据目录及数据库"
