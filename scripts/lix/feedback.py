"""AD 反馈记录：从通知列表里认出反馈通知，解析反馈时间与正文，按时间窗取数并合并跨午夜的行程。

口径（2026-12-19 定）：
- 只看通知（category=notice）里 action.type 为 200 的消息，标题形如“您1月15日9点30分的AD反馈成功”。
- 每条保留反馈时间（到分钟）和反馈正文；同一分钟提交了多次就列多条。
- 顺序照通知列表（最新在前），只按 messageId 去重。
- 默认查今天；相邻两条反馈不超过两小时算同一趟行程，跨午夜的那一段一起带出来。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import math
import re
from typing import NamedTuple, Optional

from . import config
from .errors import LixError

AD_TYPE = 200
TITLE = re.compile(r"^您(\d{1,2})月(\d{1,2})日(\d{1,2})点(\d{1,2})分的AD反馈成功$")
SUMMARY_PREFIX = re.compile(r"^处理进度[:：]\s*[^\r\n]+?\s*反馈内容[:：]\s*")
MOMENT_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d")

# 相邻两条反馈不超过两小时算同一趟行程。
GAP = timedelta(minutes=120)
# 通知发出时间比反馈时间晚一两分钟；多取十分钟的余量，免得漏掉窗口边界上的记录。
SLACK = timedelta(minutes=10)
# 标题里的时间不该晚于发出时间；晚得太多说明这条通知是上一年的。
YEAR_TOLERANCE = timedelta(minutes=10)


def format(moment):
    return moment.strftime("%Y-%m-%d %H:%M")


@dataclass(frozen=True)
class Record:
    message_id: str
    feedback_at: datetime   # 北京时间，到分钟
    sent_at: datetime       # 通知发出时间
    content: str

    @property
    def key(self):
        # 没有消息编号的通知按发出时间和正文认作同一条。
        return self.message_id or "%d|%s" % (int(self.sent_at.timestamp() * 1000), self.content)


class Window(NamedTuple):
    start: datetime
    end: datetime
    kind: str               # today / date / range
    merge_back: bool
    merge_forward: bool

    @property
    def merged(self):
        return self.merge_back or self.merge_forward

    def contains(self, moment):
        return self.start <= moment < self.end


def parse_moment(text):
    """把人写的“2027-01-15 22:00”变成北京时间；只写日期就是当天 0 点。认不出来抛 ValueError。"""
    normalized = str(text).strip().replace("/", "-").replace("年", "-").replace("月", "-").replace("日", " ").replace("T", " ")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    for pattern in MOMENT_FORMATS:
        try:
            return datetime.strptime(normalized, pattern).replace(tzinfo=config.TZ)
        except ValueError:
            continue
    raise ValueError("认不出的时间写法")


def resolve_window(*, now, date=None, start=None, end=None, merge=True):
    """三种时间窗：默认今天（向前合并）、指定某一天（前后都合并）、指定起止（严格）。"""
    bad = LixError("usage", "时间范围写得不对。" + "只写日期按当天 0 点算，时间用“2027-01-15 22:00”这样的写法。")
    if date is not None and (start is not None or end is not None):
        raise LixError("usage", "“某一天”和“起止时间”只能选一种。")
    try:
        if date is not None:
            if ":" in str(date):
                raise ValueError
            day = parse_moment(date)
            if day.hour or day.minute or day.second or day.microsecond:
                raise ValueError
            return Window(day, day + timedelta(days=1), "date", merge, merge)
        if start is not None or end is not None:
            if start is None:
                raise ValueError
            first = parse_moment(start)
            last = parse_moment(end) if end is not None else now
            if last <= first:
                raise ValueError
            return Window(first, last, "range", False, False)
        today = now.astimezone(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        return Window(today, max(now, today), "today", merge, False)
    except ValueError:
        raise bad from None


def parse(item):
    """一条通知如果是 AD 反馈，就解析成记录；不是就返回 None。"""
    try:
        action = json.loads(item.get("action") or "null")
    except ValueError:
        return None
    if not isinstance(action, dict):
        return None
    kind = action.get("type")
    if not ((type(kind) is int and kind == AD_TYPE) or (type(kind) is str and kind == AD_TYPE.__str__())):
        return None
    title = item.get("title")
    match = TITLE.fullmatch(title) if isinstance(title, str) else None
    sent = _sent_at(item.get("sendOn"))
    if match is None or sent is None:
        return None
    month, day, hour, minute = (int(match.group(index)) for index in range(1, 5))
    try:
        try:
            feedback_at = datetime(sent.year, month, day, hour, minute, tzinfo=config.TZ)
        except ValueError:
            if month == 2 and day == 29:
                feedback_at = datetime(sent.year - 1, month, day, hour, minute, tzinfo=config.TZ)
            else:
                raise
        if feedback_at - sent > YEAR_TOLERANCE:
            feedback_at = datetime(sent.year - 1, month, day, hour, minute, tzinfo=config.TZ)
    except ValueError:
        return None
    summary = item.get("summary")
    if not isinstance(summary, str):
        summary = ""
    content = SUMMARY_PREFIX.sub("", summary, count=1).strip() if SUMMARY_PREFIX.match(summary) else summary.strip()
    message_id = item.get("messageId")
    return Record(str(message_id) if isinstance(message_id, (str, int)) and message_id != "" else "",
                  feedback_at, sent, content)


class Page(NamedTuple):
    """通知列表的一页。fetch 必须返回这个类型，取数这边只认它的两个字段。"""
    elements: list                   # 这一页的通知，原样
    total_pages: Optional[int]       # 服务端说的总页数；没说或认不出时为 None


def collect(fetch, window, max_pages=config.MAX_PAGES):
    """逐页取通知，直到能确定窗口里的记录和跨午夜的行程都取全。返回 (记录, 是否取全)。

    记录按通知列表的顺序（最新在前）。分页跟着行程链条走：每取一页就重算已经并入的最早一条反馈，
    取到“这一条再往前两小时”之前的通知为止。
    """
    records, seen, oldest = [], set(), None
    for page_number in range(max_pages):
        data = fetch(page_number)
        elements = [item for item in data.elements if isinstance(item, dict)]
        for item in elements:
            sent = _sent_at(item.get("sendOn"))
            if sent is not None:
                oldest = sent if oldest is None else min(oldest, sent)
            record = parse(item)
            if record is not None and record.key not in seen:
                seen.add(record.key)
                records.append(record)
        total = data.total_pages
        ended = not elements or (type(total) is int and page_number + 1 >= total)
        if ended or (oldest is not None and oldest < _floor(records, window)):
            return select(records, window), True
    return select(records, window), False


def trips(records):
    """把记录按反馈时间排好，相邻间隔超过两小时就断开，得到一趟趟行程。"""
    groups, current = [], []
    for record in sorted(records, key=lambda record: (record.feedback_at, record.sent_at)):
        if current and record.feedback_at - current[-1].feedback_at > GAP:
            groups.append(current)
            current = []
        current.append(record)
    if current:
        groups.append(current)
    return groups


def _touches(trip, window):
    return any(window.contains(record.feedback_at) for record in trip)


def _wanted(records, window):
    """要返回的记录的键。不合并就是窗口内的；合并时，碰到窗口的行程整趟带出。"""
    if not window.merged:
        return {record.key for record in records if window.contains(record.feedback_at)}
    wanted = set()
    for trip in trips(records):
        if _touches(trip, window):
            for record in trip:
                if (window.merge_back or record.feedback_at >= window.start) and \
                        (window.merge_forward or record.feedback_at < window.end):
                    wanted.add(record.key)
    return wanted


def _floor(records, window):
    """还要往回取到什么时候：不合并就是窗口下界前十分钟；合并时要覆盖会碰到的行程里最早的一条。"""
    floor = window.start - SLACK
    if window.merge_back:
        starts = [trip[0].feedback_at for trip in trips(records) if _touches(trip, window)]
        if starts:
            floor = min(floor, min(starts) - GAP - SLACK)
    return floor


def select(records, window):
    """从取到的记录里挑出要返回的：窗口内的，加上合并进来的跨午夜行程。顺序不变。"""
    wanted = _wanted(records, window)
    return [record for record in records if record.key in wanted]


def result(records, window, vehicle, *, complete, now, oldest_first=False, note=None,
           vehicle_annotation=None, vehicle_choice=None):
    """给命令行用的结果：车辆标注、时间范围、记录列表。"""
    ordered = list(reversed(records)) if oldest_first else list(records)
    vin = vehicle.get("vin") if vehicle else None
    output = {
        "ok": True, "generated_at": format(now.astimezone(config.TZ)), "timezone": "Asia/Shanghai",
        "range": {"from": format(window.start), "to": format(window.end), "kind": window.kind, "merged": window.merged},
        "complete": complete, "count": len(ordered), "vehicle": dict(vehicle) if vehicle else None,
        "records": [{"vin": vin, "time": format(record.feedback_at), "content": record.content} for record in ordered],
    }
    if vehicle_annotation is not None:
        output["vehicle_annotation"] = dict(vehicle_annotation)
    if vehicle_choice is not None:
        output["vehicle_choice"] = dict(vehicle_choice)
    if note:
        output["note"] = note
    return output


def _sent_at(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, config.TZ)
    except (OverflowError, OSError, ValueError):
        return None
