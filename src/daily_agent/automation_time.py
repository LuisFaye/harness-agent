"""阶段 3 时区、夏令时（DST）与自然语言计划推算引擎（满足 C1）。

核心约定：
1. 始终以用户指定 IANA 时区（如 Asia/Shanghai、America/New_York）按本地日历推算，再转为 UTC 比较，
   完全不受宿主机本地时区影响；
2. 夏令时跳时（不存在的本地时刻，如 2026-03-08 02:30 America/New_York）：顺延至首个有效时刻（03:00 EDT）；
3. 夏令时回拨（重复的本地时刻，如 2026-11-01 01:30 America/New_York）：仅按首次出现（fold=0）触发一次；
4. 跨月（如每月 31 日在 2 月/4 月）：自动贴合当月最后一天，不跳过也不溢月。
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo

from daily_agent.automation_models import (
    ScheduleRule,
    TRIGGER_DAILY,
    TRIGGER_EVENT,
    TRIGGER_MONTHLY,
    TRIGGER_ONCE,
    TRIGGER_WEEKDAYS,
    TRIGGER_WEEKLY,
)

_WEEKDAY_CN = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}


def resolve_local_datetime_to_utc(local_naive: datetime, tz_name: str) -> datetime:
    """将无时区本地墙钟时刻安全转换为 UTC，严格处理夏令时跳时与重复时段（C1）。

    - 重复时刻（ambiguous, fall-back）：取 fold=0（首次出现），确保只触发一次；
    - 不存在时刻（non-existent, spring-forward）：顺延到该跳时后的首个有效时刻。
    """
    tz = ZoneInfo(tz_name)
    dt_fold0 = local_naive.replace(tzinfo=tz, fold=0)
    # 往返校验：先转 UTC 再转回目标时区
    roundtrip = dt_fold0.astimezone(timezone.utc).astimezone(tz)
    if roundtrip.replace(tzinfo=None) == local_naive:
        # 合法本地时刻（或重复时刻的首次 fold=0）
        return dt_fold0.astimezone(timezone.utc)

    # 不存在时刻（DST spring-forward 缺口）：定位跳变后的首个有效时刻
    # 取该时刻前后 3 小时窗口，二分找到偏移量发生正向跳变的第一秒
    before_naive = local_naive - timedelta(hours=2)
    after_naive = local_naive + timedelta(hours=2)
    before_utc = before_naive.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
    after_utc = after_naive.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
    lo = int(before_utc.timestamp())
    hi = int(after_utc.timestamp())
    base_offset = before_utc.astimezone(tz).utcoffset()
    while lo < hi:
        mid = (lo + hi) // 2
        cur_offset = datetime.fromtimestamp(mid, tz=timezone.utc).astimezone(tz).utcoffset()
        if cur_offset != base_offset:
            hi = mid
        else:
            lo = mid + 1
    return datetime.fromtimestamp(lo, tz=timezone.utc)


def _clamp_month_day(year: int, month: int, day_of_month: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(max(1, day_of_month), last_day))


def _add_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def compute_next_trigger_utc(rule: ScheduleRule, *, after_utc: datetime) -> datetime | None:
    """计算严格晚于 `after_utc` 的下一次 UTC 触发时刻。"""
    if after_utc.tzinfo is None:
        after_utc = after_utc.replace(tzinfo=timezone.utc)
    else:
        after_utc = after_utc.astimezone(timezone.utc)

    if rule.kind == TRIGGER_EVENT:
        return None

    tz = ZoneInfo(rule.timezone)
    local_after = after_utc.astimezone(tz)

    if rule.kind == TRIGGER_ONCE:
        if not rule.run_at_local:
            return None
        parsed = datetime.fromisoformat(rule.run_at_local)
        if parsed.tzinfo is not None:
            cand_utc = parsed.astimezone(timezone.utc)
        else:
            cand_utc = resolve_local_datetime_to_utc(parsed, rule.timezone)
        return cand_utc if cand_utc > after_utc else None

    target_time = time(hour=rule.hour, minute=rule.minute)

    if rule.kind in {TRIGGER_DAILY, TRIGGER_WEEKDAYS, TRIGGER_WEEKLY}:
        cur_date = local_after.date()
        # 最多向前扫描 16 天（覆盖所有周几和极端跨时区边界）
        for offset_days in range(0, 16):
            cand_date = cur_date + timedelta(days=offset_days)
            if rule.kind == TRIGGER_WEEKDAYS and cand_date.weekday() >= 5:
                continue
            if rule.kind == TRIGGER_WEEKLY:
                target_wd = 0 if rule.weekday is None else int(rule.weekday) % 7
                if cand_date.weekday() != target_wd:
                    continue
            cand_utc = resolve_local_datetime_to_utc(datetime.combine(cand_date, target_time), rule.timezone)
            if cand_utc > after_utc:
                return cand_utc
        return None

    if rule.kind == TRIGGER_MONTHLY:
        dom = int(rule.day_of_month or 1)
        year, month = local_after.year, local_after.month
        for _ in range(0, 24):
            cand_date = _clamp_month_day(year, month, dom)
            cand_utc = resolve_local_datetime_to_utc(datetime.combine(cand_date, target_time), rule.timezone)
            if cand_utc > after_utc:
                return cand_utc
            year, month = _add_month(year, month)
        return None

    raise ValueError(f"不支持的触发类型：{rule.kind}")


def preview_next_triggers(
    rule: ScheduleRule,
    *,
    now_utc: datetime,
    count: int = 3,
) -> list[dict[str, str]]:
    """返回接下来 N 次预期触发时刻（同时给出 UTC ISO 与目标时区本地时刻）。"""
    tz = ZoneInfo(rule.timezone)
    cursor = now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
    items: list[dict[str, str]] = []
    for _ in range(max(0, int(count))):
        nxt = compute_next_trigger_utc(rule, after_utc=cursor)
        if nxt is None:
            break
        items.append(
            {
                "utc": nxt.isoformat(),
                "local": nxt.astimezone(tz).isoformat(),
                "timezone": rule.timezone,
            }
        )
        cursor = nxt
    return items


def enumerate_due_triggers_utc(
    rule: ScheduleRule,
    *,
    first_due_utc: datetime,
    now_utc: datetime,
    max_scan: int = 128,
) -> list[datetime]:
    """枚举 `[first_due_utc, now_utc]` 内所有已到期（含漏跑）的触发时刻（UTC 升序）。"""
    due: list[datetime] = []
    cur = first_due_utc.astimezone(timezone.utc) if first_due_utc.tzinfo else first_due_utc.replace(tzinfo=timezone.utc)
    limit_utc = now_utc.astimezone(timezone.utc) if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
    while cur <= limit_utc and len(due) < max_scan:
        due.append(cur)
        nxt = compute_next_trigger_utc(rule, after_utc=cur)
        if nxt is None or nxt <= cur:
            break
        cur = nxt
    return due


def parse_natural_language_schedule(
    prompt: str,
    *,
    timezone_name: str = "Asia/Shanghai",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """解析自然语言定时需求，返回结构化规则、提取目标与最近 3 次触发预览（3.2.2）。"""
    text = str(prompt or "").strip()
    now = now_utc or datetime.now(timezone.utc)

    # 提取时分（支持 18 点 / 18:30 / 9点半 / 09:05）
    hour, minute = 9, 0
    m_colon = re.search(r"(\d{1,2})\s*[:：]\s*(\d{2})", text)
    m_cn = re.search(r"(\d{1,2})\s*点(?:\s*(半|\d{1,2}\s*分?))?", text)
    if m_colon:
        hour = max(0, min(23, int(m_colon.group(1))))
        minute = max(0, min(59, int(m_colon.group(2))))
    elif m_cn:
        hour = max(0, min(23, int(m_cn.group(1))))
        tail = (m_cn.group(2) or "").strip()
        if tail == "半":
            minute = 30
        elif tail:
            minute = max(0, min(59, int(re.sub(r"\D", "", tail) or "0")))

    kind = TRIGGER_DAILY
    weekday: int | None = None
    day_of_month: int | None = None
    event_type: str | None = None

    m_weekly = re.search(r"每(?:周|星期)([一二三四五六日天])", text)
    m_monthly = re.search(r"每月\s*(\d{1,2})\s*[日号]?", text)
    if "上传" in text and ("触发" in text or "完成时" in text or "自动" in text):
        kind = TRIGGER_EVENT
        event_type = "file_uploaded"
    elif "工作日" in text:
        kind = TRIGGER_WEEKDAYS
    elif m_weekly:
        kind = TRIGGER_WEEKLY
        weekday = _WEEKDAY_CN[m_weekly.group(1)]
    elif m_monthly:
        kind = TRIGGER_MONTHLY
        day_of_month = max(1, min(31, int(m_monthly.group(1))))
    elif "每天" in text or "每日" in text:
        kind = TRIGGER_DAILY

    rule = ScheduleRule(
        kind=kind,
        timezone=timezone_name,
        hour=hour,
        minute=minute,
        weekday=weekday,
        day_of_month=day_of_month,
        event_type=event_type,
    )
    previews = preview_next_triggers(rule, now_utc=now, count=3)
    return {
        "prompt": text,
        "goal": text,
        "rule": rule.to_dict(),
        "timezone": timezone_name,
        "next_runs": previews,
    }
