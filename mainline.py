"""LINE AI 餐廳訂位機器人與網頁管理後台。"""

import asyncio
import base64
import heapq
import hashlib
import hmac
import json
import os
import re
import sqlite3
from collections import deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from google.genai.errors import APIError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    PushMessageRequest,
    ReplyMessageRequest,
    TextMessage,
)

load_dotenv()

DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "meetings.db"))
RESERVATION_FIELDS = ("date", "time", "party_size", "contact")
FIELD_LABELS = {
    "date": "訂位日期",
    "time": "訂位時間",
    "party_size": "用餐人數",
    "contact": "姓名與電話",
}
GEMINI_RESERVATION_FIELDS = ("date", "time", "party_size", "name", "phone")
RESERVATION_STATUSES = ("已確認", "已入座", "已取消")
TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_SIMULATED_NOW = datetime(2026, 12, 24, 10, 0)
DEFAULT_BONUS_HOLD_MODE = os.getenv("BONUS_HOLD_MODE", "true").strip().lower() not in {
    "0", "false", "no", "off"
}
waitlist_queues: dict[tuple[str, str, int], deque[str]] = {}
reminder_heap: list[tuple[str, str]] = []
hold_heap: list[tuple[str, str]] = []
reservations_by_id: dict[str, dict[str, Any]] = {}
waitlist_by_id: dict[str, dict[str, Any]] = {}
phone_index: dict[str, dict[str, list[str]]] = {}
pending_waitlist: dict[str, dict[str, Any]] = {}
pending_duplicate: dict[str, dict[str, Any]] = {}
simulated_now = DEFAULT_SIMULATED_NOW
BONUS_HOLD_MODE = DEFAULT_BONUS_HOLD_MODE
_structures_db_path: str | None = None

app = FastAPI(title="餐廳訂位系統")


