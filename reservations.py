from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from itertools import combinations_with_replacement, permutations
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Callable
import unicodedata
from uuid import uuid4

from data_structures import (
    BookingHashIndex,
    HoldExpiryMinHeap,
    PendingDuplicateBooking,
    PendingWaitlistOffer,
    ReminderMinHeap,
    ReservationRecord,
    WaitlistEntry,
    WaitlistHold,
    WaitlistQueueManager,
)


TAIPEI_TIME = timezone(timedelta(hours=8))
OPEN_PERIODS = ((time(11, 30), time(14, 30)), (time(17, 0), time(20, 0)))
TABLES = {2: range(1, 7), 4: range(7, 13)}
MAX_PARTY_SIZE = sum(size * len(tables) for size, tables in TABLES.items())
SPLIT_OFFER_MINUTES = 10
HOLD_CONFIRM_MINUTES = 10
PENDING_PROMPT_MINUTES = 10
REMINDER_LEAD_MINUTES = 60
MAX_SPLIT_OPTIONS = 13
DEFAULT_DURATION_MINUTES = 90

# 嚴格對應作業網頁的測試人員資料表（P01～P09）
TEST_PERSONAS: dict[str, tuple[str, str]] = {
    f"P{i:02d}": (f"測試{i:02d}", f"0900-000-00{i}") for i in range(1, 10)
}
PHONE_TO_PERSONA: dict[str, tuple[str, str]] = {
    re.sub(r"[^0-9]", "", phone): (code, name) for code, (name, phone) in TEST_PERSONAS.items()
}
NAME_TO_PERSONA: dict[str, tuple[str, str]] = {
    name: (code, re.sub(r"[^0-9]", "", phone)) for code, (name, phone) in TEST_PERSONAS.items()
}