def connect_database(db_path: Path | str | None = None) -> sqlite3.Connection:
    """建立 SQLite 連線並確保訂位資料表存在。"""
    if db_path is None:
        db_path = DATABASE_PATH
    connection = sqlite3.connect(db_path, timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                party_size INTEGER NOT NULL,
                contact TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT '已確認',
                created_at TEXT NOT NULL,
                table_type INTEGER,
                phone TEXT NOT NULL DEFAULT '',
                reservation_code TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_reservations_user_created
                ON reservations(user_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_reservations_date_time
                ON reservations(date, time);
            CREATE TABLE IF NOT EXISTS reservation_drafts (
                user_id TEXT PRIMARY KEY,
                draft_json TEXT NOT NULL,
                conversation_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS waitlists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                waitlist_code TEXT UNIQUE,
                user_id TEXT NOT NULL,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                party_size INTEGER NOT NULL,
                contact TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                table_type INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT '候補中',
                hold_expires_at TEXT,
                reservation_code TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_waitlists_slot
                ON waitlists(date, time, table_type, status);
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                simulated_at TEXT NOT NULL,
                user_id TEXT NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                message TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(reservations)").fetchall()
        }
        for name, declaration in (
            ("table_type", "INTEGER"),
            ("phone", "TEXT NOT NULL DEFAULT ''"),
            ("reservation_code", "TEXT"),
        ):
            if name not in columns:
                connection.execute(
                    f"ALTER TABLE reservations ADD COLUMN {name} {declaration}"
                )
        connection.execute(
            """
            UPDATE reservations
            SET table_type = CASE WHEN party_size <= 2 THEN 2 ELSE 4 END
            WHERE table_type IS NULL
            """
        )
        connection.execute(
            "UPDATE reservations SET reservation_code = 'R' || printf('%04d', id) "
            "WHERE reservation_code IS NULL OR reservation_code = ''"
        )
    except Exception:
        connection.close()
        raise
    return connection


@contextmanager
def database_connection(
    db_path: Path | str | None = None,
) -> Iterator[sqlite3.Connection]:
    connection = connect_database(db_path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def normalize_phone(value: str) -> str:
    return re.sub(r"[-\s]", "", value)


PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:09(?:[-\s]*\d){8}|\+?886[-\s]?9(?:[-\s]*\d){8})(?!\d)"
)


def contact_details(contact: str) -> tuple[str | None, str | None]:
    match = PHONE_PATTERN.search(contact)
    phone = normalize_phone(match.group(0)) if match else None
    name = contact[:match.start()] + contact[match.end():] if match else contact
    name = re.sub(
        r"(?i)(?:姓名|名字|聯絡人|name|聯絡電話|手機號碼|電話號碼|電話|手機|phone|mobile|tel)\s*[:：]?",
        "",
        name,
    )
    name = re.sub(r"^[\s,，、;；:：|]+|[\s,，、;；:：|]+$", "", name)
    if not name or not re.search(r"[^\W\d_]", name):
        name = None
    return name, phone


def format_month_day(value: str) -> str:
    return f"{value[5:7]}/{value[8:10]}"


def phone_from_contact(contact: str) -> str:
    return contact_details(contact)[1] or ""


def table_type_for_party(party_size: int) -> int:
    if party_size <= 2:
        return 2
    if party_size <= 4:
        return 4
    raise ValueError("目前僅接受 1～4 位訂位，超過 4 位請洽餐廳。")


def reservation_code(numeric_id: int) -> str:
    return f"R{numeric_id:04d}"


def _resolved_db_path(db_path: Path | str | None = None) -> str:
    return str(Path(db_path or DATABASE_PATH).resolve())


def _index_phone(phone: str, kind: str, record_id: str) -> None:
    if not phone:
        return
    entry = phone_index.setdefault(phone, {"reservations": [], "waitlists": []})
    ids = entry[kind]
    if record_id not in ids:
        ids.append(record_id)


def rebuild_structures_from_db(db_path: Path | str | None = None) -> None:
    """Rebuild the in-memory queues, heaps, and indexes from SQLite."""
    global _structures_db_path, simulated_now, BONUS_HOLD_MODE
    simulated_now = DEFAULT_SIMULATED_NOW
    BONUS_HOLD_MODE = DEFAULT_BONUS_HOLD_MODE
    waitlist_queues.clear()
    reminder_heap.clear()
    hold_heap.clear()
    reservations_by_id.clear()
    waitlist_by_id.clear()
    phone_index.clear()
    with database_connection(db_path) as connection:
        reservation_rows = connection.execute(
            "SELECT * FROM reservations ORDER BY id"
        ).fetchall()
        waitlist_rows = connection.execute(
            "SELECT * FROM waitlists ORDER BY id"
        ).fetchall()
        states = {
            row["key"]: row["value"]
            for row in connection.execute("SELECT key, value FROM app_state")
        }
    if states.get("simulated_now"):
        try:
            simulated_now = datetime.fromisoformat(states["simulated_now"])
        except ValueError:
            simulated_now = DEFAULT_SIMULATED_NOW
    if "bonus_hold_mode" in states:
        BONUS_HOLD_MODE = states["bonus_hold_mode"] == "true"
    for row in reservation_rows:
        record = dict(row)
        code = record.get("reservation_code") or reservation_code(record["id"])
        record["reservation_code"] = code
        record["table_type"] = record.get("table_type") or table_type_for_party(
            record["party_size"]
        )
        phone = normalize_phone(record.get("phone") or "") or phone_from_contact(
            record["contact"]
        )
        record["phone"] = phone
        reservations_by_id[code] = record
        _index_phone(phone, "reservations", code)
        if record["status"] == "已確認":
            reminder_at = datetime.fromisoformat(
                f"{record['date']}T{record['time']}"
            ) - timedelta(minutes=60)
            reminder_heap.append((reminder_at.isoformat(timespec="minutes"), code))
    for row in waitlist_rows:
        record = dict(row)
        code = record.get("waitlist_code") or f"W{record['id']:04d}"
        record["waitlist_code"] = code
        phone = normalize_phone(record.get("phone") or "") or phone_from_contact(
            record["contact"]
        )
        record["phone"] = phone
        waitlist_by_id[code] = record
        _index_phone(phone, "waitlists", code)
        key = (record["date"], record["time"], record["table_type"])
        if record["status"] == "候補中":
            waitlist_queues.setdefault(key, deque()).append(code)
        elif record["status"] == "保留中" and record["hold_expires_at"]:
            heapq.heappush(hold_heap, (record["hold_expires_at"], code))
    heapq.heapify(reminder_heap)
    _structures_db_path = _resolved_db_path(db_path)


def ensure_structures_current(db_path: Path | str | None = None) -> None:
    if _structures_db_path != _resolved_db_path(db_path):
        rebuild_structures_from_db(db_path)


def _persist_state(key: str, value: str, db_path: Path | str | None = None) -> None:
    with database_connection(db_path) as connection:
        connection.execute(
            """
            INSERT INTO app_state(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


def empty_draft() -> dict[str, Any]:
    return {field: None for field in RESERVATION_FIELDS}


def get_reservation_draft(
    user_id: str, db_path: Path | str | None = None
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    with database_connection(db_path) as connection:
        row = connection.execute(
            """
            SELECT draft_json, conversation_json
            FROM reservation_drafts WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
    if row is None:
        return empty_draft(), []
    return json.loads(row["draft_json"]), json.loads(row["conversation_json"])


def save_reservation_draft(
    user_id: str,
    draft: dict[str, Any],
    conversation: list[dict[str, str]],
    db_path: Path | str | None = None,
) -> None:
    with database_connection(db_path) as connection:
        connection.execute(
            """
            INSERT INTO reservation_drafts (user_id, draft_json, conversation_json)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                draft_json = excluded.draft_json,
                conversation_json = excluded.conversation_json
            """,
            (
                user_id,
                json.dumps(draft, ensure_ascii=False),
                json.dumps(conversation, ensure_ascii=False),
            ),
        )


def is_valid_date(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def is_service_time(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        return False
    try:
        hour, minute = map(int, value.split(":"))
    except ValueError:
        return False
    if hour > 23 or minute > 59:
        return False
    return "11:30" <= value <= "14:30" or "17:00" <= value <= "20:00"


def validate_reservation_fields(data: dict[str, Any]) -> dict[str, Any]:
    """驗證訂位必填欄位並回傳可直接存入資料庫的值。"""
    if not is_valid_date(data.get("date")):
        raise ValueError("訂位日期須為有效的 YYYY-MM-DD 日期")
    if not is_service_time(data.get("time")):
        raise ValueError("訂位時間僅接受 11:30～14:30 或 17:00～20:00")
    party_size = data.get("party_size")
    if isinstance(party_size, bool) or not isinstance(party_size, int) or party_size < 1:
        raise ValueError("用餐人數須為正整數")
    table_type_for_party(party_size)
    contact = data.get("contact")
    if not isinstance(contact, str) or not contact.strip():
        raise ValueError("聯絡方式為必填欄位")
    return {
        "date": data["date"],
        "time": data["time"],
        "party_size": party_size,
        "contact": contact.strip(),
    }


def _minutes_between(first: str, second: str) -> float:
    first_time = datetime.strptime(first, "%H:%M")
    second_time = datetime.strptime(second, "%H:%M")
    return abs((first_time - second_time).total_seconds()) / 60


def _find_duplicate(phone: str, reservation: dict[str, Any]) -> dict[str, Any] | None:
    if not phone:
        return None
    entry = phone_index.get(phone, {"reservations": [], "waitlists": []})
    for code in entry["reservations"]:
        existing = reservations_by_id.get(code)
        if (
            existing
            and existing["status"] == "已確認"
            and existing["date"] == reservation["date"]
            and _minutes_between(existing["time"], reservation["time"]) < 90
        ):
            return existing
    for code in entry["waitlists"]:
        existing = waitlist_by_id.get(code)
        if (
            existing
            and existing["status"] in ("候補中", "保留中")
            and existing["date"] == reservation["date"]
            and _minutes_between(existing["time"], reservation["time"]) < 90
        ):
            return existing
    return None


def _active_usage(reservation_date: str, slot_time: str, table_type: int) -> list[dict[str, Any]]:
    active = [
        item
        for item in reservations_by_id.values()
        if item["status"] == "已確認"
        and item["date"] == reservation_date
        and item["table_type"] == table_type
        and _minutes_between(item["time"], slot_time) < 90
    ]
    active.extend(
        item
        for item in waitlist_by_id.values()
        if item["status"] == "保留中"
        and item["date"] == reservation_date
        and item["table_type"] == table_type
        and _minutes_between(item["time"], slot_time) < 90
    )
    return active


def _persist_reservation(
    user_id: str,
    fields: dict[str, Any],
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    ensure_structures_current(db_path)
    table_type = table_type_for_party(fields["party_size"])
    phone = phone_from_contact(fields["contact"])
    created_at = datetime.now(timezone.utc).isoformat()
    with database_connection(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO reservations
                (user_id, date, time, party_size, contact, status, created_at,
                 table_type, phone)
            VALUES (?, ?, ?, ?, ?, '已確認', ?, ?, ?)
            """,
            (
                user_id,
                fields["date"],
                fields["time"],
                fields["party_size"],
                fields["contact"],
                created_at,
                table_type,
                phone,
            ),
        )
        numeric_id = int(cursor.lastrowid)
        code = reservation_code(numeric_id)
        connection.execute(
            "UPDATE reservations SET reservation_code = ? WHERE id = ?",
            (code, numeric_id),
        )
    record = {
        "id": numeric_id,
        "reservation_code": code,
        "user_id": user_id,
        **fields,
        "table_type": table_type,
        "phone": phone,
        "status": "已確認",
        "created_at": created_at,
    }
    reservations_by_id[code] = record
    _index_phone(phone, "reservations", code)
    remind_at = datetime.fromisoformat(
        f"{fields['date']}T{fields['time']}"
    ) - timedelta(minutes=60)
    heapq.heappush(
        reminder_heap, (remind_at.isoformat(timespec="minutes"), code)
    )
    return record


def create_reservation(
    user_id: str, data: dict[str, Any], db_path: Path | str | None = None
) -> int:
    fields = validate_reservation_fields(data)
    ensure_structures_current(db_path)
    table_type = table_type_for_party(fields["party_size"])
    if _find_duplicate(phone_from_contact(fields["contact"]), fields):
        raise ValueError("此電話已有同日重疊的訂位或候補。")
    if len(_active_usage(fields["date"], fields["time"], table_type)) >= 6:
        raise ValueError("此時段桌位已滿，請選擇其他時間或登記候補。")
    return _persist_reservation(user_id, fields, db_path)["id"]


def complete_reservation(
    user_id: str, draft: dict[str, Any], db_path: Path | str | None = None
) -> int:
    fields = validate_reservation_fields(draft)
    numeric_id = create_reservation(user_id, fields, db_path)
    with database_connection(db_path) as connection:
        connection.execute(
            "DELETE FROM reservation_drafts WHERE user_id = ?", (user_id,)
        )
    return numeric_id


def _persist_waitlist(
    user_id: str, fields: dict[str, Any], db_path: Path | str | None = None
) -> dict[str, Any]:
    ensure_structures_current(db_path)
    table_type = table_type_for_party(fields["party_size"])
    phone = phone_from_contact(fields["contact"])
    created_at = datetime.now(timezone.utc).isoformat()
    with database_connection(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO waitlists
                (user_id, date, time, party_size, contact, phone, table_type,
                 status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, '候補中', ?)
            """,
            (
                user_id,
                fields["date"],
                fields["time"],
                fields["party_size"],
                fields["contact"],
                phone,
                table_type,
                created_at,
            ),
        )
        numeric_id = int(cursor.lastrowid)
        code = f"W{numeric_id:04d}"
        connection.execute(
            "UPDATE waitlists SET waitlist_code = ? WHERE id = ?",
            (code, numeric_id),
        )
    record = {
        "id": numeric_id,
        "waitlist_code": code,
        "user_id": user_id,
        **fields,
        "phone": phone,
        "table_type": table_type,
        "status": "候補中",
        "hold_expires_at": None,
        "reservation_code": None,
        "created_at": created_at,
    }
    waitlist_by_id[code] = record
    waitlist_queues.setdefault(
        (fields["date"], fields["time"], table_type), deque()
    ).append(code)
    _index_phone(phone, "waitlists", code)
    return record


def _contact_name(contact: str) -> str:
    return contact_details(contact)[0] or ""


def _send_notification(user_id: str, contact: str, phone: str, message: str) -> None:
    with database_connection() as connection:
        connection.execute(
            """
            INSERT INTO notifications(simulated_at, user_id, name, phone, message)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                simulated_now.isoformat(sep=" ", timespec="minutes"),
                user_id,
                _contact_name(contact),
                phone,
                message,
            ),
        )
    if user_id.startswith("U") and os.getenv("ENABLE_LINE_PUSH", "false").strip().lower() == "true":
        try:
            push_to_line(user_id, message)
        except Exception as error:
            print(f"[LINE] push_failed {type(error).__name__}: {error}", flush=True)


def _slot_key(record: dict[str, Any]) -> tuple[str, str, int]:
    return (record["date"], record["time"], record["table_type"])


def _set_waitlist_status(
    code: str, status: str, hold_expires_at: str | None = None
) -> None:
    record = waitlist_by_id[code]
    record["status"] = status
    record["hold_expires_at"] = hold_expires_at
    with database_connection() as connection:
        connection.execute(
            "UPDATE waitlists SET status = ?, hold_expires_at = ? WHERE waitlist_code = ?",
            (status, hold_expires_at, code),
        )


def _convert_waitlist_to_reservation(code: str, notify: bool = True) -> dict[str, Any]:
    waitlist = waitlist_by_id[code]
    fields = {field: waitlist[field] for field in RESERVATION_FIELDS}
    reservation = _persist_reservation(waitlist["user_id"], fields)
    _set_waitlist_status(code, "已遞補")
    waitlist["reservation_code"] = reservation["reservation_code"]
    with database_connection() as connection:
        connection.execute(
            "UPDATE waitlists SET reservation_code = ? WHERE waitlist_code = ?",
            (reservation["reservation_code"], code),
        )
    if notify:
        _send_notification(
            waitlist["user_id"],
            waitlist["contact"],
            waitlist["phone"],
            f"{format_month_day(waitlist['date'])} {waitlist['time']} 已為你成立訂位 "
            f"{reservation['reservation_code']}，{waitlist['party_size']} 人。",
        )
    return reservation


def _next_waitlist(key: tuple[str, str, int]) -> None:
    queue = waitlist_queues.setdefault(key, deque())
    while queue:
        code = queue.popleft()
        record = waitlist_by_id.get(code)
        if not record or record["status"] != "候補中":
            continue
        if BONUS_HOLD_MODE:
            expires = simulated_now + timedelta(minutes=10)
            expires_iso = expires.isoformat(timespec="minutes")
            _set_waitlist_status(code, "保留中", expires_iso)
            heapq.heappush(hold_heap, (expires_iso, code))
            _send_notification(
                record["user_id"],
                record["contact"],
                record["phone"],
                f"{format_month_day(record['date'])} {record['time']} 有空位了，已為你保留 "
                f"{record['table_type']} 人桌，請在 10 分鐘內回覆『確認』，逾時將讓給下一位。",
            )
        else:
            _convert_waitlist_to_reservation(code)
        return


def cancel_reservation_by_code(code: str) -> dict[str, Any] | None:
    ensure_structures_current()
    record = reservations_by_id.get(code)
    if record is None or record["status"] == "已取消":
        return None
    was_confirmed = record["status"] == "已確認"
    record["status"] = "已取消"
    with database_connection() as connection:
        connection.execute(
            "UPDATE reservations SET status = '已取消' WHERE reservation_code = ?",
            (code,),
        )
    if was_confirmed:
        _next_waitlist(_slot_key(record))
    return record


def cancel_waitlist_by_code(code: str) -> dict[str, Any] | None:
    ensure_structures_current()
    record = waitlist_by_id.get(code)
    if record is None or record["status"] not in ("候補中", "保留中"):
        return None
    if record["status"] == "保留中":
        _set_waitlist_status(code, "已放棄")
        _send_notification(
            record["user_id"], record["contact"], record["phone"],
            f"{format_month_day(record['date'])} {record['time']} 的保留已取消。",
        )
        _next_waitlist(_slot_key(record))
    else:
        _set_waitlist_status(code, "已取消")
        queue = waitlist_queues.get(_slot_key(record))
        if queue and code in queue:
            queue.remove(code)
    return record


def confirm_waitlist_hold(code: str) -> dict[str, Any] | None:
    ensure_structures_current()
    record = waitlist_by_id.get(code)
    if not record or record["status"] != "保留中":
        return None
    if record["hold_expires_at"] <= simulated_now.isoformat(timespec="minutes"):
        process_due_items()
        return None
    return _convert_waitlist_to_reservation(code)


def process_due_items() -> None:
    while hold_heap and hold_heap[0][0] <= simulated_now.isoformat(timespec="minutes"):
        expires_at, code = heapq.heappop(hold_heap)
        record = waitlist_by_id.get(code)
        if (
            not record
            or record["status"] != "保留中"
            or record["hold_expires_at"] != expires_at
        ):
            continue
        _set_waitlist_status(code, "已逾時")
        _send_notification(
            record["user_id"],
            record["contact"],
            record["phone"],
            f"{format_month_day(record['date'])} {record['time']} 的保留已逾時，將依候補順序通知下一位。",
        )
        _next_waitlist(_slot_key(record))
    while reminder_heap and reminder_heap[0][0] <= simulated_now.isoformat(timespec="minutes"):
        remind_at, code = heapq.heappop(reminder_heap)
        record = reservations_by_id.get(code)
        if not record or record["status"] != "已確認":
            continue
        _send_notification(
            record["user_id"],
            record["contact"],
            record["phone"],
            f"用餐提醒：{format_month_day(record['date'])} {record['time']} 訂位，"
            f"{record['party_size']} 位，期待您的光臨。",
        )


def list_reservations_for_user(
    user_id: str, db_path: Path | str | None = None
) -> list[dict[str, Any]]:
    ensure_structures_current(db_path)
    records = [
        {**item, "name": _contact_name(item["contact"])}
        for item in reservations_by_id.values()
        if item["user_id"] == user_id
    ]
    return sorted(
        records, key=lambda item: (item["date"], item["time"], item["id"]), reverse=True
    )


def list_reservations(
    reservation_date: str | None = None,
    status: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    ensure_structures_current(db_path)
    records = [
        {**item, "name": _contact_name(item["contact"])}
        for item in reservations_by_id.values()
        if (not reservation_date or item["date"] == reservation_date)
        and (not status or item["status"] == status)
    ]
    return sorted(records, key=lambda item: (item["date"], item["time"], item["id"]))


def cancel_latest_reservation(
    user_id: str, db_path: Path | str | None = None
) -> dict[str, Any] | None:
    ensure_structures_current(db_path)
    records = [
        item
        for item in reservations_by_id.values()
        if item["user_id"] == user_id and item["status"] == "已確認"
    ]
    record = max(records, key=lambda item: (item["created_at"], item["id"]), default=None)
    with database_connection(db_path) as connection:
        connection.execute(
            "DELETE FROM reservation_drafts WHERE user_id = ?", (user_id,)
        )
    if record is None:
        return None
    if db_path is None:
        cancelled = cancel_reservation_by_code(record["reservation_code"])
    else:
        # Legacy helper callers may point at an isolated test database.
        record["status"] = "已取消"
        with database_connection(db_path) as connection:
            connection.execute(
                "UPDATE reservations SET status = '已取消' WHERE id = ?", (record["id"],)
            )
        _next_waitlist(_slot_key(record))
        cancelled = record
    return cancelled


def verify_line_signature(body: bytes, signature: str, secret: str) -> bool:
    """依 LINE Messaging API 規則驗證原始 request body。"""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


def normalize_fields(response: Any) -> dict[str, Any]:
    """檢查 Gemini 回傳欄位並將空白值正規化為 None。"""
    if not isinstance(response, dict):
        raise ValueError("AI 回傳的 JSON 欄位不符合訂位資料格式")
    response_fields = set(response)
    if response_fields == set(RESERVATION_FIELDS):
        separate_contact_fields = False
    elif response_fields == set(GEMINI_RESERVATION_FIELDS):
        separate_contact_fields = True
    else:
        raise ValueError("AI 回傳的 JSON 欄位不符合訂位資料格式")

    fields: dict[str, Any] = {}
    for field in ("date", "time", "party_size"):
        value = response[field]
        if field == "party_size":
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 1
            ):
                raise ValueError("AI 回傳的用餐人數必須是正整數或 null")
            fields[field] = value
        elif value is not None and not isinstance(value, str):
            raise ValueError(f"AI 回傳的 {field} 欄位必須是文字或 null")
        else:
            fields[field] = value.strip() or None if isinstance(value, str) else None
    if separate_contact_fields:
        name, phone = response["name"], response["phone"]
        if name is not None and not isinstance(name, str):
            raise ValueError("AI 回傳的姓名欄位必須是文字或 null")
        if phone is not None and not isinstance(phone, str):
            raise ValueError("AI 回傳的電話欄位必須是文字或 null")
        contact_parts = [
            value.strip()
            for value in (name, phone)
            if isinstance(value, str) and value.strip()
        ]
        fields["contact"] = " ".join(contact_parts) or None
    else:
        contact = response["contact"]
        if contact is not None and not isinstance(contact, str):
            raise ValueError("AI 回傳的聯絡方式欄位必須是文字或 null")
        fields["contact"] = (
            contact.strip() or None if isinstance(contact, str) else None
        )
    return fields


def extract_reservation_fields(
    draft: dict[str, Any], conversation: list[dict[str, str]]
) -> dict[str, Any]:
    """使用 Gemini JSON mode 從多輪對話更新訂位欄位。"""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("尚未設定 GEMINI_API_KEY")

    from google import genai
    from google.genai import types

    taipei_today = datetime.now(TAIPEI).date().isoformat()
    print("[GEMINI] request_started timeout_ms=30000", flush=True)
    prompt = (
        "你是台灣餐廳訂位助理。從對話中提取訂位日期、時間、用餐人數、訂位姓名和聯絡電話。"
        "姓名 name 與電話 phone 必須分開輸出；電話一律當文字處理並保留開頭的 0。"
        "如果只提供姓名或電話其中一項，另一項填 null，不要把姓名當作電話，也不要自行猜測。"
        f"台灣今天日期是 {taipei_today}，請以此換算明天、這週六等日期，日期輸出 YYYY-MM-DD。"
        "時間輸出 24 小時制 HH:MM；人數輸出正整數。"
        "只在使用者明確更正時修改草稿已有欄位；無法確定的欄位填 null，不要猜測。"
        "營業可訂位時間為 11:30 至 14:30、17:00 至 20:00，若使用者提及其他時間仍照實提取，"
        "由系統告知可預約時段。只回傳 JSON，不要加 Markdown 或其他文字。"
        '格式：{"date": <YYYY-MM-DD string or null>, "time": <HH:MM string or null>, '
        '"party_size": <positive integer or null>, "name": <string or null>, '
        '"phone": <string or null>}。'
        "資料："
        + json.dumps(
            {"current_draft": draft, "conversation": conversation},
            ensure_ascii=False,
        )
    )
    try:
        with genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=30000),
        ) as client:
            response = client.models.generate_content(
                model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
    except Exception as error:
        print(
            f"[GEMINI] request_failed {type(error).__name__}: {error}",
            flush=True,
        )
        raise
    print("[GEMINI] response_received", flush=True)
    if response.text is None:
        raise ValueError("Gemini 沒有回傳訂位資料")
    return normalize_fields(json.loads(response.text))


def format_incomplete_reply(draft: dict[str, Any]) -> str:
    missing = [
        field for field in ("date", "time", "party_size") if not draft.get(field)
    ]
    known = [
        f"{FIELD_LABELS[field]}：{draft[field]}"
        for field in ("date", "time", "party_size")
        if draft.get(field)
    ]
    name, phone = contact_details(draft.get("contact") or "")
    if name:
        known.append(f"姓名：{name}")
    else:
        missing.append("姓名")
    if phone:
        known.append(f"電話：{phone}")
    else:
        missing.append("電話")
    details = "；".join(known)
    missing_labels = "、".join(
        FIELD_LABELS.get(field, field) for field in missing
    )
    if details:
        return f"收到！{details}。還需要提供：{missing_labels}。"
    return "您好，請提供訂位日期、時間、用餐人數、姓名與聯絡電話。"


def format_reservations_reply(reservations: list[dict[str, Any]]) -> str:
    if not reservations:
        return "目前查無您的訂位紀錄。"
    entries = [
        f"{index}. 訂位編號：{reservation['id']}（{reservation.get('reservation_code', '')}，{reservation['status']}）\n"
        f"   日期：{reservation['date']} {reservation['time']}，"
        f"{reservation['party_size']} 位\n   聯絡方式：{reservation['contact']}"
        for index, reservation in enumerate(reservations, start=1)
    ]
    return "您的訂位紀錄：\n" + "\n".join(entries)


def merge_draft(current: dict[str, Any], extracted: dict[str, Any]) -> dict[str, Any]:
    merged = {
        field: extracted[field] if extracted[field] is not None else current.get(field)
        for field in RESERVATION_FIELDS
        if field != "contact"
    }
    current_name, current_phone = contact_details(current.get("contact") or "")
    extracted_name, extracted_phone = contact_details(
        extracted.get("contact") or ""
    )
    name = extracted_name or current_name
    phone = extracted_phone or current_phone
    merged["contact"] = " ".join(part for part in (name, phone) if part) or None
    return merged


def _explicit_name_from_text(text: str) -> str | None:
    patterns = (
        r"(?:姓名|名字|訂位人|聯絡人)\s*(?:是|叫|[:：])?\s*([^\s,，。；;]+)",
        r"(?:我叫|我是)\s*([^\s,，。；;]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1).strip("、:：")
    return None


def _supplement_contact_from_message(
    extracted: dict[str, Any], text: str
) -> dict[str, Any]:
    result = dict(extracted)
    name, phone = contact_details(result.get("contact") or "")
    name = _explicit_name_from_text(text) or name
    phone = phone_from_contact(text) or phone
    result["contact"] = " ".join(part for part in (name, phone) if part) or None
    return result


def is_complete_reservation_draft(draft: dict[str, Any]) -> bool:
    name, phone = contact_details(draft.get("contact") or "")
    return (
        all(draft.get(field) for field in ("date", "time", "party_size"))
        and name is not None
        and phone is not None
    )


def process_text_message(user_id: str, text: str) -> str:
    print("[PROCESS] text_message_started", flush=True)
    command = text.strip()
    ensure_structures_current()
    if command.startswith("設定時間 "):
        value = command.removeprefix("設定時間 ").strip()
        try:
            target = datetime.strptime(value, "%Y-%m-%d %H:%M")
        except ValueError:
            return "時間格式錯誤，請使用：設定時間 2026-12-24 11:00"
        set_simulated_time(target)
        return f"模擬時間已設定為 {target:%Y-%m-%d %H:%M}。"
    if command == "重設時間":
        set_simulated_time(DEFAULT_SIMULATED_NOW)
        return f"模擬時間已重設為 {simulated_now:%Y-%m-%d %H:%M}。"

    if command == "確認" and user_id in pending_duplicate:
        candidate = pending_duplicate.pop(user_id)
        return _book_or_waitlist(user_id, candidate, check_duplicate=False)
    if command in ("確認", "放棄"):
        held = next(
            (
                item
                for item in waitlist_by_id.values()
                if item["user_id"] == user_id and item["status"] == "保留中"
            ),
            None,
        )
        if held:
            if command == "確認":
                reservation = confirm_waitlist_hold(held["waitlist_code"])
                if reservation:
                    return f"候補遞補成功！訂位編號：{reservation['id']}（{reservation['reservation_code']}）"
                return "保留已逾時，已通知下一位候補。"
            cancel_waitlist_by_code(held["waitlist_code"])
            return "已放棄保留，將通知下一位候補。"
    if command in ("候補", "取消") and user_id in pending_waitlist:
        candidate = pending_waitlist.pop(user_id)
        if command == "取消":
            with database_connection() as connection:
                connection.execute(
                    "DELETE FROM reservation_drafts WHERE user_id = ?", (user_id,)
                )
            return "已取消候補登記，沒有新增紀錄。"
        record = _persist_waitlist(user_id, candidate)
        with database_connection() as connection:
            connection.execute(
                "DELETE FROM reservation_drafts WHERE user_id = ?", (user_id,)
            )
        rank = list(waitlist_queues[_slot_key(record)]).index(record["waitlist_code"]) + 1
        return f"已加入候補，候補編號：{record['waitlist_code']}，你是第 {rank} 位候補。"

    code_query = re.fullmatch(
        r"(?:查詢\s*)?(?:候補(?:名單)?(?:編號)?(?:的)?(?:順位)?|"
        r"訂位(?:編號|內容|資料)?)\s*[:：]?\s*([RW]\s*\d{4})"
        r"(?:\s*(?:的)?(?:目前)?順位)?",
        command,
        re.IGNORECASE,
    )
    phone_query = re.fullmatch(
        r"(?:查詢(?:電話|電話號碼)|(?:用)?電話(?:號碼)?查詢)\s*[:：]?\s*(.+)",
        command,
        re.IGNORECASE,
    )
    generic_query = re.fullmatch(r"查詢\s+(.+)", command)
    if code_query or generic_query or phone_query:
        if code_query:
            token = code_query.group(1)
        elif phone_query:
            token = phone_query.group(1).strip()
        else:
            token = generic_query.group(1).strip()
        token = re.sub(r"\s+", "", token).upper()
        if re.fullmatch(r"R\d{4}", token, re.IGNORECASE):
            record = reservations_by_id.get(token.upper())
            if not record:
                return "查無此訂位"
            return (
                f"訂位 {record['reservation_code']}：{record['date']} {record['time']}，"
                f"{record['party_size']} 位（{record['table_type']} 人桌），"
                f"{record['contact']}，狀態：{record['status']}。"
            )
        if re.fullmatch(r"W\d{4}", token, re.IGNORECASE):
            record = waitlist_by_id.get(token.upper())
            if not record:
                return "查無此候補"
            return _format_waitlist_record(record)
        phone = normalize_phone(token)
        indexed = phone_index.get(phone)
        if not indexed:
            return "查無此電話的訂位或候補紀錄。"
        messages = []
        for code in indexed["reservations"]:
            record = reservations_by_id[code]
            messages.append(
                f"訂位編號：{code}；{record['date']} {record['time']}，"
                f"{record['party_size']} 位（{record['table_type']} 人桌），"
                f"{record['contact']}；狀態：{record['status']}"
            )
        for code in indexed["waitlists"]:
            messages.append(_format_waitlist_record(waitlist_by_id[code]))
        return "電話紀錄：\n" + "\n".join(messages)

    if re.fullmatch(
        r"(?:查詢電話(?:號碼)?|(?:用)?電話(?:號碼)?查詢)\s*[:：]?",
        command,
        re.IGNORECASE,
    ):
        return "請提供完整電話，例如：查詢電話 0900-000-001。"

    if re.fullmatch(
        r"(?:查詢\s*)?(?:候補(?:名單)?(?:編號)?(?:的)?(?:順位)?|"
        r"訂位(?:編號|內容|資料))\s*[:：]?",
        command,
        re.IGNORECASE,
    ):
        if "候補" in command:
            return "請提供候補編號，例如：查詢候補編號 W0001。"
        return "請提供訂位編號，例如：查詢訂位編號 R0001。"

    cancel_match = re.fullmatch(
        r"取消\s*(?:(?:指定|特定)\s*)?(?:(?:訂位|預約|候補)\s*)?"
        r"(?:編號\s*)?[:：]?\s*([RW]\s*\d{4})",
        command,
        re.IGNORECASE,
    )
    if cancel_match:
        code = re.sub(r"\s+", "", cancel_match.group(1)).upper()
        if code.startswith("R"):
            record = cancel_reservation_by_code(code)
            if record is None:
                return "查無此訂位"
            return (
                f"已取消訂位 {code}：{record['date']} {record['time']}，"
                f"{record['party_size']} 位。"
            )
        record = cancel_waitlist_by_code(code)
        return "查無此候補" if record is None else f"已取消候補 {code}。"
    if command == "查詢訂位":
        return format_reservations_reply(list_reservations_for_user(user_id))
    if command in ("取消", "取消訂位", "取消預約", "我要取消"):
        if user_id in pending_duplicate:
            pending_duplicate.pop(user_id, None)
            with database_connection() as connection:
                connection.execute(
                    "DELETE FROM reservation_drafts WHERE user_id = ?", (user_id,)
                )
            return "已取消本次詢問，原訂位不受影響。"
        if user_id in pending_waitlist:
            pending_waitlist.pop(user_id, None)
            return "已取消候補登記，沒有新增紀錄。"
        reservation = cancel_latest_reservation(user_id)
        if reservation is None:
            return "目前沒有可取消的訂位紀錄。"
        return (
            f"已取消訂位編號 {reservation['id']}："
            f"{reservation['date']} {reservation['time']}，"
            f"{reservation['party_size']} 位。"
        )

    structured = _parse_structured_booking(command)
    if structured is not None:
        try:
            return _book_or_waitlist(user_id, validate_reservation_fields(structured))
        except ValueError as error:
            return str(error)
    if command == "查詢訂位":
        return format_reservations_reply(list_reservations_for_user(user_id))

    draft, history = get_reservation_draft(user_id)
    updated_history = (history + [{"role": "user", "content": text}])[-20:]
    try:
        extracted = extract_reservation_fields(draft, updated_history)
    except (TimeoutError, httpx.TimeoutException) as error:
        print(f"[GEMINI] transient_timeout {type(error).__name__}", flush=True)
        return "訂位助理暫時忙碌中，請稍後再傳一次。"
    except APIError as error:
        if error.code == 504:
            print(f"[GEMINI] deadline_exceeded {type(error).__name__}", flush=True)
            return "訂位助理暫時忙碌中，請稍後再傳一次。"
        print(f"[GEMINI] request_failed {type(error).__name__}: {error}", flush=True)
        return "目前無法處理訂位訊息，請稍後再試。"
    except Exception as error:
        print(f"[GEMINI] processing_failed {type(error).__name__}: {error}", flush=True)
        return "目前無法處理訂位訊息，請稍後再試。"

    extracted = _supplement_contact_from_message(extracted, text)
    updated_draft = merge_draft(draft, extracted)
    if updated_draft["date"] is not None and not is_valid_date(updated_draft["date"]):
        updated_draft["date"] = None
    if updated_draft["time"] is not None and not is_service_time(updated_draft["time"]):
        updated_draft["time"] = None
        reply = "不好意思，營業時間為 11:30～14:30 及 17:00～20:00，請重新選擇訂位時間。"
        updated_history.append({"role": "assistant", "content": reply})
        save_reservation_draft(user_id, updated_draft, updated_history[-20:])
        return reply
    if is_complete_reservation_draft(updated_draft):
        try:
            fields = validate_reservation_fields(updated_draft)
        except ValueError as error:
            print(f"[RESERVATION] validation_failed: {error}", flush=True)
            reply = f"{error} 請重新提供訂位資料。"
            save_reservation_draft(user_id, empty_draft(), updated_history[-20:])
            return reply
        reply = _book_or_waitlist(user_id, fields)
        if reply.startswith("訂位成功"):
            with database_connection() as connection:
                connection.execute(
                    "DELETE FROM reservation_drafts WHERE user_id = ?", (user_id,)
                )
        return reply

    reply = format_incomplete_reply(updated_draft)
    updated_history.append({"role": "assistant", "content": reply})
    save_reservation_draft(user_id, updated_draft, updated_history[-20:])
    return reply


def _format_waitlist_record(record: dict[str, Any]) -> str:
    rank = None
    queue = waitlist_queues.get(_slot_key(record), deque())
    if record["waitlist_code"] in queue:
        rank = list(queue).index(record["waitlist_code"]) + 1
    rank_text = (
        f"目前候補順位：第 {rank} 位"
        if rank is not None
        else "目前候補順位：保留中"
    )
    expiry = f"，保留至 {record['hold_expires_at']}" if record.get("hold_expires_at") else ""
    return (
        f"候補編號：{record['waitlist_code']}；{record['date']} {record['time']}，"
        f"{record['party_size']} 位（{record['table_type']} 人桌），"
        f"{record['contact']}，狀態：{record['status']}，"
        f"{rank_text}{expiry}。"
    )


def _parse_structured_booking(text: str) -> dict[str, Any] | None:
    match = re.fullmatch(
        r"訂位\s+(\d{1,4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2})\s+"
        r"(\d{1,2}:\d{2})\s+(\d+)\s*人\s+(.+?)\s+(09[\d\-\s]{8,})",
        text,
    )
    if not match:
        return None
    date_value, time_value, size_value, name, phone = match.groups()
    if "/" in date_value:
        month, day_value = map(int, date_value.split("/"))
        date_value = f"2026-{month:02d}-{day_value:02d}"
    party_size = int(size_value)
    return {
        "date": date_value,
        "time": time_value,
        "party_size": party_size,
        "contact": f"{name.strip()} {normalize_phone(phone)}",
    }


def _book_or_waitlist(
    user_id: str,
    fields: dict[str, Any],
    check_duplicate: bool = True,
) -> str:
    ensure_structures_current()
    fields = validate_reservation_fields(fields)
    phone = phone_from_contact(fields["contact"])
    if check_duplicate:
        duplicate = _find_duplicate(phone, fields)
        if duplicate:
            pending_duplicate[user_id] = fields
            duplicate_code = duplicate.get("reservation_code") or duplicate.get("waitlist_code")
            return (
                f"這支電話在 {format_month_day(duplicate['date'])} 已有 {duplicate['time']} 的訂位"
                f"（{duplicate_code}，{duplicate['party_size']} 人），和這次 "
                f"{fields['time']} 的時間重疊，請問是重複訂位嗎？要再訂一筆請回覆"
                "『確認』；不需要請回覆『取消』。"
            )
    table_type = table_type_for_party(fields["party_size"])
    if len(_active_usage(fields["date"], fields["time"], table_type)) >= 6:
        pending_waitlist[user_id] = fields
        return "此時段桌位已滿，要不要登記候補？請回覆『候補』或『取消』。"
    record = _persist_reservation(user_id, fields)
    with database_connection() as connection:
        connection.execute("DELETE FROM reservation_drafts WHERE user_id = ?", (user_id,))
    return (
        f"訂位成功！訂位編號：{record['id']}（{record['reservation_code']}）\n"
        f"日期：{fields['date']}\n時間：{fields['time']}\n"
        f"用餐人數：{fields['party_size']} 位\n聯絡方式：{fields['contact']}"
    )


def set_simulated_time(value: datetime) -> None:
    global simulated_now
    ensure_structures_current()
    simulated_now = value.replace(second=0, microsecond=0)
    _persist_state("simulated_now", simulated_now.isoformat(timespec="minutes"))
    process_due_items()


@app.get("/admin", response_class=HTMLResponse)
async def admin_page() -> str:
    return ADMIN_HTML


@app.get("/api/reservations")
async def api_list_reservations(
    reservation_date: str | None = Query(default=None, alias="date"),
    status: str | None = None,
) -> list[dict[str, Any]]:
    if reservation_date and not is_valid_date(reservation_date):
        raise HTTPException(status_code=422, detail="date 須為 YYYY-MM-DD")
    if status and status not in RESERVATION_STATUSES:
        raise HTTPException(status_code=422, detail="無效的訂位狀態")
    return list_reservations(reservation_date, status)


@app.post("/api/reservations", status_code=201)
async def api_create_reservation(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        fields = validate_reservation_fields(payload)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    user_id = payload.get("user_id", "admin")
    if not isinstance(user_id, str) or not user_id.strip():
        raise HTTPException(status_code=422, detail="user_id 必須是非空文字")
    ensure_structures_current()
    duplicate = _find_duplicate(phone_from_contact(fields["contact"]), fields)
    if duplicate:
        raise HTTPException(status_code=409, detail="此電話已有重疊的訂位或候補")
    table_type = table_type_for_party(fields["party_size"])
    if len(_active_usage(fields["date"], fields["time"], table_type)) >= 6:
        raise HTTPException(status_code=409, detail="此時段桌位已滿")
    try:
        record = _persist_reservation(user_id.strip(), fields)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return record


@app.patch("/api/reservations/{reservation_id}")
async def api_update_reservation(
    reservation_id: int, payload: dict[str, Any]
) -> dict[str, Any]:
    allowed = set(RESERVATION_FIELDS) | {"status"}
    if not payload or set(payload) - allowed:
        raise HTTPException(status_code=422, detail="請提供有效的訂位欄位")
    ensure_structures_current()
    code = reservation_code(reservation_id)
    existing = reservations_by_id.get(code)
    if existing is None:
        raise HTTPException(status_code=404, detail="找不到此訂位")
    updated = dict(existing)
    updated.update(payload)
    if updated["status"] not in RESERVATION_STATUSES:
        raise HTTPException(status_code=422, detail="無效的訂位狀態")
    try:
        fields = validate_reservation_fields(updated)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if updated["status"] == "已取消" and existing["status"] != "已取消":
        cancelled = cancel_reservation_by_code(code)
        return {key: value for key, value in cancelled.items() if key != "phone"}
    updated_type = table_type_for_party(fields["party_size"])
    if (
        (fields["date"], fields["time"], updated_type)
        != (existing["date"], existing["time"], existing["table_type"])
        and len(_active_usage(fields["date"], fields["time"], updated_type)) >= 6
    ):
        raise HTTPException(status_code=409, detail="此時段桌位已滿")
    phone = phone_from_contact(fields["contact"])
    with database_connection() as connection:
        connection.execute(
            """
            UPDATE reservations
            SET date = ?, time = ?, party_size = ?, contact = ?, status = ?,
                table_type = ?, phone = ?
            WHERE id = ?
            """,
            (
                fields["date"],
                fields["time"],
                fields["party_size"],
                fields["contact"],
                updated["status"],
                updated_type,
                phone,
                reservation_id,
            ),
        )
    rebuild_structures_from_db()
    return {key: value for key, value in reservations_by_id[code].items() if key != "phone"}


@app.delete("/api/reservations/{reservation_id}")
async def api_delete_reservation(reservation_id: int) -> dict[str, str]:
    ensure_structures_current()
    existing = reservations_by_id.get(reservation_code(reservation_id))
    if existing is None:
        raise HTTPException(status_code=404, detail="找不到此訂位")
    if existing["status"] == "已確認":
        _next_waitlist(_slot_key(existing))
    with database_connection() as connection:
        cursor = connection.execute(
            "DELETE FROM reservations WHERE id = ?", (reservation_id,)
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="找不到此訂位")
    rebuild_structures_from_db()
    return {"status": "deleted"}


@app.get("/api/state")
async def api_get_state() -> dict[str, Any]:
    ensure_structures_current()
    return {
        "simulated_now": simulated_now.isoformat(sep=" ", timespec="minutes"),
        "bonus_hold_mode": BONUS_HOLD_MODE,
    }


@app.put("/api/time")
async def api_set_time(payload: dict[str, Any]) -> dict[str, str]:
    value = payload.get("simulated_now")
    try:
        target = datetime.strptime(value, "%Y-%m-%d %H:%M")
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=422, detail="simulated_now 格式須為 YYYY-MM-DD HH:MM"
        ) from error
    set_simulated_time(target)
    return {"simulated_now": simulated_now.isoformat(sep=" ", timespec="minutes")}


@app.patch("/api/settings")
async def api_update_settings(payload: dict[str, Any]) -> dict[str, bool]:
    global BONUS_HOLD_MODE
    ensure_structures_current()
    value = payload.get("bonus_hold_mode")
    if not isinstance(value, bool):
        raise HTTPException(status_code=422, detail="bonus_hold_mode 必須是布林值")
    BONUS_HOLD_MODE = value
    _persist_state("bonus_hold_mode", "true" if value else "false")
    return {"bonus_hold_mode": BONUS_HOLD_MODE}


@app.get("/api/overview")
async def api_overview(reservation_date: str = Query(alias="date")) -> list[dict[str, Any]]:
    if not is_valid_date(reservation_date):
        raise HTTPException(status_code=422, detail="date 須為 YYYY-MM-DD")
    ensure_structures_current()
    result = []
    for slot_time in ("12:00", "18:00", "18:30"):
        counts = {}
        holds = []
        for size in (2, 4):
            records = _active_usage(reservation_date, slot_time, size)
            counts[str(size)] = len(records)
            holds.extend(
                item for item in records
                if item.get("status") == "保留中"
            )
        result.append(
            {
                "date": reservation_date,
                "time": slot_time,
                "table_usage": counts,
                "holds": [
                    {
                        "name": _contact_name(item["contact"]),
                        "expires_at": item["hold_expires_at"],
                        "table_type": item["table_type"],
                    }
                    for item in holds
                ],
            }
        )
    return result


@app.get("/api/waitlists")
async def api_list_waitlists(reservation_date: str | None = Query(default=None, alias="date")) -> list[dict[str, Any]]:
    ensure_structures_current()
    records = []
    for record in waitlist_by_id.values():
        if reservation_date and record["date"] != reservation_date:
            continue
        queue = waitlist_queues.get(_slot_key(record), deque())
        rank = list(queue).index(record["waitlist_code"]) + 1 if record["waitlist_code"] in queue else None
        records.append({**record, "rank": rank, "name": _contact_name(record["contact"])})
    return sorted(records, key=lambda item: (item["date"], item["time"], item["id"]))


@app.post("/api/waitlists/{waitlist_code}/reply")
async def api_waitlist_reply(waitlist_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    reply = payload.get("reply")
    if reply not in ("確認", "放棄"):
        raise HTTPException(status_code=422, detail="reply 須為「確認」或「放棄」")
    ensure_structures_current()
    record = waitlist_by_id.get(waitlist_code.upper())
    if not record:
        raise HTTPException(status_code=404, detail="找不到此候補")
    if reply == "確認":
        reservation = confirm_waitlist_hold(waitlist_code.upper())
        if reservation is None:
            raise HTTPException(status_code=409, detail="候補保留已逾時或不在保留狀態")
        return {key: value for key, value in reservation.items() if key != "phone"}
    cancelled = cancel_waitlist_by_code(waitlist_code.upper())
    if cancelled is None:
        raise HTTPException(status_code=409, detail="候補不在保留狀態")
    return {key: value for key, value in cancelled.items() if key != "phone"}


@app.get("/api/notifications")
async def api_list_notifications() -> list[dict[str, Any]]:
    with database_connection() as connection:
        rows = connection.execute(
            "SELECT id, simulated_at, user_id, name, phone, message "
            "FROM notifications ORDER BY simulated_at DESC, id DESC"
        ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/reset")
async def api_reset() -> dict[str, str]:
    global simulated_now
    with database_connection() as connection:
        connection.execute("DELETE FROM reservations")
        connection.execute("DELETE FROM waitlists")
        connection.execute("DELETE FROM notifications")
        connection.execute("DELETE FROM reservation_drafts")
        connection.execute("DELETE FROM sqlite_sequence WHERE name IN ('reservations','waitlists','notifications')")
        connection.execute(
            "INSERT INTO app_state(key, value) VALUES ('simulated_now', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (DEFAULT_SIMULATED_NOW.isoformat(timespec="minutes"),),
        )
    pending_waitlist.clear()
    pending_duplicate.clear()
    simulated_now = DEFAULT_SIMULATED_NOW
    rebuild_structures_from_db()
    return {"status": "cleared"}


def reply_to_line(reply_token: str, text: str) -> None:
    access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    if not access_token:
        raise RuntimeError("尚未設定 LINE_CHANNEL_ACCESS_TOKEN")
    configuration = Configuration(access_token=access_token)
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[TextMessage(text=text)],
            )
        )


def push_to_line(user_id: str, text: str) -> None:
    access_token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
    if not access_token:
        raise RuntimeError("尚未設定 LINE_CHANNEL_ACCESS_TOKEN")
    configuration = Configuration(access_token=access_token)
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).push_message(
            PushMessageRequest(to=user_id, messages=[TextMessage(text=text)])
        )


@app.on_event("startup")
async def startup_rebuild_structures() -> None:
    rebuild_structures_from_db()


@app.post("/callback")
async def callback(
    request: Request,
    signature: str | None = Header(default=None, alias="X-Line-Signature"),
) -> dict[str, str]:
    print("[LINE] webhook_received", flush=True)
    channel_secret = os.getenv("LINE_CHANNEL_SECRET")
    if not channel_secret:
        raise HTTPException(status_code=500, detail="尚未設定 LINE_CHANNEL_SECRET")

    body = await request.body()
    if not signature or not verify_line_signature(body, signature, channel_secret):
        raise HTTPException(status_code=400, detail="Invalid signature")
    print("[LINE] signature_verified", flush=True)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as error:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from error
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        raise HTTPException(status_code=400, detail="Invalid webhook events")

    for event in events:
        if not isinstance(event, dict) or event.get("type") != "message":
            continue
        message = event.get("message")
        source = event.get("source")
        reply_token = event.get("replyToken")
        if (
            not isinstance(message, dict)
            or message.get("type") != "text"
            or not isinstance(source, dict)
            or not isinstance(source.get("userId"), str)
            or not isinstance(message.get("text"), str)
            or not isinstance(reply_token, str)
        ):
            continue
        print("[LINE] text_message_received; dispatching_to_worker", flush=True)
        reply_text = await asyncio.to_thread(
            process_text_message, source["userId"], message["text"]
        )
        print("[LINE] reply_started", flush=True)
        try:
            await asyncio.to_thread(reply_to_line, reply_token, reply_text)
        except Exception as error:
            print(f"[LINE] reply_failed {type(error).__name__}: {error}", flush=True)
        print("[LINE] reply_completed", flush=True)

    return {"status": "ok"}


ADMIN_HTML = r"""<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>餐廳訂位管理</title>
  <style>
    :root{font-family:system-ui,-apple-system,"Noto Sans TC",sans-serif;color:#253047;background:#f4f6fb}
    *{box-sizing:border-box}body{margin:0}header{background:#243b53;color:white;padding:25px max(24px,calc((100% - 1180px)/2))}
    header h1{margin:0;font-size:25px}header p{margin:6px 0 0;color:#d9e2ec}
    main{max-width:1180px;margin:26px auto;padding:0 20px}.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:16px;margin-bottom:22px}
    .card,.panel{background:white;border:1px solid #e4e9f2;border-radius:12px;box-shadow:0 3px 12px #2530470a}
    .card{padding:18px 20px}.card span{font-size:14px;color:#68778d}.card strong{display:block;font-size:29px;margin-top:8px;color:#243b53}
    .panel{padding:20px;margin-bottom:20px}.panel h2{font-size:18px;margin:0 0 16px}
    .filters,.form-grid{display:flex;align-items:end;gap:12px;flex-wrap:wrap}
    label{display:grid;gap:6px;font-size:13px;color:#526174;flex:1;min-width:145px}
    input,select{width:100%;height:39px;border:1px solid #cbd4e1;border-radius:7px;padding:0 10px;background:white;color:#253047;font:inherit}
    button{border:0;border-radius:7px;background:#276749;color:white;padding:10px 14px;font:inherit;font-weight:600;cursor:pointer}
    button:hover{filter:brightness(.94)}button.secondary{background:#526174}button.danger{background:#b83232}
    .table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;white-space:nowrap}th,td{text-align:left;padding:12px 10px;border-bottom:1px solid #e8edf4;font-size:14px}
    th{color:#526174;font-weight:600;background:#f8fafd}td.actions{display:flex;gap:7px}td.actions button{padding:7px 9px;font-size:12px}
    .status{display:inline-block;border-radius:20px;padding:4px 9px;background:#e6f4ea;color:#276749;font-size:12px}
    .status.cancelled{background:#fde8e8;color:#9b2c2c}.status.seated{background:#e8efff;color:#354da1}
    #message{margin:10px 0 0;color:#9b2c2c;min-height:20px;font-size:14px}.empty{text-align:center;color:#718096;padding:25px}
    .time-display{font-size:30px;font-weight:800;color:#243b53}.quick-times,.slot-grid{display:flex;gap:10px;flex-wrap:wrap;margin-top:12px}
    .slot{flex:1;min-width:190px;background:#f8fafd;border:1px solid #e4e9f2;border-radius:10px;padding:14px}
    .slot strong{display:block;font-size:20px;margin-bottom:8px}.hold-note{color:#9b2c2c;font-size:13px}
    .toggle{display:flex;align-items:center;gap:8px}.toggle input{width:auto;height:auto}
    @media(max-width:650px){main{padding:0 12px}.cards{gap:8px}.card{padding:13px 10px}.card strong{font-size:23px}.card span{font-size:12px}.panel{padding:15px}}
  </style>
</head>
<body>
  <header><h1>餐廳訂位管理</h1><p>查看每日訂位、更新狀態或建立新訂位</p></header>
  <main>
    <section class="panel">
      <h2>目前模擬時間</h2>
      <div id="simulated-now" class="time-display">載入中</div>
      <div class="filters">
        <label>自訂時間<input id="time-input" type="datetime-local"></label>
        <button id="set-time" type="button">設定時間</button>
        <label class="toggle"><input id="hold-mode" type="checkbox"> 加分保留模式</label>
        <button id="clear-data" type="button" class="danger">一鍵清空全部測試資料</button>
      </div>
      <div class="quick-times">
        <button type="button" data-time="2026-12-24 11:00">2026-12-24 11:00</button>
        <button type="button" data-time="2026-12-24 17:00">17:00</button>
        <button type="button" data-time="2026-12-24 17:30">17:30</button>
        <button type="button" data-time="2026-12-24 17:41">17:41</button>
      </div>
    </section>
    <section class="panel">
      <h2>時段桌位總覽</h2>
      <div class="filters"><label>切換日期<input id="dashboard-date" type="date" value="2026-12-24"></label>
        <button id="dashboard-refresh" type="button" class="secondary">更新總覽</button></div>
      <div id="slot-overview" class="slot-grid"></div>
    </section>
    <section class="cards" aria-label="今日統計">
      <div class="card"><span>今日訂位組數</span><strong id="groups">0</strong></div>
      <div class="card"><span>今日總人數</span><strong id="people">0</strong></div>
      <div class="card"><span>待入座組數</span><strong id="waiting">0</strong></div>
    </section>
    <section class="panel">
      <h2>訂位清單</h2>
      <div class="filters">
        <label>訂位日期<input id="filter-date" type="date"></label>
        <label>訂位狀態<select id="filter-status"><option value="">全部狀態</option><option>已確認</option><option>已入座</option><option>已取消</option></select></label>
        <button id="refresh" type="button" class="secondary">重新整理</button>
      </div>
      <p id="message" role="status"></p>
      <div class="table-wrap"><table>
        <thead><tr><th>編號</th><th>日期</th><th>時間</th><th>人數</th><th>聯絡方式</th><th>狀態</th><th>操作</th></tr></thead>
        <tbody id="reservation-list"><tr><td colspan="7" class="empty">載入中…</td></tr></tbody>
      </table></div>
    </section>
    <section class="panel">
      <h2>手動新增訂位</h2>
      <form id="create-form" class="form-grid">
        <label>訂位日期<input name="date" type="date" required></label>
        <label>訂位時間<input name="time" type="time" min="11:30" max="20:00" required></label>
        <label>用餐人數<input name="party_size" type="number" min="1" step="1" required></label>
        <label>姓名或電話<input name="contact" type="text" required></label>
        <button type="submit">新增訂位</button>
      </form>
    </section>
    <section class="panel"><h2>候補與保留名單</h2><div class="table-wrap"><table>
      <thead><tr><th>候補編號</th><th>順位</th><th>姓名</th><th>電話</th><th>時段</th><th>桌型</th><th>狀態</th><th>操作</th></tr></thead>
      <tbody id="waitlist-list"></tbody></table></div></section>
    <section class="panel"><h2>通知紀錄</h2><div class="table-wrap"><table>
      <thead><tr><th>模擬時間</th><th>對象</th><th>電話</th><th>訊息內容</th></tr></thead>
      <tbody id="notification-list"></tbody></table></div></section>
  </main>
  <script>
    const list = document.getElementById("reservation-list");
    const message = document.getElementById("message");
    const esc = value => String(value).replace(/[&<>"']/g, ch =>
      ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
    async function request(url, options) {
      const response = await fetch(url, options);
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "操作失敗");
      return data;
    }
    async function refresh() {
      message.textContent = "";
      try {
        const all = await request("/api/reservations");
        const today = new Date().toLocaleDateString("sv-SE", {timeZone:"Asia/Taipei"});
        const todays = all.filter(item => item.date === today);
        document.getElementById("groups").textContent = todays.length;
        document.getElementById("people").textContent = todays.reduce((sum,item) => sum + item.party_size, 0);
        document.getElementById("waiting").textContent = todays.filter(item => item.status === "已確認").length;
        const params = new URLSearchParams();
        const dateValue = document.getElementById("filter-date").value;
        const statusValue = document.getElementById("filter-status").value;
        if (dateValue) params.set("date", dateValue);
        if (statusValue) params.set("status", statusValue);
        const rows = await request("/api/reservations?" + params.toString());
        list.innerHTML = rows.length ? rows.map(item => {
          const statusClass = item.status === "已取消" ? "cancelled" : item.status === "已入座" ? "seated" : "";
          return `<tr><td>${item.id}</td><td>${esc(item.date)}</td><td>${esc(item.time)}</td>
            <td>${item.party_size}</td><td>${esc(item.contact)}</td>
            <td><span class="status ${statusClass}">${esc(item.status)}</span></td>
            <td class="actions">
              ${item.status !== "已入座" && item.status !== "已取消" ? `<button data-action="已入座" data-id="${item.id}">已入座</button>` : ""}
              ${item.status !== "已取消" ? `<button class="secondary" data-action="已取消" data-id="${item.id}">已取消</button>` : ""}
              <button class="danger" data-delete="${item.id}">刪除</button>
            </td></tr>`;
        }).join("") : '<tr><td colspan="7" class="empty">目前沒有符合條件的訂位</td></tr>';
      } catch (error) {
        message.textContent = error.message;
      }
    }
    list.addEventListener("click", async event => {
      const button = event.target.closest("button");
      if (!button || button.dataset.cancelReservation) return;
      try {
        if (button.dataset.delete) {
          if (!confirm("確定刪除此訂位紀錄？")) return;
          await request("/api/reservations/" + button.dataset.delete, {
            method:"DELETE", headers:{"Content-Type":"application/json"}
          });
        } else if (button.dataset.action) {
          await request("/api/reservations/" + button.dataset.id, {
            method:"PATCH", headers:{"Content-Type":"application/json"},
            body:JSON.stringify({status:button.dataset.action})
          });
        }
        await refresh();
        await dashboardRefresh();
      } catch (error) { message.textContent = error.message; }
    });
    document.getElementById("refresh").addEventListener("click", async () => {
      await refresh();
      await dashboardRefresh();
    });
    document.getElementById("filter-date").addEventListener("change", async event => {
      document.getElementById("dashboard-date").value = event.target.value || "2026-12-24";
      await refresh();
      await dashboardRefresh();
    });
    document.getElementById("filter-status").addEventListener("change", refresh);
    document.getElementById("create-form").addEventListener("submit", async event => {
      event.preventDefault();
      const form = event.currentTarget;
      const data = Object.fromEntries(new FormData(form));
      data.party_size = Number(data.party_size);
      try {
        await request("/api/reservations", {
          method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)
        });
        form.reset();
        await refresh();
        await dashboardRefresh();
        message.style.color = "#276749";
        message.textContent = "訂位已新增";
        setTimeout(() => { message.style.color = ""; message.textContent = ""; }, 3000);
      } catch (error) {
        message.style.color = "#9b2c2c";
        message.textContent = error.message;
      }
    });
  </script>
  <script>
    const dashEsc = value => String(value ?? "").replace(/[&<>"']/g, ch =>
      ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
    const dashRequest = async (url, options) => {
      const response = await fetch(url, options);
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "操作失敗");
      return data;
    };
    async function dashboardRefresh() {
      const date = document.getElementById("dashboard-date").value;
      const [state, slots, reservations, waitlists, notifications] = await Promise.all([
        dashRequest("/api/state"),
        dashRequest("/api/overview?date=" + encodeURIComponent(date)),
        dashRequest("/api/reservations?date=" + encodeURIComponent(date)),
        dashRequest("/api/waitlists?date=" + encodeURIComponent(date)),
        dashRequest("/api/notifications")
      ]);
      document.getElementById("simulated-now").textContent = state.simulated_now;
      document.getElementById("hold-mode").checked = state.bonus_hold_mode;
      document.getElementById("slot-overview").innerHTML = slots.map(slot =>
        `<div class="slot"><strong>${dashEsc(slot.date)} ${dashEsc(slot.time)}</strong>
          <div>2 人桌 ${slot.table_usage["2"]}/6　4 人桌 ${slot.table_usage["4"]}/6</div>
          ${slot.holds.map(hold => `<div class="hold-note">保留給 ${dashEsc(hold.name)}（至 ${dashEsc(hold.expires_at.slice(11))}）</div>`).join("")}</div>`
      ).join("");
      const reservationBody = document.getElementById("reservation-list");
      document.getElementById("groups").textContent = reservations.length;
      document.getElementById("people").textContent =
        reservations.filter(item => item.status !== "已取消").reduce((sum,item) => sum + item.party_size, 0);
      document.getElementById("waiting").textContent =
        reservations.filter(item => item.status === "已確認").length;
      reservationBody.innerHTML = reservations.length ? reservations.map(item =>
        `<tr><td>${dashEsc(item.reservation_code || "R" + String(item.id).padStart(4,"0"))}</td>
          <td>${dashEsc(item.name || item.contact)}</td><td>${dashEsc(item.phone || "")}</td>
          <td>${dashEsc(item.date)} ${dashEsc(item.time)}</td><td>${item.party_size}</td><td>${item.table_type} 人桌</td>
          <td>${dashEsc(item.status)}</td><td class="actions">${item.status === "已確認" ?
            `<button class="danger" data-cancel-reservation="${item.id}">取消訂位</button>` : ""}</td></tr>`
      ).join("") : '<tr><td colspan="8" class="empty">目前沒有訂位</td></tr>';
      document.querySelector("#reservation-list").closest("table").querySelector("thead tr").innerHTML =
        "<th>編號</th><th>姓名</th><th>電話</th><th>日期時間</th><th>人數</th><th>桌型</th><th>狀態</th><th>操作</th>";
      document.getElementById("waitlist-list").innerHTML = waitlists.length ? waitlists.map(item =>
        `<tr><td>${dashEsc(item.waitlist_code)}</td><td>${item.rank ?? "—"}</td>
          <td>${dashEsc(item.name || item.contact)}</td><td>${dashEsc(item.phone)}</td>
          <td>${dashEsc(item.date)} ${dashEsc(item.time)}</td><td>${item.table_type} 人桌</td><td>${dashEsc(item.status)}${item.hold_expires_at ? "（至 " + dashEsc(item.hold_expires_at) + "）" : ""}</td>
          <td class="actions">${item.status === "保留中" ? `<button data-wait-reply="確認" data-code="${item.waitlist_code}">模擬回覆確認</button><button class="secondary" data-wait-reply="放棄" data-code="${item.waitlist_code}">模擬回覆放棄</button>` : ""}</td></tr>`
      ).join("") : '<tr><td colspan="8" class="empty">目前沒有候補</td></tr>';
      document.getElementById("notification-list").innerHTML = notifications.length ? notifications.map(item =>
        `<tr><td>${dashEsc(item.simulated_at)}</td><td>${dashEsc(item.name || item.user_id)}</td><td>${dashEsc(item.phone)}</td><td>${dashEsc(item.message)}</td></tr>`
      ).join("") : '<tr><td colspan="4" class="empty">尚無通知紀錄</td></tr>';
    }
    async function setDashboardTime(value) {
      await dashRequest("/api/time", {method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({simulated_now:value})});
      await dashboardRefresh();
    }
    document.getElementById("set-time").addEventListener("click", async () => {
      try { await setDashboardTime(document.getElementById("time-input").value.replace("T"," ")); }
      catch(error) { alert(error.message); }
    });
    document.querySelectorAll("[data-time]").forEach(button => button.addEventListener("click", async () => {
      try { await setDashboardTime(button.dataset.time); } catch(error) { alert(error.message); }
    }));
    document.getElementById("hold-mode").addEventListener("change", async event => {
      try { await dashRequest("/api/settings", {method:"PATCH",headers:{"Content-Type":"application/json"},body:JSON.stringify({bonus_hold_mode:event.target.checked})}); }
      catch(error) { alert(error.message); }
    });
    document.getElementById("clear-data").addEventListener("click", async () => {
      if (!confirm("確定清空所有訂位、候補與通知測試資料？")) return;
      try { await dashRequest("/api/reset", {method:"POST"}); await dashboardRefresh(); }
      catch(error) { alert(error.message); }
    });
    document.getElementById("dashboard-date").addEventListener("change", dashboardRefresh);
    document.getElementById("dashboard-refresh").addEventListener("click", dashboardRefresh);
    document.getElementById("waitlist-list").addEventListener("click", async event => {
      const button = event.target.closest("[data-wait-reply]");
      if (!button) return;
      try {
        await dashRequest(`/api/waitlists/${button.dataset.code}/reply`, {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({reply:button.dataset.waitReply})});
        await dashboardRefresh();
      } catch(error) { alert(error.message); }
    });
    document.getElementById("reservation-list").addEventListener("click", async event => {
      const button = event.target.closest("[data-cancel-reservation]");
      if (!button) return;
      try {
        await dashRequest("/api/reservations/" + button.dataset.cancelReservation, {method:"PATCH",headers:{"Content-Type":"application/json"},body:JSON.stringify({status:"已取消"})});
        await dashboardRefresh();
      } catch(error) { alert(error.message); }
    });
    dashboardRefresh().catch(error => { document.getElementById("message").textContent = error.message; });
  </script>
</body>
</html>"""


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("mainline:app", host="0.0.0.0", port=8000, reload=True)