FIELD_NAMES = ("日期", "時間", "人數", "聯絡方式")
RELATIVE_DAYS = {"今天": 0, "明天": 1, "後天": 2, "大後天": 3}
ISO_DATE = r"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}"
SLASH_DATE = r"[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}"
SHORT_SLASH_DATE = r"(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12][0-9]|3[01])"
SHORT_DASH_DATE = r"(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12][0-9]|3[01])"
CHINESE_DIGITS = dict(zip("零〇一二兩三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
CHINESE_NONZERO = "[一二兩三四五六七八九]"
NUMBER = rf"(?:[0-9]{{1,3}}|{CHINESE_NONZERO}?十{CHINESE_NONZERO}?|[零〇]?{CHINESE_NONZERO}|[零〇])"
WEEKDAY = re.compile(r"(?P<week>這|本|下)?(?:週|周|星期|禮拜)\s*(?P<weekday>[一二三四五六日天])")
MONTH_DAY = re.compile(rf"(?P<month>{NUMBER})\s*月\s*(?P<month_day>{NUMBER})\s*[日號]")
PEOPLE_UNIT = r"(?:個人|個|人|位)"
PEOPLE_PREFIX = r"(?:(?:一共|總共|共)\s*)?"
CLOCK_24 = r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]"
SPOKEN_CLOCK = re.compile(
    rf"(?P<period>凌晨|早上|上午|中午|下午|傍晚|晚上)\s*(?P<hour>{NUMBER})\s*"
    rf"(?:[點時](?:\s*(?:(?P<minute>{NUMBER})\s*分|(?P<half>半)|(?P<bare_minute>[0-9]{{2}})(?=[\s,;、]|$)))?"
    r"|:\s*(?P<colon_minute>[0-9]{2}))"
)
AMBIGUOUS_CLOCK = rf"{NUMBER}\s*[點時](?:\s*(?:半|{NUMBER}\s*分))?"
SEPARATOR = r"[\s,;、，]*"
CHINESE_CONTACT_LABEL = r"(?:聯絡方式|電話|手機|電子郵件|信箱)"
CONTACT_LABEL = rf"(?:{CHINESE_CONTACT_LABEL}|e-?mail)"
NAME_LABEL = r"(?:姓名|名字|大名|訂位人)"
CONTACT_PREFIX = rf"(?:{CHINESE_CONTACT_LABEL}\s*(?:是|:)?\s*|e-?mail(?:\s*(?:是|:)\s*|\s+))?"
BOOKING_PREFIX = re.compile(r"^(?:(?:我(?:們)?(?:想|要)|請(?:幫我)?|幫我)\s*)?(?:訂(?:位|桌)?|預約)[\s,;、，:]*")
PERSONA_PREFIX = re.compile(r"^(P0[1-9])[\s,;、，]*(?:(?:訂位|訂桌|訂|預約)[\s,;、，:]*)?", re.IGNORECASE)
LABEL = re.compile(rf"(日期|時間|人數|{NAME_LABEL}|{CONTACT_LABEL})\s*:\s*", re.IGNORECASE)

DATE_TOKEN = (
    rf"{ISO_DATE}|{SLASH_DATE}|{SHORT_SLASH_DATE}|{SHORT_DASH_DATE}|"
    rf"{'|'.join(RELATIVE_DAYS)}|{WEEKDAY.pattern}|{MONTH_DAY.pattern}"
)
COMPACT_FIELDS = (
    rf"(?P<day>{DATE_TOKEN})",
    rf"(?P<clock>{CLOCK_24}|{SPOKEN_CLOCK.pattern}|{AMBIGUOUS_CLOCK})",
    rf"(?P<people>{PEOPLE_PREFIX}{NUMBER}\s*{PEOPLE_UNIT})",
)
COMPACT_PATTERNS = tuple(
    re.compile(SEPARATOR.join(fields) + SEPARATOR + r"(?P<tail>[^\r\n]*)", re.IGNORECASE)
    for fields in permutations(COMPACT_FIELDS)
)
POSITIONAL_SIMPLE = re.compile(
    rf"^(?P<day>{DATE_TOKEN})[\s,;、，]+(?P<clock>{CLOCK_24}|{SPOKEN_CLOCK.pattern}|{AMBIGUOUS_CLOCK})"
    rf"[\s,;、，]+(?P<people>{PEOPLE_PREFIX}{NUMBER}(?:\s*{PEOPLE_UNIT})?)(?:[\s,;、，]+(?P<tail>[^\r\n]+))?$",
    re.IGNORECASE,
)
RESCHEDULE_TIME = re.compile(SEPARATOR.join(COMPACT_FIELDS[:2]))

BOOKING_REFERENCE = r"([RB])([0-9]{1,12})"
WAITLIST_REFERENCE = r"(W)([0-9]{1,12})"
CANCEL_BOOKING_CMD = re.compile(rf"取消(?:訂位)?\s*{BOOKING_REFERENCE}", re.IGNORECASE)
CANCEL_WAITLIST_CMD = re.compile(rf"取消(?:候補)?\s*{WAITLIST_REFERENCE}", re.IGNORECASE)
RESCHEDULE_COMMAND = re.compile(
    rf"(?:改期|更改訂位)\s*{BOOKING_REFERENCE}\s+(?:改成|改到|改為)?\s*(.+)", re.IGNORECASE
)
QUERY_COMMAND = re.compile(r"^(?:查詢(?:訂位|候補)?|查)\s*(.+)$", re.IGNORECASE)
SIM_TIME_COMMAND = re.compile(r"^(?:設定時間|模擬時間|設定模擬時間)\s+(.+)$", re.IGNORECASE)
CONFIRM_HOLD_COMMAND = re.compile(rf"^確認(?:候補|保留|訂位)?(?:\s+{WAITLIST_REFERENCE})?$", re.IGNORECASE)
DECLINE_HOLD_COMMAND = re.compile(rf"^放棄(?:候補|保留)?(?:\s+{WAITLIST_REFERENCE})?$", re.IGNORECASE)

EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
PHONE = re.compile(r"\+?[0-9][0-9() .-]{5,}[0-9]")
PHONE_IN_TEXT = re.compile(
    r"(?:(?<=^)|(?<=[\s,;、，:：]))"
    r"(?:\+?886[\s-]?[0-9]{1,2}[\s-]?[0-9]{3,4}[\s-]?[0-9]{3,4}"
    r"|09[0-9]{2}[-\s]?[0-9]{3}[-\s]?[0-9]{3}"
    r"|0[2-9][-\s]?[0-9]{3,4}[-\s]?[0-9]{4}"
    r"|\+?[0-9][0-9()-]{6,18}[0-9])"
    r"(?=$|[\s,;、，。)])"
)
PERSONA_CODE = re.compile(r"^P0[1-9]$", re.IGNORECASE)


class ReservationFormatError(ValueError):
    pass


@dataclass(frozen=True)
class ReservationRequest:
    start: datetime
    people: int
    contact: str
    name: str = ""


@dataclass(frozen=True)
class SplitOffer:
    text: str
    offer_id: str
    options: tuple[tuple[int, ...], ...]


@dataclass(frozen=True)
class PromptReply:
    """Text reply with optional quick-reply button pairs (label, text)."""

    text: str
    quick_replies: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class NotificationEvent:
    """Outbound notification persisted in DB and optionally pushed via LINE Push API."""

    id: int
    kind: str  # "reminder" | "hold_offer" | "hold_timeout" | "hold_declined"
    customer_id: str
    recipient_name: str
    recipient_phone: str
    reference: str
    message: str
    channel: str  # "line_push" | "dashboard_log"
    created_at: str
    quick_replies: tuple[tuple[str, str], ...] = ()


def format_phone(normalized: str) -> str:
    """Format 10-digit Taiwan mobile numbers as 0900-000-001 to match assignment format."""
    if len(normalized) == 10 and normalized.startswith("09") and normalized.isdigit():
        return f"{normalized[:4]}-{normalized[4:7]}-{normalized[7:]}"
    return normalized


def normalize_phone_or_contact(contact: str) -> str:
    contact = contact.strip().removesuffix("。").strip()
    if not contact:
        raise ReservationFormatError("還缺少聯絡方式。")
    if PERSONA_CODE.fullmatch(contact):
        _, phone = TEST_PERSONAS[contact.upper()]
        return re.sub(r"[^0-9]", "", phone)
    if PHONE.fullmatch(contact):
        digits = re.sub(r"[^0-9]", "", contact)
        if not 7 <= len(digits) <= 15:
            raise ReservationFormatError("請確認電話號碼是否完整。")
        return ("+" if contact.startswith("+") else "") + digits
    if len(contact) <= 254 and EMAIL.fullmatch(contact):
        address, domain = contact.rsplit("@", 1)
        return f"{address}@{domain.lower()}"
    raise ReservationFormatError("聯絡方式請填有效的電話（如 0900-000-001）或電子郵件。")


def resolve_persona_code(name: str, normalized_phone: str) -> str | None:
    if normalized_phone in PHONE_TO_PERSONA:
        return PHONE_TO_PERSONA[normalized_phone][0]
    if name in NAME_TO_PERSONA:
        return NAME_TO_PERSONA[name][0]
    return None


def display_person(name: str, normalized_phone: str) -> str:
    code = resolve_persona_code(name, normalized_phone)
    clean_name = name or (PHONE_TO_PERSONA[normalized_phone][1] if normalized_phone in PHONE_TO_PERSONA else "")
    if clean_name and code:
        return f"{clean_name}（{code}）"
    if clean_name:
        return clean_name
    return format_phone(normalized_phone) if normalized_phone else "現場顧客"


def booking_instructions() -> str:
    return (
        "請輸入日期、時間、人數、姓名與電話（或使用代號 P01～P09）。\n"
        "範例：\n"
        "• 訂位 12/24 18:00 2人 測試01 0900-000-001\n"
        "• 訂位 2026-12-24 18:00 3人 測試02 0900-000-002\n\n"
        "查詢與管理指令：\n"
        "• 查詢 R0001／查詢 W001／查詢 0900-000-001\n"
        "• 取消 R0001／取消候補 W001\n"
        "• 設定時間 2026-12-24 11:00／目前時間／重設時間"
    )


def _number(value: str) -> int:
    if value.isascii():
        return int(value)
    if "十" in value:
        tens, ones = value.split("十")
        return CHINESE_DIGITS.get(tens, 1) * 10 + CHINESE_DIGITS.get(ones, 0)
    return CHINESE_DIGITS[value[-1]]


def _reservation_time(value: str) -> time:
    value = value.strip()
    if re.fullmatch(CLOCK_24, value):
        hour, minute = map(int, value.split(":"))
        return time(hour, minute)

    spoken = SPOKEN_CLOCK.fullmatch(value)
    if spoken is None:
        raise ReservationFormatError("時間請用 24 小時制（例如 18:00），或填像「晚上六點」這樣有時段的寫法。")
    hour = _number(spoken["hour"])
    minute_text = spoken["minute"] or spoken["bare_minute"] or spoken["colon_minute"] or "0"
    minute = 30 if spoken["half"] else _number(minute_text)
    period = spoken["period"]
    if spoken["colon_minute"] and period in ("下午", "傍晚", "晚上") and 13 <= hour <= 23 and minute <= 59:
        return time(hour, minute)
    if not 1 <= hour <= 12 or not 0 <= minute <= 59:
        raise ReservationFormatError("請確認時間，例如晚上六點或晚上六點半。")

    if period == "中午":
        if hour not in (11, 12, 1, 2):
            raise ReservationFormatError("請確認中午的時間，也可以用 24 小時格式輸入。")
        hour = hour if hour >= 11 else hour + 12
    elif period == "晚上" and hour == 12:
        hour = 0
    elif period in ("下午", "傍晚", "晚上"):
        hour = hour % 12 + 12
    else:
        hour %= 12
    return time(hour, minute)


def _reservation_date(value: str, today: date) -> date:
    value = value.strip()
    try:
        if value in RELATIVE_DAYS:
            return today + timedelta(days=RELATIVE_DAYS[value])
        weekday = WEEKDAY.fullmatch(value)
        if weekday:
            weekday_index = 6 if weekday["weekday"] in "日天" else CHINESE_DIGITS[weekday["weekday"]] - 1
            if weekday["week"] is None:
                offset = (weekday_index - today.weekday()) % 7
            else:
                offset = weekday_index - today.weekday() + (7 if weekday["week"] == "下" else 0)
            return today + timedelta(days=offset)
        month_day = MONTH_DAY.fullmatch(value)
        if month_day:
            return date(today.year, _number(month_day["month"]), _number(month_day["month_day"]))
        if re.fullmatch(SLASH_DATE, value):
            y, m, d = map(int, value.split("/"))
            return date(y, m, d)
        if re.fullmatch(ISO_DATE, value):
            y, m, d = map(int, value.split("-"))
            return date(y, m, d)
        if re.fullmatch(SHORT_SLASH_DATE, value):
            m, d = map(int, value.split("/"))
            return date(today.year, m, d)
        if re.fullmatch(SHORT_DASH_DATE, value):
            m, d = map(int, value.split("-"))
            return date(today.year, m, d)
    except (ValueError, OverflowError) as exc:
        raise ReservationFormatError("這個日期不存在，請檢查年月日。") from exc
    raise ReservationFormatError("日期請填 12/24、2026-12-24、明天或 12月24日。")


def _extract_name_and_contact(tail: str, fallback_persona: str | None = None) -> tuple[str, str]:
    tail = tail.strip(" \t\r\n,;、，。")
    if not tail:
        if fallback_persona and fallback_persona.upper() in TEST_PERSONAS:
            name, phone = TEST_PERSONAS[fallback_persona.upper()]
            return name, normalize_phone_or_contact(phone)
        raise ReservationFormatError("還缺少聯絡方式（電話或電子郵件）。")

    # Shorthand persona code like "P01"
    if PERSONA_CODE.fullmatch(tail):
        name, phone = TEST_PERSONAS[tail.upper()]
        return name, normalize_phone_or_contact(phone)

    # Strip optional labels inside tail
    tail = re.sub(rf"(?:{NAME_LABEL})\s*(?:是|:)?\s*", "", tail)
    contact_match = EMAIL.search(tail) or PHONE_IN_TEXT.search(tail)
    if contact_match:
        raw_contact = contact_match.group(0).strip()
        contact = normalize_phone_or_contact(raw_contact)
        before = tail[: contact_match.start()].strip(" \t\r\n,;、，")
        after = tail[contact_match.end() :].strip(" \t\r\n,;、，。")
        before = re.sub(rf"{CONTACT_PREFIX}$", "", before, flags=re.IGNORECASE).strip(" \t\r\n,;、，:")
        name = (before or after).strip(" \t\r\n,;、，()")
        # If persona code written alongside phone e.g. "P01 0900-000-001"
        if PERSONA_CODE.fullmatch(name):
            name = TEST_PERSONAS[name.upper()][0]
        if not name and contact in PHONE_TO_PERSONA:
            name = PHONE_TO_PERSONA[contact][1]
        if not name and fallback_persona and fallback_persona.upper() in TEST_PERSONAS:
            name = TEST_PERSONAS[fallback_persona.upper()][0]
        return name, contact

    # Maybe tail is a known test name like "測試01"
    if tail in NAME_TO_PERSONA:
        _, phone = NAME_TO_PERSONA[tail]
        return tail, phone

    # Fallback: validate whole tail as contact (gives clean error message)
    clean_tail = re.sub(rf"^{CONTACT_PREFIX}", "", tail, flags=re.IGNORECASE).strip()
    contact = normalize_phone_or_contact(clean_tail)
    name = PHONE_TO_PERSONA[contact][1] if contact in PHONE_TO_PERSONA else ""
    return name, contact


def _booking_fields(text: str, fallback_persona: str | None = None) -> tuple[str, str, str, str, str]:
    if LABEL.match(text):
        parts = LABEL.split(text)
        fields: dict[str, str] = {}
        for label, value in zip(parts[1::2], parts[2::2]):
            if label in ("日期", "時間", "人數"):
                key = label
            elif re.fullmatch(NAME_LABEL, label):
                key = "姓名"
            else:
                key = "聯絡方式"
            if key in fields:
                raise ReservationFormatError(f"「{key}」請只填一次。")
            fields[key] = value.strip(" \t\r\n,;、，")
        missing = [name for name in FIELD_NAMES if not fields.get(name)]
        if missing:
            raise ReservationFormatError(f"還缺少{'、'.join(missing)}。")
        contact = normalize_phone_or_contact(fields["聯絡方式"])
        name = fields.get("姓名", "").strip()
        if not name and contact in PHONE_TO_PERSONA:
            name = PHONE_TO_PERSONA[contact][1]
        return fields["日期"], fields["時間"], fields["人數"], name, contact

    for pattern in COMPACT_PATTERNS:
        compact = pattern.fullmatch(text)
        if compact:
            name, contact = _extract_name_and_contact(compact.group("tail"), fallback_persona)
            return compact.group("day"), compact.group("clock"), compact.group("people"), name, contact

    positional = POSITIONAL_SIMPLE.fullmatch(text)
    if positional:
        name, contact = _extract_name_and_contact(positional.group("tail") or "", fallback_persona)
        return positional.group("day"), positional.group("clock"), positional.group("people"), name, contact

    raise ReservationFormatError("訂位資料不完整或格式有誤。")


def parse_reservation(message: str, *, today: date | None = None) -> ReservationRequest:
    normalized = unicodedata.normalize("NFKC", message).strip(" \t\r\n,;、，")
    fallback_persona = None
    persona_prefix = PERSONA_PREFIX.match(normalized)
    if persona_prefix:
        fallback_persona = persona_prefix.group(1).upper()
        normalized = normalized[persona_prefix.end() :].strip(" \t\r\n,;、，")
    text = BOOKING_PREFIX.sub("", normalized, count=1).strip(" \t\r\n,;、，")
    date_text, time_text, people_text, name, contact = _booking_fields(text, fallback_persona)
    base_date = today if today is not None else datetime.now(TAIPEI_TIME).date()
    day = _reservation_date(date_text, base_date)
    clock = _reservation_time(time_text)
    party = re.fullmatch(rf"{PEOPLE_PREFIX}({NUMBER})(?:\s*{PEOPLE_UNIT})?", people_text.strip())
    people = _number(party[1]) if party else 0
    if people <= 0:
        raise ReservationFormatError("人數請填大於 0 的整數。")
    return ReservationRequest(datetime.combine(day, clock, TAIPEI_TIME), people, contact, name)


def _parse_simulated_datetime(text: str, base_now: datetime) -> datetime:
    cleaned = unicodedata.normalize("NFKC", text).strip()
    parts = cleaned.split()
    if len(parts) == 1:
        clock = _reservation_time(parts[0])
        return datetime.combine(base_now.date(), clock, TAIPEI_TIME)
    if len(parts) == 2:
        day = _reservation_date(parts[0], base_now.date())
        clock = _reservation_time(parts[1])
        return datetime.combine(day, clock, TAIPEI_TIME)
    raise ReservationFormatError("時間格式錯誤，請輸入例如「設定時間 2026-12-24 11:00」或「設定時間 12/24 17:30」。")


def _table_size_for_party(people: int) -> int:
    return 2 if people <= 2 else 4


def _assign_single_table(people: int, occupied: set[int]) -> tuple[int, tuple[tuple[int, int], ...]] | None:
    """Strict table assignment for 1–4 guests: 1–2 -> 2-seat table, 3–4 -> 4-seat table."""
    size = _table_size_for_party(people)
    for table_id in TABLES[size]:
        if table_id not in occupied:
            return size, ((table_id, people),)
    return None


def _assign_split_tables(split: tuple[int, ...], occupied: set[int]) -> tuple[tuple[int, int], ...]:
    small = [table for table in TABLES[2] if table not in occupied]
    large = [table for table in TABLES[4] if table not in occupied]
    small_needed = sum(group <= 2 for group in split)
    large_needed = sum(group > 2 for group in split)
    if large_needed > len(large) or small_needed > len(small) + (len(large) - large_needed):
        return ()
    large_tables = iter(large[:large_needed])
    small_tables = iter(small + large[large_needed:])
    return tuple((next(large_tables if group > 2 else small_tables), group) for group in split)


def _split_options(people: int, occupied: set[int]) -> tuple[tuple[int, ...], ...]:
    free_count = sum(len(tables) for tables in TABLES.values()) - len(occupied)
    options = [
        split
        for count in range((people + 3) // 4, min(free_count, people) + 1)
        for split in combinations_with_replacement((1, 2, 3, 4), count)
        if sum(split) == people and _assign_split_tables(split, occupied)
    ]
    options.sort(key=lambda split: (split.count(1), len(split), split.count(3), split))
    return tuple(options[:MAX_SPLIT_OPTIONS])


def _is_line_user(customer_id: str) -> bool:
    return bool(customer_id) and customer_id.startswith("U") and not customer_id.startswith("manual:")


class ReservationBook:
    """Restaurant Reservation Engine backed by explicit in-memory Data Structures + SQLite persistence.

    In-memory structures (rebuilt from SQLite on startup via _rebuild_in_memory_structures):
      - self.waitlist_queues : WaitlistQueueManager (Feature ①, collections.deque per (slot, table_size))
      - self.reminder_heap   : ReminderMinHeap      (Feature ②, heapq Min-Heap by remind_at)
      - self.index           : BookingHashIndex     (Features ③ & ④, dict Hash Tables by ID & phone)
      - self.hold_heap       : HoldExpiryMinHeap    (Bonus feature, heapq Min-Heap by hold expires_at)
    """

    def __init__(
        self,
        path: Path,
        duration_minutes: int = DEFAULT_DURATION_MINUTES,
        *,
        push_callback: Callable[[NotificationEvent], None] | None = None,
    ):
        if not 1 <= duration_minutes <= 180:
            raise ValueError("用餐時間必須介於 1 到 180 分鐘。")
        self.path = path
        self.duration_minutes = duration_minutes
        self.duration = timedelta(minutes=duration_minutes)
        self.push_callback = push_callback
        self._lock = threading.RLock()

        # Core explicit data structures required by the assignment
        self.waitlist_queues = WaitlistQueueManager()
        self.reminder_heap = ReminderMinHeap()
        self.hold_heap = HoldExpiryMinHeap()
        self.index = BookingHashIndex()
        self._simulated_now: datetime | None = None

        path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._rebuild_in_memory_structures()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def _init_schema(self) -> None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing_cols = {row[1] for row in db.execute("PRAGMA table_info(reservations)")}
            if existing_cols and "customer_name" not in existing_cols:
                # Migrate legacy 11/27 schema seamlessly
                db.execute("ALTER TABLE reservations ADD COLUMN customer_name TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE reservations ADD COLUMN reminder_sent INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE reservations ADD COLUMN reminder_version INTEGER NOT NULL DEFAULT 1")
                db.execute("ALTER TABLE reservations ADD COLUMN created_at TEXT")
                db.execute("DROP INDEX IF EXISTS reservations_active_unique")

            db.execute(
                """CREATE TABLE IF NOT EXISTS reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    customer_id TEXT NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    people INTEGER NOT NULL CHECK (people BETWEEN 1 AND 36),
                    contact TEXT NOT NULL,
                    offer_id TEXT UNIQUE,
                    cancelled_at TEXT,
                    reminder_sent INTEGER NOT NULL DEFAULT 0,
                    reminder_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT,
                    CHECK (ends_at > starts_at)
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS reservations_start_idx ON reservations (starts_at)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS reservation_tables (
                    reservation_id INTEGER NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
                    table_id INTEGER NOT NULL CHECK (table_id BETWEEN 1 AND 12),
                    people INTEGER NOT NULL CHECK (people BETWEEN 1 AND 4),
                    CHECK (people <= 2 OR table_id >= 7),
                    PRIMARY KEY (reservation_id, table_id)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS pending_splits (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    people INTEGER NOT NULL,
                    contact TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    options TEXT NOT NULL,
                    UNIQUE (customer_id, starts_at, people, contact)
                )"""
            )
            split_cols = {row[1] for row in db.execute("PRAGMA table_info(pending_splits)")}
            if split_cols and "customer_name" not in split_cols:
                db.execute("ALTER TABLE pending_splits ADD COLUMN customer_name TEXT NOT NULL DEFAULT ''")

            db.execute(
                """CREATE TABLE IF NOT EXISTS reschedule_events (
                    event_id TEXT PRIMARY KEY,
                    reservation_id INTEGER NOT NULL REFERENCES reservations(id)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS waitlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    waitlist_id TEXT NOT NULL UNIQUE,
                    customer_id TEXT NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL,
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    people INTEGER NOT NULL CHECK (people BETWEEN 1 AND 4),
                    table_size INTEGER NOT NULL CHECK (table_size IN (2, 4)),
                    status TEXT NOT NULL DEFAULT 'waiting',
                    created_at TEXT NOT NULL,
                    promoted_reservation_id TEXT
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS waitlist_holds (
                    waitlist_id TEXT PRIMARY KEY REFERENCES waitlist(waitlist_id) ON DELETE CASCADE,
                    customer_id TEXT NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL,
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    people INTEGER NOT NULL,
                    table_size INTEGER NOT NULL CHECK (table_size IN (2, 4)),
                    table_id INTEGER NOT NULL CHECK (table_id BETWEEN 1 AND 12),
                    offered_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    version INTEGER NOT NULL DEFAULT 1
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS pending_duplicates (
                    customer_id TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL,
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    people INTEGER NOT NULL,
                    table_size INTEGER NOT NULL,
                    conflict_summary TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS pending_waitlist_offers (
                    customer_id TEXT PRIMARY KEY,
                    customer_name TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL,
                    starts_at TEXT NOT NULL,
                    ends_at TEXT NOT NULL,
                    people INTEGER NOT NULL,
                    table_size INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    customer_id TEXT NOT NULL,
                    recipient_name TEXT NOT NULL DEFAULT '',
                    recipient_phone TEXT NOT NULL DEFAULT '',
                    reference TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS system_state (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )"""
            )

    def _rebuild_in_memory_structures(self) -> None:
        """Rebuild Queue (deque), Min-Heaps (heapq), and Hash Tables (dict) from SQLite on startup."""
        with self._lock:
            self.waitlist_queues.clear()
            self.reminder_heap.clear()
            self.hold_heap.clear()
            self.index.clear()

            with closing(self._connect()) as db:
                # 0. Restore simulated time if previously set
                sim_row = db.execute("SELECT value FROM system_state WHERE key = 'simulated_now'").fetchone()
                self._simulated_now = (
                    datetime.fromisoformat(sim_row[0]).astimezone(TAIPEI_TIME)
                    if sim_row and sim_row[0]
                    else None
                )

                # 1. Rebuild Reservations Hash Tables + Reminder Min-Heap
                table_map: dict[int, list[tuple[int, int]]] = {}
                for res_id, table_id, group_people in db.execute(
                    "SELECT reservation_id, table_id, people FROM reservation_tables ORDER BY reservation_id, table_id"
                ):
                    table_map.setdefault(res_id, []).append((table_id, group_people))

                for row in db.execute(
                    """SELECT id, event_id, customer_id, customer_name, starts_at, ends_at,
                              people, contact, offer_id, cancelled_at, reminder_sent, reminder_version, created_at
                       FROM reservations ORDER BY id"""
                ):
                    (
                        booking_id, event_id, customer_id, customer_name, starts_at, ends_at,
                        people, contact, offer_id, cancelled_at, reminder_sent, reminder_version, created_at,
                    ) = row
                    start_dt = datetime.fromisoformat(starts_at).astimezone(TAIPEI_TIME)
                    end_dt = datetime.fromisoformat(ends_at).astimezone(TAIPEI_TIME)
                    groups = tuple(table_map.get(booking_id, ()))
                    table_ids = tuple(t for t, _ in groups)
                    table_size = (
                        2 if table_ids and all(t in TABLES[2] for t in table_ids) else (
                            4 if table_ids and all(t in TABLES[4] for t in table_ids) else _table_size_for_party(people)
                        )
                    )
                    ref = f"R{booking_id:04d}"
                    record = ReservationRecord(
                        booking_id=booking_id,
                        reference=ref,
                        customer_id=customer_id,
                        name=customer_name or (PHONE_TO_PERSONA[contact][1] if contact in PHONE_TO_PERSONA else ""),
                        phone=contact,
                        starts_at=start_dt,
                        ends_at=end_dt,
                        people=people,
                        table_size=table_size,
                        table_ids=table_ids,
                        status="cancelled" if cancelled_at else "confirmed",
                        reminder_sent=bool(reminder_sent),
                        reminder_version=reminder_version or 1,
                        created_at=datetime.fromisoformat(created_at).astimezone(TAIPEI_TIME) if created_at else start_dt,
                        cancelled_at=datetime.fromisoformat(cancelled_at).astimezone(TAIPEI_TIME) if cancelled_at else None,
                        event_id=event_id,
                        offer_id=offer_id,
                        table_groups=groups,
                    )
                    self.index.index_reservation(record)
                    if record.status == "confirmed" and not record.reminder_sent:
                        remind_at = record.starts_at - timedelta(minutes=REMINDER_LEAD_MINUTES)
                        self.reminder_heap.push(record.reference, remind_at, record.reminder_version)

                # 2. Rebuild Waitlist Hash Tables + Waitlist Queues (deque) in FIFO order
                for row in db.execute(
                    """SELECT id, waitlist_id, customer_id, customer_name, phone, starts_at, ends_at,
                              people, table_size, status, created_at, promoted_reservation_id
                       FROM waitlist ORDER BY created_at, id"""
                ):
                    (
                        w_num, wid, customer_id, customer_name, phone, starts_at, ends_at,
                        people, table_size, status, created_at, promoted_res_id,
                    ) = row
                    entry = WaitlistEntry(
                        waitlist_num=w_num,
                        waitlist_id=wid,
                        customer_id=customer_id,
                        name=customer_name,
                        phone=phone,
                        starts_at=datetime.fromisoformat(starts_at).astimezone(TAIPEI_TIME),
                        ends_at=datetime.fromisoformat(ends_at).astimezone(TAIPEI_TIME),
                        people=people,
                        table_size=table_size,
                        status=status,
                        created_at=datetime.fromisoformat(created_at).astimezone(TAIPEI_TIME),
                        promoted_reservation_id=promoted_res_id,
                    )
                    self.index.index_waitlist(entry)
                    if entry.status == "waiting":
                        self.waitlist_queues.enqueue(
                            entry.slot_key, entry.table_size, entry.waitlist_id, self._is_waitlist_waiting
                        )

                # 3. Rebuild Bonus Active Holds + Hold Expiry Min-Heap
                for row in db.execute(
                    """SELECT waitlist_id, customer_id, customer_name, phone, starts_at, ends_at,
                              people, table_size, table_id, offered_at, expires_at, status, version
                       FROM waitlist_holds WHERE status = 'active'"""
                ):
                    (
                        wid, customer_id, customer_name, phone, starts_at, ends_at,
                        people, table_size, table_id, offered_at, expires_at, status, version,
                    ) = row
                    hold = WaitlistHold(
                        waitlist_id=wid,
                        customer_id=customer_id,
                        name=customer_name,
                        phone=phone,
                        starts_at=datetime.fromisoformat(starts_at).astimezone(TAIPEI_TIME),
                        ends_at=datetime.fromisoformat(ends_at).astimezone(TAIPEI_TIME),
                        people=people,
                        table_size=table_size,
                        table_id=table_id,
                        offered_at=datetime.fromisoformat(offered_at).astimezone(TAIPEI_TIME),
                        expires_at=datetime.fromisoformat(expires_at).astimezone(TAIPEI_TIME),
                        status=status,
                        version=version,
                    )
                    self.index.active_holds_by_wid[wid] = hold
                    self.hold_heap.push(wid, hold.expires_at, hold.version)

                # 4. Rebuild Pending Duplicate Confirmations & Pending Waitlist Offers
                for row in db.execute(
                    """SELECT customer_id, customer_name, phone, starts_at, ends_at, people,
                              table_size, conflict_summary, created_at, expires_at
                       FROM pending_duplicates"""
                ):
                    cid, cname, phone, starts_at, ends_at, people, tsize, summary, created_at, expires_at = row
                    self.index.pending_duplicates[cid] = PendingDuplicateBooking(
                        customer_id=cid,
                        name=cname,
                        phone=phone,
                        starts_at=datetime.fromisoformat(starts_at).astimezone(TAIPEI_TIME),
                        ends_at=datetime.fromisoformat(ends_at).astimezone(TAIPEI_TIME),
                        people=people,
                        table_size=tsize,
                        conflict_summary=summary,
                        created_at=datetime.fromisoformat(created_at).astimezone(TAIPEI_TIME),
                        expires_at=datetime.fromisoformat(expires_at).astimezone(TAIPEI_TIME),
                    )

                for row in db.execute(
                    """SELECT customer_id, customer_name, phone, starts_at, ends_at, people,
                              table_size, created_at, expires_at
                       FROM pending_waitlist_offers"""
                ):
                    cid, cname, phone, starts_at, ends_at, people, tsize, created_at, expires_at = row
                    self.index.pending_waitlist_offers[cid] = PendingWaitlistOffer(
                        customer_id=cid,
                        name=cname,
                        phone=phone,
                        starts_at=datetime.fromisoformat(starts_at).astimezone(TAIPEI_TIME),
                        ends_at=datetime.fromisoformat(ends_at).astimezone(TAIPEI_TIME),
                        people=people,
                        table_size=tsize,
                        created_at=datetime.fromisoformat(created_at).astimezone(TAIPEI_TIME),
                        expires_at=datetime.fromisoformat(expires_at).astimezone(TAIPEI_TIME),
                    )

    # ------------------------------------------------------------------
    # Clock & Tick (Simulated Time + Min-Heap processing)
    # ------------------------------------------------------------------

    def current_time(self, now: datetime | None = None) -> datetime:
        if now is not None:
            return now.astimezone(TAIPEI_TIME)
        if self._simulated_now is not None:
            return self._simulated_now
        return datetime.now(TAIPEI_TIME)

    @property
    def is_simulated_time(self) -> bool:
        return self._simulated_now is not None

    def set_simulated_time(self, dt: datetime) -> dict:
        """Set simulated clock (Feature ② & Bonus B2) and immediately process due heaps."""
        target = dt.astimezone(TAIPEI_TIME).replace(second=0, microsecond=0)
        with self._lock:
            self._simulated_now = target
            with closing(self._connect()) as db, db:
                db.execute(
                    "INSERT INTO system_state (key, value) VALUES ('simulated_now', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (target.isoformat(timespec="minutes"),),
                )
            events = self._tick_locked(target)
        self._dispatch_notifications(events)
        return {
            "current_time": target.strftime("%Y-%m-%d %H:%M"),
            "is_simulated": True,
            "triggered_events": [self._notification_dict(ev) for ev in events],
        }

    def reset_simulated_time(self) -> dict:
        """Clear simulated clock and return to real Taipei wall-clock time."""
        with self._lock:
            self._simulated_now = None
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM system_state WHERE key = 'simulated_now'")
            now = self.current_time()
            events = self._tick_locked(now)
        self._dispatch_notifications(events)
        return {
            "current_time": now.strftime("%Y-%m-%d %H:%M"),
            "is_simulated": False,
            "triggered_events": [self._notification_dict(ev) for ev in events],
        }

    def tick(self, now: datetime | None = None) -> list[NotificationEvent]:
        """Process all expired holds and due meal reminders up to `now`."""
        with self._lock:
            events = self._tick_locked(self.current_time(now))
        self._dispatch_notifications(events)
        return events

    def _tick_locked(self, now: datetime) -> list[NotificationEvent]:
        events: list[NotificationEvent] = []
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # Cleanup expired user prompts
            expired_dups = [cid for cid, item in self.index.pending_duplicates.items() if item.expires_at <= now]
            for cid in expired_dups:
                self.index.pending_duplicates.pop(cid, None)
                db.execute("DELETE FROM pending_duplicates WHERE customer_id = ?", (cid,))
            expired_offers = [cid for cid, item in self.index.pending_waitlist_offers.items() if item.expires_at <= now]
            for cid in expired_offers:
                self.index.pending_waitlist_offers.pop(cid, None)
                db.execute("DELETE FROM pending_waitlist_offers WHERE customer_id = ?", (cid,))

            # 1. Process Bonus Hold Expirations via HoldExpiryMinHeap (O(k log h))
            events.extend(self._process_expired_holds_db(db, now))

            # 2. Process Meal Reminders via ReminderMinHeap (O(k log n))
            events.extend(self._process_due_reminders_db(db, now))
        return events

    def _process_expired_holds_db(self, db: sqlite3.Connection, now: datetime) -> list[NotificationEvent]:
        events: list[NotificationEvent] = []
        for wid, version in self.hold_heap.pop_expired(now):
            hold = self.index.active_holds_by_wid.get(wid)
            if hold is None or hold.status != "active" or hold.version != version:
                continue  # Lazy deletion: already confirmed, declined, or superseded

            hold.status = "expired"
            self.index.active_holds_by_wid.pop(wid, None)
            db.execute("UPDATE waitlist_holds SET status = 'expired' WHERE waitlist_id = ?", (wid,))

            entry = self.index.get_waitlist(wid)
            if entry and entry.status == "offered":
                entry.status = "expired"
                db.execute("UPDATE waitlist SET status = 'expired' WHERE waitlist_id = ?", (wid,))

            person = display_person(hold.name, hold.phone)
            timeout_msg = (
                f"【候補保留逾時通知】\n"
                f"{person}您好，您在 {hold.starts_at:%m/%d %H:%M} 的 {hold.table_size} 人桌保留"
                f"（候補編號 {wid}）已於 {hold.expires_at:%H:%M} 逾時，保留已取消。"
            )
            events.append(
                self._record_notification_db(
                    db,
                    kind="hold_timeout",
                    customer_id=hold.customer_id,
                    recipient_name=hold.name,
                    recipient_phone=hold.phone,
                    reference=wid,
                    message=timeout_msg,
                    now=now,
                )
            )
            # Advance waitlist queue for this freed table (or release table if queue empty!)
            next_event = self._offer_freed_table_db(
                db, hold.starts_at, hold.ends_at, hold.table_size, hold.table_id, now
            )
            if next_event:
                events.append(next_event)
        return events

    def _process_due_reminders_db(self, db: sqlite3.Connection, now: datetime) -> list[NotificationEvent]:
        events: list[NotificationEvent] = []
        for ref, version in self.reminder_heap.pop_due(now):
            record = self.index.get_reservation(ref)
            if record is None:
                continue
            # Lazy invalidation check in O(1): skip cancelled, already sent, or outdated version!
            if record.status != "confirmed" or record.reminder_sent or record.reminder_version != version:
                continue
            # Don't send a reminder if the reservation has already ended
            if record.ends_at <= now:
                record.reminder_sent = True
                db.execute("UPDATE reservations SET reminder_sent = 1 WHERE id = ?", (record.booking_id,))
                continue

            record.reminder_sent = True
            db.execute("UPDATE reservations SET reminder_sent = 1 WHERE id = ?", (record.booking_id,))
            person = display_person(record.name, record.phone)
            table_desc = f"{record.table_size} 人桌（" + "、".join(f"#{t}" for t in record.table_ids) + "）"
            msg = (
                f"【用餐提醒】\n"
                f"{person}您好，提醒您預約的用餐時間將在一小時內開始：\n"
                f"訂位編號：{record.reference}\n"
                f"時間：{record.starts_at:%Y-%m-%d %H:%M}–{record.ends_at:%H:%M}\n"
                f"人數：{record.people} 位｜{table_desc}\n"
                f"電話：{format_phone(record.phone)}"
            )
            events.append(
                self._record_notification_db(
                    db,
                    kind="reminder",
                    customer_id=record.customer_id,
                    recipient_name=record.name,
                    recipient_phone=record.phone,
                    reference=record.reference,
                    message=msg,
                    now=now,
                )
            )
        return events

    def _record_notification_db(
        self,
        db: sqlite3.Connection,
        *,
        kind: str,
        customer_id: str,
        recipient_name: str,
        recipient_phone: str,
        reference: str,
        message: str,
        now: datetime,
        quick_replies: tuple[tuple[str, str], ...] = (),
    ) -> NotificationEvent:
        channel = "line_push" if _is_line_user(customer_id) else "dashboard_log"
        created_iso = now.isoformat(timespec="seconds")
        notif_id = db.execute(
            """INSERT INTO notifications
               (kind, customer_id, recipient_name, recipient_phone, reference, message, channel, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (kind, customer_id, recipient_name, recipient_phone, reference, message, channel, created_iso),
        ).lastrowid
        return NotificationEvent(
            id=int(notif_id),
            kind=kind,
            customer_id=customer_id,
            recipient_name=recipient_name,
            recipient_phone=recipient_phone,
            reference=reference,
            message=message,
            channel=channel,
            created_at=now.strftime("%Y-%m-%d %H:%M"),
            quick_replies=quick_replies,
        )

    def _dispatch_notifications(self, events: list[NotificationEvent]) -> None:
        if not self.push_callback:
            return
        for event in events:
            if event.channel == "line_push":
                self.push_callback(event)

    @staticmethod
    def _notification_dict(event: NotificationEvent) -> dict:
        return {
            "id": event.id,
            "kind": event.kind,
            "reference": event.reference,
            "recipient": display_person(event.recipient_name, event.recipient_phone),
            "phone": format_phone(event.recipient_phone),
            "channel": event.channel,
            "time": event.created_at,
            "message": event.message,
        }

    # ------------------------------------------------------------------
    # In-Memory Table Occupancy & Helpers
    # ------------------------------------------------------------------

    def _is_waitlist_waiting(self, waitlist_id: str) -> bool:
        entry = self.index.get_waitlist(waitlist_id)
        return entry is not None and entry.status == "waiting"

    def _occupied_tables(
        self, starts_at: datetime, ends_at: datetime, *, exclude_booking_id: int | None = None,
    ) -> set[int]:
        """Compute occupied physical table IDs from in-memory reservations + active bonus holds."""
        occupied: set[int] = set()
        for record in self.index.reservations_by_id.values():
            if record.status != "confirmed":
                continue
            if exclude_booking_id is not None and record.booking_id == exclude_booking_id:
                continue
            if record.starts_at < ends_at and record.ends_at > starts_at:
                occupied.update(record.table_ids)

        for hold in self.index.active_holds_by_wid.values():
            if hold.status != "active":
                continue
            if hold.starts_at < ends_at and hold.ends_at > starts_at:
                occupied.add(hold.table_id)
        return occupied

    def _slot_error(self, start: datetime, now: datetime, *, allow_current: bool = False) -> str | None:
        if start < now.replace(second=0, microsecond=0) or (not allow_current and start <= now):
            return "這個訂位時間已過，請重新傳送未來的日期、時間、人數與聯絡方式。"
        start_clock = start.time()
        latest_seatings = [(datetime.combine(start.date(), closes) - self.duration).time() for _, closes in OPEN_PERIODS]
        if not any(opens <= start_clock <= latest for (opens, _), latest in zip(OPEN_PERIODS, latest_seatings)):
            return (
                f"抱歉，{start:%H:%M} 不在營業時間內。\n"
                f"營業時間為 11:30–14:30、17:00–20:00（用餐 {self.duration_minutes} 分鐘，"
                f"午餐最晚可訂 {latest_seatings[0]:%H:%M}，晚餐最晚可訂 {latest_seatings[1]:%H:%M}）。"
            )
        return None

    def _save_confirmed_booking_db(
        self,
        db: sqlite3.Connection,
        *,
        customer_id: str,
        event_id: str,
        name: str,
        phone: str,
        start: datetime,
        people: int,
        assignments: tuple[tuple[int, int], ...],
        now: datetime,
        offer_id: str | None = None,
    ) -> ReservationRecord:
        end = start + self.duration
        starts_iso = start.isoformat(timespec="minutes")
        ends_iso = end.isoformat(timespec="minutes")
        created_iso = now.isoformat(timespec="seconds")
        clean_name = name or (PHONE_TO_PERSONA[phone][1] if phone in PHONE_TO_PERSONA else "")

        booking_id = int(
            db.execute(
                """INSERT INTO reservations
                   (event_id, customer_id, customer_name, starts_at, ends_at, people, contact, offer_id, reminder_sent, reminder_version, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?)""",
                (event_id, customer_id, clean_name, starts_iso, ends_iso, people, phone, offer_id, created_iso),
            ).lastrowid
        )
        db.executemany(
            "INSERT INTO reservation_tables (reservation_id, table_id, people) VALUES (?, ?, ?)",
            ((booking_id, table_id, group) for table_id, group in assignments),
        )
        table_ids = tuple(table_id for table_id, _ in assignments)
        table_size = (
            2 if all(t in TABLES[2] for t in table_ids) else (
                4 if all(t in TABLES[4] for t in table_ids) else _table_size_for_party(people)
            )
        )
        ref = f"R{booking_id:04d}"
        record = ReservationRecord(
            booking_id=booking_id,
            reference=ref,
            customer_id=customer_id,
            name=clean_name,
            phone=phone,
            starts_at=start,
            ends_at=end,
            people=people,
            table_size=table_size,
            table_ids=table_ids,
            status="confirmed",
            reminder_sent=False,
            reminder_version=1,
            created_at=now,
            event_id=event_id,
            offer_id=offer_id,
            table_groups=assignments,
        )
        # Update Hash Tables (O(1)) + Reminder Min-Heap (O(log n))
        self.index.index_reservation(record)
        remind_at = start - timedelta(minutes=REMINDER_LEAD_MINUTES)
        self.reminder_heap.push(record.reference, remind_at, record.reminder_version)
        return record

    @staticmethod
    def _format_booking_confirmation(record: ReservationRecord, *, title: str = "訂位成功！") -> str:
        remind_at = record.starts_at - timedelta(minutes=REMINDER_LEAD_MINUTES)
        if len(record.table_ids) == 1:
            table_line = f"{record.table_size} 人桌（桌號 #{record.table_ids[0]}）"
        else:
            split_desc = "＋".join(str(group) for _, group in record.table_groups)
            table_line = f"拆桌 {split_desc}（桌號 " + "、".join(f"#{t}" for t in record.table_ids) + "）"
        return (
            f"{title}\n"
            f"訂位編號：{record.reference}\n"
            f"姓名：{display_person(record.name, record.phone)}\n"
            f"電話：{format_phone(record.phone) or '未提供'}\n"
            f"日期：{record.starts_at:%Y-%m-%d}\n"
            f"時間：{record.starts_at:%H:%M}–{record.ends_at:%H:%M}\n"
            f"人數：{record.people} 位\n"
            f"桌位：{table_line}\n"
            f"用餐提醒：{remind_at:%Y-%m-%d %H:%M}（用餐前 60 分鐘）"
        )

    def _offer_freed_table_db(
        self,
        db: sqlite3.Connection,
        slot_start: datetime,
        slot_end: datetime,
        table_size: int,
        freed_table_id: int,
        now: datetime,
    ) -> NotificationEvent | None:
        """Bonus feature: pop front of waitlist queue (deque.popleft O(1)) and create 10-min hold."""
        exact_slot_key = slot_start.isoformat(timespec="minutes")
        candidate_slots = [exact_slot_key]
        for other_slot in self.waitlist_queues.matching_slots(table_size):
            if other_slot == exact_slot_key:
                continue
            other_dt = datetime.fromisoformat(other_slot).astimezone(TAIPEI_TIME)
            if other_dt.date() == slot_start.date() and other_dt < slot_end and (other_dt + self.duration) > slot_start:
                candidate_slots.append(other_slot)

        for slot_key in candidate_slots:
            target_start = datetime.fromisoformat(slot_key).astimezone(TAIPEI_TIME)
            target_end = target_start + self.duration
            # Verify the freed table is actually available for this waitlist slot
            if freed_table_id in self._occupied_tables(target_start, target_end):
                continue
            wid = self.waitlist_queues.dequeue(slot_key, table_size, self._is_waitlist_waiting)
            if wid is None:
                continue
            entry = self.index.get_waitlist(wid)
            if entry is None:
                continue

            expires_at = now + timedelta(minutes=HOLD_CONFIRM_MINUTES)
            entry.status = "offered"
            db.execute("UPDATE waitlist SET status = 'offered' WHERE waitlist_id = ?", (wid,))

            hold = WaitlistHold(
                waitlist_id=wid,
                customer_id=entry.customer_id,
                name=entry.name,
                phone=entry.phone,
                starts_at=entry.starts_at,
                ends_at=entry.ends_at,
                people=entry.people,
                table_size=table_size,
                table_id=freed_table_id,
                offered_at=now,
                expires_at=expires_at,
                status="active",
                version=1,
            )
            self.index.active_holds_by_wid[wid] = hold
            self.hold_heap.push(wid, expires_at, hold.version)
            db.execute(
                """INSERT INTO waitlist_holds
                   (waitlist_id, customer_id, customer_name, phone, starts_at, ends_at,
                    people, table_size, table_id, offered_at, expires_at, status, version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1)
                   ON CONFLICT(waitlist_id) DO UPDATE SET
                       table_id = excluded.table_id, offered_at = excluded.offered_at,
                       expires_at = excluded.expires_at, status = 'active', version = waitlist_holds.version + 1""",
                (
                    wid, entry.customer_id, entry.name, entry.phone,
                    entry.starts_at.isoformat(timespec="minutes"), entry.ends_at.isoformat(timespec="minutes"),
                    entry.people, table_size, freed_table_id,
                    now.isoformat(timespec="seconds"), expires_at.isoformat(timespec="seconds"),
                ),
            )
            person = display_person(entry.name, entry.phone)
            msg = (
                f"【候補空位保留通知】\n"
                f"{person}您好，{entry.starts_at:%m/%d %H:%M} 有空位了！\n"
                f"已為你保留 {table_size} 人桌（桌號 #{freed_table_id}，候補編號 {wid}），"
                f"請在 {HOLD_CONFIRM_MINUTES} 分鐘內（{expires_at:%H:%M} 前）回覆「確認」，逾時將讓給下一位。\n"
                f"若不需要可回覆「放棄」。"
            )
            return self._record_notification_db(
                db,
                kind="hold_offer",
                customer_id=entry.customer_id,
                recipient_name=entry.name,
                recipient_phone=entry.phone,
                reference=wid,
                message=msg,
                now=now,
                quick_replies=(("確認訂位", f"確認 {wid}"), ("放棄保留", f"放棄 {wid}")),
            )
        return None

    # ------------------------------------------------------------------
    # Public LINE Message Entry Point
    # ------------------------------------------------------------------

    def reply(
        self,
        customer_id: str,
        event_id: str,
        message: str,
        *,
        sent_on: date | None = None,
        now: datetime | None = None,
    ) -> str | SplitOffer | PromptReply:
        current = self.current_time(now)
        # Always advance expired holds & due reminders first
        self.tick(current)

        text = unicodedata.normalize("NFKC", message).strip()
        if not text or text in ("訂位", "我要訂位"):
            return booking_instructions()

        # 1. Simulated Time commands (Feature ② & B2)
        if text in ("目前時間", "系統時間"):
            mode = "模擬時間" if self.is_simulated_time else "真實時間"
            return f"目前系統時間（{mode}）：{current:%Y-%m-%d %H:%M}"
        if text in ("重設時間", "重置時間", "恢復真實時間"):
            result = self.reset_simulated_time()
            return f"已恢復真實時間：{result['current_time']}"
        sim_match = SIM_TIME_COMMAND.fullmatch(text)
        if sim_match:
            try:
                target = _parse_simulated_datetime(sim_match.group(1), current)
            except ReservationFormatError as exc:
                return str(exc)
            result = self.set_simulated_time(target)
            triggered = result["triggered_events"]
            lines = [f"已設定模擬時間為：{result['current_time']}"]
            if not triggered:
                lines.append("目前沒有到期的用餐提醒或逾時保留。")
            else:
                lines.append(f"已觸發 {len(triggered)} 則通知：")
                for ev in triggered:
                    kind_label = {
                        "reminder": "用餐提醒",
                        "hold_offer": "候補保留",
                        "hold_timeout": "保留逾時",
                        "hold_declined": "放棄保留",
                    }.get(ev["kind"], ev["kind"])
                    lines.append(f"• [{kind_label}] {ev['reference']} {ev['recipient']}（{ev['phone']}）")
            return "\n".join(lines)

        # 2. Waitlist acceptance ('候補')
        if text in ("候補", "登記候補", "要候補"):
            return self.accept_waitlist_offer(customer_id, now=current)

        # 3. Confirmation ('確認' / '確認 W001') -> Duplicate (④) or Waitlist Hold (Bonus)
        confirm_match = CONFIRM_HOLD_COMMAND.fullmatch(text)
        if confirm_match:
            explicit_wid = f"W{int(confirm_match.group(2)):03d}" if confirm_match.group(2) else None
            return self._handle_confirm(customer_id, event_id, explicit_wid, now=current)

        # 4. Decline Hold ('放棄' / '放棄 W001')
        decline_match = DECLINE_HOLD_COMMAND.fullmatch(text)
        if decline_match:
            explicit_wid = f"W{int(decline_match.group(2)):03d}" if decline_match.group(2) else None
            return self.decline_waitlist_hold(customer_id=customer_id, waitlist_id=explicit_wid, now=current)

        # 5. Bare '取消' when responding to duplicate / waitlist prompt
        if text == "取消":
            cancelled_prompt = self._cancel_pending_prompt(customer_id)
            if cancelled_prompt is not None:
                return cancelled_prompt
            return "請輸入要取消的訂位編號或候補編號，例如「取消 R0001」或「取消候補 W001」。"

        # 6. Query commands (Feature ③ Hash Table)
        query_match = QUERY_COMMAND.fullmatch(text)
        if query_match:
            return self.query(query_match.group(1).strip())

        # 7. Cancel specific booking or waitlist
        cancel_wl = CANCEL_WAITLIST_CMD.fullmatch(text)
        if cancel_wl:
            wid = f"W{int(cancel_wl.group(2)):03d}"
            return self.cancel_waitlist(wid)

        cancel_bk = CANCEL_BOOKING_CMD.fullmatch(text)
        if cancel_bk:
            ref = f"R{int(cancel_bk.group(2)):04d}"
            return self.cancel(ref, now=current)

        # 8. Reschedule command
        reschedule = RESCHEDULE_COMMAND.fullmatch(text)
        if reschedule:
            ref = f"R{int(reschedule.group(2)):04d}"
            slot = RESCHEDULE_TIME.fullmatch(reschedule.group(3).strip())
            if slot:
                return self.reschedule(
                    ref, slot["day"], slot["clock"], event_id, sent_on=sent_on, now=current
                )
            return "改期格式範例：改期 R0001 12/24 19:00"

        if text.startswith(("取消", "改期", "更改訂位")):
            return "請輸入完整指令，例如「取消 R0001」、「取消候補 W001」或「改期 R0001 12/24 19:00」。"

        # 9. Standard Booking Request
        try:
            request = parse_reservation(message, today=sent_on or current.date())
        except ReservationFormatError as exc:
            return f"{exc}\n\n{booking_instructions()}"
        return self._reserve(customer_id, event_id, request, current)

    # ------------------------------------------------------------------
    # Core Operations: Reserve, Duplicate Confirm (④), Waitlist (①), Holds (Bonus)
    # ------------------------------------------------------------------

    def _reserve(
        self,
        customer_id: str,
        event_id: str,
        request: ReservationRequest,
        now: datetime,
        *,
        allow_current: bool = False,
        skip_duplicate_check: bool = False,
    ) -> str | SplitOffer | PromptReply:
        if not 1 <= request.people <= MAX_PARTY_SIZE:
            return f"每筆訂位請填 1 至 {MAX_PARTY_SIZE} 位（最多 {MAX_PARTY_SIZE} 位）。"
        error = self._slot_error(request.start, now, allow_current=allow_current)
        if error:
            return error

        end = request.start + self.duration
        with self._lock:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                # Webhook idempotency by event_id
                existing_row = db.execute(
                    "SELECT id FROM reservations WHERE event_id = ?", (event_id,)
                ).fetchone()
                if existing_row:
                    rec = self.index.get_reservation(f"R{existing_row[0]:04d}")
                    if rec:
                        if rec.status == "cancelled":
                            return f"訂位 {rec.reference} 已取消。"
                        return self._format_booking_confirmation(rec, title="這筆訂位已成立")

                # Feature ④: Same-phone same-day overlapping check via Hash Table ONLY (O(1) + O(k))
                if not skip_duplicate_check and request.contact and not customer_id.startswith("manual:"):
                    dup_bookings, dup_waitlists = self.index.find_phone_overlaps(
                        request.contact, request.start, self.duration_minutes
                    )
                    if dup_bookings or dup_waitlists:
                        conflict_lines = []
                        for rec in dup_bookings:
                            conflict_lines.append(
                                f"{rec.starts_at:%H:%M} 的訂位（{rec.reference}，{rec.people} 人）"
                            )
                        for wl in dup_waitlists:
                            state_str = "保留中" if wl.status == "offered" else "候補中"
                            conflict_lines.append(
                                f"{wl.starts_at:%H:%M} 的候補（{wl.waitlist_id}，{wl.people} 人，{state_str}）"
                            )
                        summary = "、".join(conflict_lines)
                        expires_at = now + timedelta(minutes=PENDING_PROMPT_MINUTES)
                        pending = PendingDuplicateBooking(
                            customer_id=customer_id,
                            name=request.name,
                            phone=request.contact,
                            starts_at=request.start,
                            ends_at=end,
                            people=request.people,
                            table_size=_table_size_for_party(request.people),
                            conflict_summary=summary,
                            created_at=now,
                            expires_at=expires_at,
                        )
                        self.index.pending_duplicates[customer_id] = pending
                        db.execute(
                            """INSERT INTO pending_duplicates
                               (customer_id, customer_name, phone, starts_at, ends_at, people,
                                table_size, conflict_summary, created_at, expires_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                               ON CONFLICT(customer_id) DO UPDATE SET
                                   customer_name = excluded.customer_name, phone = excluded.phone,
                                   starts_at = excluded.starts_at, ends_at = excluded.ends_at,
                                   people = excluded.people, table_size = excluded.table_size,
                                   conflict_summary = excluded.conflict_summary,
                                   created_at = excluded.created_at, expires_at = excluded.expires_at""",
                            (
                                customer_id, request.name, request.contact,
                                request.start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"),
                                request.people, pending.table_size, summary,
                                now.isoformat(timespec="seconds"), expires_at.isoformat(timespec="seconds"),
                            ),
                        )
                        prompt_text = (
                            f"這支電話（{format_phone(request.contact)}）在 {request.start:%m/%d} "
                            f"已有 {summary}，和這次 {request.start:%H:%M} 的時間重疊，請問是重複訂位嗎？\n"
                            f"要再訂一筆請回覆「確認」；不需要請回覆「取消」。（回覆前不會佔用桌位）"
                        )
                        return PromptReply(prompt_text, (("確認再訂一筆", "確認"), ("取消本次訂位", "取消")))

                # Table allocation
                occupied = self._occupied_tables(request.start, end)
                if request.people <= 4:
                    assigned = _assign_single_table(request.people, occupied)
                    if assigned is not None:
                        _, assignments = assigned
                        record = self._save_confirmed_booking_db(
                            db,
                            customer_id=customer_id,
                            event_id=event_id,
                            name=request.name,
                            phone=request.contact,
                            start=request.start,
                            people=request.people,
                            assignments=assignments,
                            now=now,
                        )
                        return self._format_booking_confirmation(record)

                    # Full for this table_size -> Feature ① offer waitlist!
                    table_size = _table_size_for_party(request.people)
                    if customer_id.startswith("manual:"):
                        return f"{request.start:%Y-%m-%d %H:%M} 的 {table_size} 人桌已客滿（6/6）。"

                    expires_at = now + timedelta(minutes=PENDING_PROMPT_MINUTES)
                    offer = PendingWaitlistOffer(
                        customer_id=customer_id,
                        name=request.name,
                        phone=request.contact,
                        starts_at=request.start,
                        ends_at=end,
                        people=request.people,
                        table_size=table_size,
                        created_at=now,
                        expires_at=expires_at,
                    )
                    self.index.pending_waitlist_offers[customer_id] = offer
                    db.execute(
                        """INSERT INTO pending_waitlist_offers
                           (customer_id, customer_name, phone, starts_at, ends_at, people,
                            table_size, created_at, expires_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(customer_id) DO UPDATE SET
                               customer_name = excluded.customer_name, phone = excluded.phone,
                               starts_at = excluded.starts_at, ends_at = excluded.ends_at,
                               people = excluded.people, table_size = excluded.table_size,
                               created_at = excluded.created_at, expires_at = excluded.expires_at""",
                        (
                            customer_id, request.name, request.contact,
                            request.start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"),
                            request.people, table_size,
                            now.isoformat(timespec="seconds"), expires_at.isoformat(timespec="seconds"),
                        ),
                    )
                    held_count = sum(
                        1
                        for h in self.index.active_holds_by_wid.values()
                        if h.status == "active"
                        and h.table_size == table_size
                        and h.starts_at < end
                        and h.ends_at > request.start
                    )
                    hold_note = f"（含 {held_count} 桌候補保留中）" if held_count else ""
                    person = display_person(request.name, request.contact)
                    prompt = (
                        f"{request.start:%Y-%m-%d %H:%M} 的 {table_size} 人桌已客滿（6/6{hold_note}），要登記候補嗎？\n"
                        f"姓名：{person}｜電話：{format_phone(request.contact)}｜{request.people} 位\n"
                        f"要登記候補請回覆「候補」，不需要請回覆「取消」。"
                    )
                    return PromptReply(prompt, (("登記候補", "候補"), ("取消", "取消")))

                # 5+ people split-table support (preserved from 11/27)
                if not customer_id:
                    return "拆桌訂位需要辨識您的 LINE 帳號，請使用一對一聊天室重新傳送，或聯絡餐廳。"
                options = _split_options(request.people, occupied)
                if not options:
                    return f"{request.start:%Y-%m-%d %H:%M} 的可用桌位不足，無法安排 {request.people} 位拆桌。"
                offer_id = uuid4().hex
                deadline = now + timedelta(minutes=SPLIT_OFFER_MINUTES)
                expires_at = deadline if allow_current and request.start <= now else min(deadline, request.start)
                db.execute(
                    """INSERT INTO pending_splits
                       (id, event_id, customer_id, customer_name, starts_at, ends_at, people, contact, expires_at, options)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (customer_id, starts_at, people, contact) DO UPDATE SET
                           id = excluded.id, event_id = excluded.event_id, customer_name = excluded.customer_name,
                           ends_at = excluded.ends_at, expires_at = excluded.expires_at, options = excluded.options""",
                    (
                        offer_id, event_id, customer_id, request.name,
                        request.start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes"),
                        request.people, request.contact, expires_at.isoformat(), json.dumps(options),
                    ),
                )
                return SplitOffer(
                    f"{request.start:%Y-%m-%d %H:%M} 的 {request.people} 位訂位需要拆桌。\n"
                    f"請在 {SPLIT_OFFER_MINUTES} 分鐘內選擇每桌人數。點選後才會確認訂位。",
                    offer_id,
                    options,
                )

    def accept_waitlist_offer(self, customer_id: str, *, now: datetime | None = None) -> str:
        """Feature ①: Enqueue user into the (slot, table_size) FIFO deque in O(1)."""
        current = self.current_time(now)
        with self._lock:
            offer = self.index.pending_waitlist_offers.get(customer_id)
            if offer is None:
                return "目前沒有等待登記的候補申請。若時段客滿，請先傳送訂位資訊再回覆「候補」。"
            if offer.expires_at <= current:
                self.index.pending_waitlist_offers.pop(customer_id, None)
                with closing(self._connect()) as db, db:
                    db.execute("DELETE FROM pending_waitlist_offers WHERE customer_id = ?", (customer_id,))
                return "這筆候補詢問已逾時，請重新傳送訂位資訊。"

            clean_name = offer.name or (PHONE_TO_PERSONA[offer.phone][1] if offer.phone in PHONE_TO_PERSONA else "")
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                next_num = (db.execute("SELECT COALESCE(MAX(id), 0) FROM waitlist").fetchone()[0] or 0) + 1
                wid = f"W{next_num:03d}"
                db.execute(
                    """INSERT INTO waitlist
                       (id, waitlist_id, customer_id, customer_name, phone, starts_at, ends_at,
                        people, table_size, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?)""",
                    (
                        next_num, wid, customer_id, clean_name, offer.phone,
                        offer.starts_at.isoformat(timespec="minutes"), offer.ends_at.isoformat(timespec="minutes"),
                        offer.people, offer.table_size, current.isoformat(timespec="seconds"),
                    ),
                )
                db.execute("DELETE FROM pending_waitlist_offers WHERE customer_id = ?", (customer_id,))

            self.index.pending_waitlist_offers.pop(customer_id, None)
            entry = WaitlistEntry(
                waitlist_num=next_num,
                waitlist_id=wid,
                customer_id=customer_id,
                name=clean_name,
                phone=offer.phone,
                starts_at=offer.starts_at,
                ends_at=offer.ends_at,
                people=offer.people,
                table_size=offer.table_size,
                status="waiting",
                created_at=current,
            )
            self.index.index_waitlist(entry)
            position = self.waitlist_queues.enqueue(
                entry.slot_key, entry.table_size, wid, self._is_waitlist_waiting
            )
            return (
                f"候補登記成功！\n"
                f"候補編號：{wid}\n"
                f"姓名：{display_person(entry.name, entry.phone)}\n"
                f"電話：{format_phone(entry.phone)}\n"
                f"時段：{entry.starts_at:%Y-%m-%d %H:%M}（{entry.table_size} 人桌，{entry.people} 位）\n"
                f"目前順位：第 {position} 位"
            )

    def _find_active_hold_for_user(self, customer_id: str, explicit_wid: str | None = None) -> WaitlistHold | None:
        if explicit_wid:
            hold = self.index.active_holds_by_wid.get(explicit_wid.upper())
            return hold if hold and hold.status == "active" else None
        matching = [
            h for h in self.index.active_holds_by_wid.values()
            if h.status == "active" and h.customer_id == customer_id
        ]
        if matching:
            matching.sort(key=lambda h: h.offered_at, reverse=True)
            return matching[0]
        # Single-LINE-account fallback when only one hold is active globally
        all_active = [h for h in self.index.active_holds_by_wid.values() if h.status == "active"]
        if len(all_active) == 1:
            return all_active[0]
        return None

    def _handle_confirm(
        self, customer_id: str, event_id: str, explicit_wid: str | None, *, now: datetime,
    ) -> str | SplitOffer | PromptReply:
        if explicit_wid:
            return self.confirm_waitlist_hold(customer_id=customer_id, waitlist_id=explicit_wid, event_id=event_id, now=now)

        with self._lock:
            pending_dup = self.index.pending_duplicates.get(customer_id)
            active_hold = self._find_active_hold_for_user(customer_id)

        if pending_dup and active_hold:
            if active_hold.offered_at >= pending_dup.created_at:
                return self.confirm_waitlist_hold(
                    customer_id=customer_id, waitlist_id=active_hold.waitlist_id, event_id=event_id, now=now
                )
            return self._confirm_duplicate_booking(customer_id, event_id, now=now)
        if active_hold:
            return self.confirm_waitlist_hold(
                customer_id=customer_id, waitlist_id=active_hold.waitlist_id, event_id=event_id, now=now
            )
        if pending_dup:
            return self._confirm_duplicate_booking(customer_id, event_id, now=now)
        return "目前沒有待確認的重複訂位或候補保留。"

    def _confirm_duplicate_booking(
        self, customer_id: str, event_id: str, *, now: datetime,
    ) -> str | SplitOffer | PromptReply:
        with self._lock:
            pending = self.index.pending_duplicates.pop(customer_id, None)
            if pending is None:
                return "目前沒有待確認的重複訂位。"
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM pending_duplicates WHERE customer_id = ?", (customer_id,))
            if pending.expires_at <= now:
                return "這筆重複訂位確認已逾時，請重新傳送訂位資訊。"

        req = ReservationRequest(pending.starts_at, pending.people, pending.phone, pending.name)
        return self._reserve(customer_id, event_id, req, now, skip_duplicate_check=True)

    def confirm_waitlist_hold(
        self,
        *,
        waitlist_id: str | None = None,
        customer_id: str = "",
        event_id: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """Bonus feature: confirm a 10-minute waitlist hold -> create reservation + push to ReminderMinHeap."""
        current = self.current_time(now)
        self.tick(current)
        with self._lock:
            hold = self._find_active_hold_for_user(customer_id, waitlist_id)
            if hold is None:
                return "目前沒有有效的候補保留可供確認（可能已逾時或已處理）。"
            if hold.expires_at <= current:
                # Should already be caught by tick(), guard defensively
                return f"候補編號 {hold.waitlist_id} 的保留已逾時，無法確認。"

            wid = hold.waitlist_id
            hold.status = "confirmed"
            self.index.active_holds_by_wid.pop(wid, None)

            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE waitlist_holds SET status = 'confirmed' WHERE waitlist_id = ?", (wid,))
                record = self._save_confirmed_booking_db(
                    db,
                    customer_id=hold.customer_id,
                    event_id=event_id or f"promote:{wid}:{uuid4().hex}",
                    name=hold.name,
                    phone=hold.phone,
                    start=hold.starts_at,
                    people=hold.people,
                    assignments=((hold.table_id, hold.people),),
                    now=current,
                )
                entry = self.index.get_waitlist(wid)
                if entry:
                    entry.status = "promoted"
                    entry.promoted_reservation_id = record.reference
                db.execute(
                    "UPDATE waitlist SET status = 'promoted', promoted_reservation_id = ? WHERE waitlist_id = ?",
                    (record.reference, wid),
                )
            # If the booking is already within 60 min of dining time, fire due reminder if applicable
            extra_events = self._tick_locked(current)
        self._dispatch_notifications(extra_events)
        return self._format_booking_confirmation(record, title=f"候補遞補確認成功！（原候補編號 {wid}）")

    def decline_waitlist_hold(
        self, *, waitlist_id: str | None = None, customer_id: str = "", now: datetime | None = None,
    ) -> str:
        """Bonus feature: user replies '放棄' -> cancel hold and advance to next person in queue."""
        current = self.current_time(now)
        self.tick(current)
        events: list[NotificationEvent] = []
        with self._lock:
            hold = self._find_active_hold_for_user(customer_id, waitlist_id)
            if hold is None:
                return "目前沒有進行中的候補保留可以放棄。"
            wid = hold.waitlist_id
            hold.status = "declined"
            self.index.active_holds_by_wid.pop(wid, None)

            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE waitlist_holds SET status = 'declined' WHERE waitlist_id = ?", (wid,))
                entry = self.index.get_waitlist(wid)
                if entry:
                    entry.status = "cancelled"
                db.execute("UPDATE waitlist SET status = 'cancelled' WHERE waitlist_id = ?", (wid,))
                events.append(
                    self._record_notification_db(
                        db,
                        kind="hold_declined",
                        customer_id=hold.customer_id,
                        recipient_name=hold.name,
                        recipient_phone=hold.phone,
                        reference=wid,
                        message=f"候補編號 {wid}（{display_person(hold.name, hold.phone)}）已放棄保留。",
                        now=current,
                    )
                )
                next_ev = self._offer_freed_table_db(
                    db, hold.starts_at, hold.ends_at, hold.table_size, hold.table_id, current
                )
                if next_ev:
                    events.append(next_ev)
        self._dispatch_notifications(events)
        if len(events) > 1:
            return f"已取消您的候補保留（{wid}），桌位已保留給下一位候補（{events[-1].reference}）。"
        return f"已取消您的候補保留（{wid}），目前沒有其他候補，桌位已釋出。"

    def has_pending_prompt(self, customer_id: str) -> bool:
        with self._lock:
            return (
                customer_id in self.index.pending_duplicates
                or customer_id in self.index.pending_waitlist_offers
            )

    def _cancel_pending_prompt(self, customer_id: str) -> str | None:
        with self._lock:
            pending_dup = self.index.pending_duplicates.pop(customer_id, None)
            if pending_dup is not None:
                with closing(self._connect()) as db, db:
                    db.execute("DELETE FROM pending_duplicates WHERE customer_id = ?", (customer_id,))
                return f"已取消本次訂位請求，原本的訂位不受影響（{pending_dup.conflict_summary}）。"
            pending_wl = self.index.pending_waitlist_offers.pop(customer_id, None)
            if pending_wl is not None:
                with closing(self._connect()) as db, db:
                    db.execute("DELETE FROM pending_waitlist_offers WHERE customer_id = ?", (customer_id,))
                return "已取消候補登記。"
        return None

    # ------------------------------------------------------------------
    # Query (Feature ③ Hash Table)
    # ------------------------------------------------------------------

    def query(self, target: str) -> str:
        """Feature ③: Direct O(1) lookup by reservation ID, waitlist ID, or phone Hash Table."""
        cleaned = unicodedata.normalize("NFKC", target).strip()
        with self._lock:
            # 1. Reservation ID lookup (R0001 or legacy B000001)
            ref_match = re.fullmatch(BOOKING_REFERENCE, cleaned, re.IGNORECASE)
            if ref_match:
                ref = f"R{int(ref_match.group(2)):04d}"
                record = self.index.get_reservation(ref)
                if record is None:
                    return f"查無訂位編號 {ref} 的資料，請確認訂位編號是否正確。"
                status_text = "已成立" if record.status == "confirmed" else "已取消"
                table_desc = f"{record.table_size} 人桌（" + "、".join(f"#{t}" for t in record.table_ids) + "）"
                return (
                    f"訂位查詢結果（{status_text}）\n"
                    f"訂位編號：{record.reference}\n"
                    f"姓名：{display_person(record.name, record.phone)}\n"
                    f"電話：{format_phone(record.phone) or '未提供'}\n"
                    f"日期：{record.starts_at:%Y-%m-%d}\n"
                    f"時間：{record.starts_at:%H:%M}–{record.ends_at:%H:%M}\n"
                    f"人數：{record.people} 位｜桌位：{table_desc}"
                )

            # 2. Waitlist ID lookup (W001)
            wl_match = re.fullmatch(WAITLIST_REFERENCE, cleaned, re.IGNORECASE)
            if wl_match:
                wid = f"W{int(wl_match.group(2)):03d}"
                entry = self.index.get_waitlist(wid)
                if entry is None:
                    return f"查無候補編號 {wid} 的資料，請確認編號是否正確。"
                if entry.status == "waiting":
                    pos = self.waitlist_queues.position(
                        entry.slot_key, entry.table_size, wid, self._is_waitlist_waiting
                    )
                    status_line = f"候補中（目前第 {pos} 位）"
                elif entry.status == "offered":
                    hold = self.index.active_holds_by_wid.get(wid)
                    exp = f"（{hold.expires_at:%H:%M} 前回覆「確認」）" if hold else ""
                    status_line = f"已保留桌位，等待確認{exp}"
                elif entry.status == "promoted":
                    status_line = f"已遞補成立訂位（{entry.promoted_reservation_id}）"
                elif entry.status == "expired":
                    status_line = "保留已逾時取消"
                else:
                    status_line = "已取消候補"
                return (
                    f"候補查詢結果\n"
                    f"候補編號：{entry.waitlist_id}\n"
                    f"姓名：{display_person(entry.name, entry.phone)}\n"
                    f"電話：{format_phone(entry.phone)}\n"
                    f"時段：{entry.starts_at:%Y-%m-%d %H:%M}（{entry.table_size} 人桌，{entry.people} 位）\n"
                    f"狀態：{status_line}"
                )

            # 3. Phone (or P01~P09 persona code) Hash Table lookup
            try:
                normalized_phone = normalize_phone_or_contact(cleaned)
            except ReservationFormatError:
                return f"查無「{cleaned}」的訂位資料。請輸入訂位編號（如 R0001）、候補編號（如 W001）或電話（如 0900-000-001）。"

            bookings = self.index.reservations_for_phone(normalized_phone, active_only=True)
            waitlists = self.index.waitlists_for_phone(normalized_phone, active_only=True)
            if not bookings and not waitlists:
                return f"查無電話 {format_phone(normalized_phone)} 的有效訂位或候補紀錄。"

            lines = [f"電話 {format_phone(normalized_phone)} 的訂位查詢結果："]
            for rec in bookings:
                lines.append(
                    f"• {rec.reference}｜{display_person(rec.name, rec.phone)}｜"
                    f"{rec.starts_at:%Y-%m-%d %H:%M}–{rec.ends_at:%H:%M}｜{rec.people} 位（{rec.table_size} 人桌）"
                )
            for wl in waitlists:
                if wl.status == "waiting":
                    pos = self.waitlist_queues.position(
                        wl.slot_key, wl.table_size, wl.waitlist_id, self._is_waitlist_waiting
                    )
                    wl_state = f"候補第 {pos} 位"
                else:
                    wl_state = "桌位保留中，待確認"
                lines.append(
                    f"• [候補] {wl.waitlist_id}｜{display_person(wl.name, wl.phone)}｜"
                    f"{wl.starts_at:%Y-%m-%d %H:%M}｜{wl.people} 位（{wl.table_size} 人桌，{wl_state}）"
                )
            return "\n".join(lines)

    # ------------------------------------------------------------------
    # Cancel & Reschedule (triggers ① Waitlist Hold + ② Reminder Invalidation)
    # ------------------------------------------------------------------

    def cancel(
        self,
        reference: str,
        *,
        customer_id: str | None = None,
        expected_slot: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """Cancel reservation in O(1), lazily invalidate reminder ②, and pop waitlist queue ① (Bonus hold)."""
        current = self.current_time(now)
        self.tick(current)
        match = re.fullmatch(BOOKING_REFERENCE, reference.strip(), re.IGNORECASE)
        if match is None:
            return f"訂位編號格式錯誤（{reference}），請輸入例如 R0001。"
        ref = f"R{int(match.group(2)):04d}"

        events: list[NotificationEvent] = []
        with self._lock:
            record = self.index.get_reservation(ref)
            if record is None:
                return f"查無訂位編號 {ref}，請確認訂位編號是否正確。"
            if customer_id is not None and record.customer_id == customer_id and record.starts_at <= current:
                return "訂位時間已到，請聯絡餐廳協助取消。"
            if record.status == "cancelled":
                return f"訂位 {ref} 已經取消過了。"
            if expected_slot and record.starts_at.strftime("%Y-%m-%dT%H:%M") != expected_slot:
                return "這筆訂位的時間已更新，請重新選擇。"

            # Mark cancelled in O(1) -> automatically invalidates reminder in ReminderMinHeap (lazy deletion!)
            record.status = "cancelled"
            record.cancelled_at = current
            record.reminder_version += 1

            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE reservations SET cancelled_at = ?, reminder_version = ? WHERE id = ?",
                    (current.isoformat(timespec="seconds"), record.reminder_version, record.booking_id),
                )
                # For each freed physical table, offer a 10-minute hold to the front of its waitlist queue!
                for table_id in record.table_ids:
                    t_size = 2 if table_id in TABLES[2] else 4
                    ev = self._offer_freed_table_db(db, record.starts_at, record.ends_at, t_size, table_id, current)
                    if ev:
                        events.append(ev)

        self._dispatch_notifications(events)
        person = display_person(record.name, record.phone)
        if events:
            hold_desc = "、".join(f"{ev.reference}（{display_person(ev.recipient_name, ev.recipient_phone)}）" for ev in events)
            return (
                f"訂位 {ref}（{person}，{record.starts_at:%Y-%m-%d %H:%M}，{record.table_size} 人桌）已取消，用餐提醒已作廢。\n"
                f"已將空出桌位保留給候補第 1 位：{hold_desc}（限 {HOLD_CONFIRM_MINUTES} 分鐘內回覆「確認」）。"
            )
        return f"訂位 {ref}（{person}，{record.starts_at:%Y-%m-%d %H:%M}）已取消，用餐提醒已作廢，桌位已釋放。"

    def cancel_waitlist(self, waitlist_id: str) -> str:
        """Feature ①: Cancel a waitlist entry and remove it from its deque."""
        wid = waitlist_id.strip().upper()
        with self._lock:
            entry = self.index.get_waitlist(wid)
            if entry is None:
                return f"查無候補編號 {wid}。"
            if entry.status == "offered":
                return self.decline_waitlist_hold(waitlist_id=wid)
            if entry.status != "waiting":
                return f"候補編號 {wid} 目前狀態無法取消（狀態：{entry.status}）。"
            entry.status = "cancelled"
            self.waitlist_queues.remove(entry.slot_key, entry.table_size, wid)
            with closing(self._connect()) as db, db:
                db.execute("UPDATE waitlist SET status = 'cancelled' WHERE waitlist_id = ?", (wid,))
            return f"已取消候補 {wid}（{display_person(entry.name, entry.phone)}，{entry.starts_at:%Y-%m-%d %H:%M}）。"

    def reschedule(
        self,
        reference: str,
        day: str,
        clock: str,
        event_id: str,
        *,
        customer_id: str | None = None,
        sent_on: date | None = None,
        now: datetime | None = None,
        expected_slot: str | None = None,
    ) -> str:
        current = self.current_time(now)
        self.tick(current)
        try:
            new_start = datetime.combine(_reservation_date(day, sent_on or current.date()), _reservation_time(clock), TAIPEI_TIME)
        except ReservationFormatError as exc:
            return str(exc)

        match = re.fullmatch(BOOKING_REFERENCE, reference.strip(), re.IGNORECASE)
        if match is None:
            return f"查無訂位編號 {reference}。"
        ref = f"R{int(match.group(2)):04d}"

        events: list[NotificationEvent] = []
        with self._lock:
            record = self.index.get_reservation(ref)
            if record is None or (customer_id is not None and record.customer_id != customer_id):
                return f"找不到可操作的訂位 {ref}。"
            if record.status == "cancelled":
                return f"訂位 {ref} 已取消。"
            if expected_slot and record.starts_at.strftime("%Y-%m-%dT%H:%M") != expected_slot:
                return "這筆訂位的時間已更新，請重新選擇。"
            error = self._slot_error(new_start, current)
            if error:
                return error

            new_end = new_start + self.duration
            occupied = self._occupied_tables(new_start, new_end, exclude_booking_id=record.booking_id)
            if record.people <= 4:
                assigned = _assign_single_table(record.people, occupied)
                assignments = assigned[1] if assigned else ()
            else:
                split = tuple(g for _, g in record.table_groups)
                assignments = _assign_split_tables(split, occupied)
            if not assignments:
                return "新時間沒有足夠的桌位，原訂位仍保留，請選另一個時間。"

            old_start, old_end, old_tables = record.starts_at, record.ends_at, record.table_ids
            record.starts_at = new_start
            record.ends_at = new_end
            record.table_ids = tuple(t for t, _ in assignments)
            record.table_groups = assignments
            record.reminder_sent = False
            record.reminder_version += 1
            self.reminder_heap.push(ref, new_start - timedelta(minutes=REMINDER_LEAD_MINUTES), record.reminder_version)

            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """UPDATE reservations
                       SET starts_at = ?, ends_at = ?, reminder_sent = 0, reminder_version = ?
                       WHERE id = ?""",
                    (new_start.isoformat(timespec="minutes"), new_end.isoformat(timespec="minutes"),
                     record.reminder_version, record.booking_id),
                )
                db.execute("DELETE FROM reservation_tables WHERE reservation_id = ?", (record.booking_id,))
                db.executemany(
                    "INSERT INTO reservation_tables (reservation_id, table_id, people) VALUES (?, ?, ?)",
                    ((record.booking_id, t, g) for t, g in assignments),
                )
                for table_id in old_tables:
                    t_size = 2 if table_id in TABLES[2] else 4
                    ev = self._offer_freed_table_db(db, old_start, old_end, t_size, table_id, current)
                    if ev:
                        events.append(ev)

        self._dispatch_notifications(events)
        return self._format_booking_confirmation(record, title="改期成功！")

    # ------------------------------------------------------------------
    # Split-table selection (5+ guests, backward compatibility)
    # ------------------------------------------------------------------

    def choose_split(
        self, customer_id: str, offer_id: str, split: tuple[int, ...], *, now: datetime | None = None,
    ) -> str | SplitOffer:
        current = self.current_time(now)
        with self._lock:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                prev = db.execute(
                    "SELECT id FROM reservations WHERE offer_id = ? AND customer_id = ?", (offer_id, customer_id)
                ).fetchone()
                if prev:
                    rec = self.index.get_reservation(f"R{prev[0]:04d}")
                    if rec:
                        return self._format_booking_confirmation(rec, title="這筆訂位已成立")

                db.execute("DELETE FROM pending_splits WHERE expires_at <= ?", (current.isoformat(),))
                pending = db.execute(
                    """SELECT event_id, customer_name, starts_at, ends_at, people, contact, options
                       FROM pending_splits WHERE id = ? AND customer_id = ?""",
                    (offer_id, customer_id),
                ).fetchone()
                if not pending:
                    return "這組拆桌選項已失效，請重新傳送訂位資料。"
                event_id, cname, starts_at, ends_at, people, contact, saved_options = pending
                if list(split) not in json.loads(saved_options):
                    return "請點選訊息中的拆桌按鈕。"
                start_dt = datetime.fromisoformat(starts_at).astimezone(TAIPEI_TIME)
                end_dt = datetime.fromisoformat(ends_at).astimezone(TAIPEI_TIME)
                occupied = self._occupied_tables(start_dt, end_dt)
                assignments = _assign_split_tables(split, occupied)
                if not assignments:
                    options = _split_options(people, occupied)
                    if not options:
                        db.execute("DELETE FROM pending_splits WHERE id = ?", (offer_id,))
                        return "這個時段的桌位已額滿，請換個時間。"
                    db.execute("UPDATE pending_splits SET options = ? WHERE id = ?", (json.dumps(options), offer_id))
                    return SplitOffer("原本的拆法已額滿，請從下方選擇其他可用拆法。", offer_id, options)
                record = self._save_confirmed_booking_db(
                    db,
                    customer_id=customer_id,
                    event_id=event_id,
                    name=cname,
                    phone=contact,
                    start=start_dt,
                    people=people,
                    assignments=assignments,
                    now=current,
                    offer_id=offer_id,
                )
                db.execute("DELETE FROM pending_splits WHERE id = ?", (offer_id,))
                return self._format_booking_confirmation(record)

    # ------------------------------------------------------------------
    # Dashboard & Management Helpers
    # ------------------------------------------------------------------

    def add_manual(
        self,
        request_id: str,
        day: date,
        clock: str,
        people: int,
        contact: str,
        *,
        name: str = "",
        now: datetime | None = None,
    ) -> str | SplitOffer | PromptReply:
        current = self.current_time(now)
        try:
            start = datetime.combine(day, _reservation_time(clock), TAIPEI_TIME)
            clean_contact = normalize_phone_or_contact(unicodedata.normalize("NFKC", contact)) if contact.strip() else ""
        except ReservationFormatError as exc:
            return str(exc)
        clean_name = name.strip()
        if not clean_name and clean_contact in PHONE_TO_PERSONA:
            clean_name = PHONE_TO_PERSONA[clean_contact][1]
        manual_id = f"manual:{request_id}"
        return self._reserve(
            manual_id,
            manual_id,
            ReservationRequest(start, people, clean_contact, clean_name),
            current,
            allow_current=True,
            skip_duplicate_check=True,
        )

    def seed_t04_fill(self, *, day: date = date(2026, 12, 24), clock: str = "18:00") -> dict:
        """Convenience back-office helper for T04: book P03~P07 at 2026/12/24 18:00, 2 guests each."""
        current = self.current_time()
        created: list[str] = []
        skipped: list[str] = []
        for idx in range(3, 8):
            code = f"P{idx:02d}"
            name, phone_display = TEST_PERSONAS[code]
            norm_phone = normalize_phone_or_contact(phone_display)
            # Check via phone hash table whether this persona already has an active 18:00 booking
            already = any(
                rec.starts_at.date() == day and rec.starts_at.strftime("%H:%M") == clock
                for rec in self.index.reservations_for_phone(norm_phone, active_only=True)
            )
            if already:
                skipped.append(f"{code}（已有訂位）")
                continue
            reply = self.add_manual(
                f"t04-{code.lower()}-{uuid4().hex[:8]}",
                day,
                clock,
                2,
                phone_display,
                name=name,
                now=current,
            )
            if isinstance(reply, str) and "訂位成功" in reply:
                ref = reply.splitlines()[1].split("：", 1)[-1]
                created.append(f"{code} → {ref}")
            else:
                skipped.append(f"{code}（{reply if isinstance(reply, str) else '無法補登'}）")
        msg_parts = []
        if created:
            msg_parts.append("已補登 T04：" + "、".join(created))
        if skipped:
            msg_parts.append("略過：" + "、".join(skipped))
        return {"message": "\n".join(msg_parts) or "無須補登。", "created": created, "skipped": skipped}

    def reset_all_data(self) -> dict:
        """Clear all test data & reset simulated time so test script starts from an empty system."""
        with self._lock:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                for tbl in (
                    "reservation_tables", "reschedule_events", "reservations",
                    "waitlist_holds", "waitlist", "pending_splits",
                    "pending_duplicates", "pending_waitlist_offers",
                    "notifications", "system_state",
                ):
                    db.execute(f"DELETE FROM {tbl}")
                db.execute("DELETE FROM sqlite_sequence")
            self.waitlist_queues.clear()
            self.reminder_heap.clear()
            self.hold_heap.clear()
            self.index.clear()
            self._simulated_now = None
        return {"message": "已清空所有訂位、候補、提醒與模擬時間，系統已重設為空白狀態。"}

    def upcoming_for_customer(
        self, customer_id: str, *, now: datetime | None = None, reference: str | None = None,
    ) -> list[tuple[str, datetime, int]]:
        current = self.current_time(now)
        with self._lock:
            records = []
            for rec in self.index.reservations_by_id.values():
                if rec.status != "confirmed" or rec.customer_id != customer_id or rec.starts_at <= current:
                    continue
                if reference and rec.reference != reference.upper():
                    continue
                records.append((rec.reference, rec.starts_at, rec.people))
            records.sort(key=lambda item: (item[1], item[0]))
            return records[:13]

    def reservations_for_day(self, day: date) -> list[dict]:
        with self._lock:
            items = [
                rec
                for rec in self.index.reservations_by_id.values()
                if rec.status == "confirmed" and rec.starts_at.date() == day
            ]
            items.sort(key=lambda rec: (rec.starts_at, rec.booking_id))
            result = []
            for rec in items:
                remind_at = rec.starts_at - timedelta(minutes=REMINDER_LEAD_MINUTES)
                result.append(
                    {
                        "reference": rec.reference,
                        "name": rec.name,
                        "persona": resolve_persona_code(rec.name, rec.phone),
                        "display_name": display_person(rec.name, rec.phone),
                        "phone": format_phone(rec.phone),
                        "start": rec.starts_at.strftime("%H:%M"),
                        "end": rec.ends_at.strftime("%H:%M"),
                        "period": "lunch" if rec.starts_at.time() < OPEN_PERIODS[1][0] else "dinner",
                        "people": rec.people,
                        "table_size": rec.table_size,
                        "table_ids": list(rec.table_ids),
                        "groups": [g for _, g in rec.table_groups],
                        "tables": [{"id": t, "size": 2 if t in TABLES[2] else 4, "people": g} for t, g in rec.table_groups],
                        "remind_at": remind_at.strftime("%H:%M"),
                        "reminder_sent": rec.reminder_sent,
                    }
                )
            return result

    def dashboard_overview(self, day: date) -> dict:
        """Full daily view for the upgraded dashboard (table occupancy 6/6, holds, waitlists, notifications, sim time)."""
        current = self.current_time()
        self.tick(current)

        with self._lock:
            reservations = self.reservations_for_day(day)

            # Active holds on this date
            active_holds = [
                hold
                for hold in self.index.active_holds_by_wid.values()
                if hold.status == "active" and hold.starts_at.date() == day
            ]
            active_holds.sort(key=lambda h: (h.starts_at, h.table_id))
            holds_payload = [
                {
                    "waitlist_id": h.waitlist_id,
                    "name": h.name,
                    "persona": resolve_persona_code(h.name, h.phone),
                    "display_name": display_person(h.name, h.phone),
                    "phone": format_phone(h.phone),
                    "start": h.starts_at.strftime("%H:%M"),
                    "end": h.ends_at.strftime("%H:%M"),
                    "people": h.people,
                    "table_size": h.table_size,
                    "table_id": h.table_id,
                    "offered_at": h.offered_at.strftime("%H:%M"),
                    "expires_at": h.expires_at.strftime("%H:%M"),
                }
                for h in active_holds
            ]

            # Waitlist entries on this date (ordered by slot, table_size, FIFO queue rank)
            waitlists_payload = []
            day_prefix = f"{day.isoformat()}T"
            for (slot_key, table_size) in sorted(self.waitlist_queues.queues.keys()):
                if not slot_key.startswith(day_prefix):
                    continue
                active_wids = self.waitlist_queues.active_entries(slot_key, table_size, self._is_waitlist_waiting)
                for rank, wid in enumerate(active_wids, start=1):
                    entry = self.index.get_waitlist(wid)
                    if entry is None:
                        continue
                    waitlists_payload.append(
                        {
                            "waitlist_id": entry.waitlist_id,
                            "position": rank,
                            "start": entry.starts_at.strftime("%H:%M"),
                            "table_size": entry.table_size,
                            "people": entry.people,
                            "name": entry.name,
                            "persona": resolve_persona_code(entry.name, entry.phone),
                            "display_name": display_person(entry.name, entry.phone),
                            "phone": format_phone(entry.phone),
                            "status": entry.status,
                        }
                    )

            # Per-slot table occupancy summary (so 18:00 2人桌 6/6, 保留給 P09, 5/6 are unmistakably clear!)
            slot_times: set[time] = set()
            for rec in self.index.reservations_by_id.values():
                if rec.status == "confirmed" and rec.starts_at.date() == day:
                    slot_times.add(rec.starts_at.time())
            for h in active_holds:
                slot_times.add(h.starts_at.time())
            for wl in waitlists_payload:
                hh, mm = map(int, wl["start"].split(":"))
                slot_times.add(time(hh, mm))

            slot_summaries = []
            for slot_clock in sorted(slot_times):
                slot_start = datetime.combine(day, slot_clock, TAIPEI_TIME)
                slot_end = slot_start + self.duration
                tables_status = []
                small_confirmed = small_held = large_confirmed = large_held = 0
                for size in (2, 4):
                    for tid in TABLES[size]:
                        state = "free"
                        label = "空桌"
                        # Check confirmed booking overlapping this slot
                        for rec in self.index.reservations_by_id.values():
                            if (
                                rec.status == "confirmed"
                                and tid in rec.table_ids
                                and rec.starts_at < slot_end
                                and rec.ends_at > slot_start
                            ):
                                state = "booked"
                                label = f"{rec.reference} {display_person(rec.name, rec.phone)}"
                                if size == 2:
                                    small_confirmed += 1
                                else:
                                    large_confirmed += 1
                                break
                        if state == "free":
                            for h in self.index.active_holds_by_wid.values():
                                if (
                                    h.status == "active"
                                    and h.table_id == tid
                                    and h.starts_at < slot_end
                                    and h.ends_at > slot_start
                                ):
                                    state = "held"
                                    label = f"保留給 {display_person(h.name, h.phone)}（至 {h.expires_at:%H:%M}）"
                                    if size == 2:
                                        small_held += 1
                                    else:
                                        large_held += 1
                                    break
                        tables_status.append({"table_id": tid, "size": size, "state": state, "label": label})

                slot_summaries.append(
                    {
                        "time": slot_clock.strftime("%H:%M"),
                        "end": slot_end.strftime("%H:%M"),
                        "small_used": small_confirmed + small_held,
                        "small_confirmed": small_confirmed,
                        "small_held": small_held,
                        "small_total": len(TABLES[2]),
                        "large_used": large_confirmed + large_held,
                        "large_confirmed": large_confirmed,
                        "large_held": large_held,
                        "large_total": len(TABLES[4]),
                        "tables": tables_status,
                    }
                )

            # Recent notifications (newest first)
            with closing(self._connect()) as db:
                notif_rows = db.execute(
                    """SELECT id, kind, customer_id, recipient_name, recipient_phone, reference, message, channel, created_at
                       FROM notifications ORDER BY id DESC LIMIT 60"""
                ).fetchall()
            notifications = [
                {
                    "id": nid,
                    "kind": kind,
                    "reference": ref,
                    "recipient": display_person(rname, rphone),
                    "phone": format_phone(rphone),
                    "channel": channel,
                    "time": datetime.fromisoformat(created_at).astimezone(TAIPEI_TIME).strftime("%Y-%m-%d %H:%M"),
                    "message": msg,
                }
                for nid, kind, _, rname, rphone, ref, msg, channel, created_at in notif_rows
            ]

            confirmed_count = sum(1 for r in self.index.reservations_by_id.values() if r.status == "confirmed")
            ds_stats = {
                "hash_reservations": confirmed_count,
                "hash_phones": len(self.index.reservations_by_phone),
                "queue_waiting": self.waitlist_queues.total_queued(self._is_waitlist_waiting),
                "heap_reminders": len(self.reminder_heap),
                "heap_holds": len(self.hold_heap),
                "active_holds": len(self.index.active_holds_by_wid),
            }

            return {
                "date": day.isoformat(),
                "current_time": current.strftime("%Y-%m-%d %H:%M"),
                "is_simulated_time": self.is_simulated_time,
                "simulated_time_iso": current.strftime("%Y-%m-%dT%H:%M") if self.is_simulated_time else None,
                "reservations": reservations,
                "slot_summary": slot_summaries,
                "waitlists": waitlists_payload,
                "active_holds": holds_payload,
                "notifications": notifications,
                "ds_stats": ds_stats,
            }
