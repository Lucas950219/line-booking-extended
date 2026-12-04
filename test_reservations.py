from __future__ import annotations

import base64
from datetime import date, datetime, timedelta
import hmac
import json
from pathlib import Path
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from bot import create_app
from line_booking_menu import BookingMenu, handle_booking_text
from reservations import (
    NotificationEvent,
    parse_reservation,
    PromptReply,
    ReservationBook,
    SplitOffer,
    TAIPEI_TIME,
    TEST_PERSONAS,
)


def _reply_text(reply: str | PromptReply | BookingMenu | SplitOffer) -> str:
    if isinstance(reply, (PromptReply, BookingMenu, SplitOffer)):
        return reply.text
    return reply


class ExtendedLineBookingTests(unittest.TestCase):
    """End-to-end and unit tests strictly following https://sglin7222.github.io/line_booking.html."""

    def setUp(self):
        self.base_now = datetime(2026, 12, 4, 10, 0, tzinfo=TAIPEI_TIME)
        self.path = Path(__file__).resolve().parent / ".runtime" / f"extended-test-{uuid4().hex}.sqlite3"
        self.addCleanup(self.path.unlink, missing_ok=True)
        self.pushed_events: list[NotificationEvent] = []
        self.book = ReservationBook(self.path, push_callback=self.pushed_events.append)
        self.line_user = "U_TEST_SINGLE_LINE_ACCOUNT"

    def send(self, text: str, *, user_id: str | None = None, now: datetime | None = None) -> str:
        uid = user_id or self.line_user
        result = handle_booking_text(
            self.book,
            uid,
            f"evt-{uuid4().hex}",
            text,
            sent_on=(now or self.book.current_time()).date(),
        )
        return _reply_text(result)

    def test_strict_persona_table_and_parsing(self):
        self.assertEqual(len(TEST_PERSONAS), 9)
        self.assertEqual(TEST_PERSONAS["P01"], ("測試01", "0900-000-001"))
        self.assertEqual(TEST_PERSONAS["P09"], ("測試09", "0900-000-009"))

        for msg, expected_date, expected_time, people, name, phone in (
            ("訂位 12/24 18:00 2人 測試01 0900-000-001", date(2026, 12, 24), (18, 0), 2, "測試01", "0900000001"),
            ("訂位 2026/12/24 18:00 3人 測試02 0900-000-002", date(2026, 12, 24), (18, 0), 3, "測試02", "0900000002"),
            ("訂位 2026-12-24 18:30 4人 測試01 0900-000-001", date(2026, 12, 24), (18, 30), 4, "測試01", "0900000001"),
            ("P08 訂 12/24 18:00，2 人", date(2026, 12, 24), (18, 0), 2, "測試08", "0900000008"),
            ("日期：12/24 時間：12:00 人數：2 姓名：測試01 電話：0900-000-001", date(2026, 12, 24), (12, 0), 2, "測試01", "0900000001"),
        ):
            with self.subTest(msg=msg):
                req = parse_reservation(msg, today=self.base_now.date())
                self.assertEqual(req.start.date(), expected_date)
                self.assertEqual((req.start.hour, req.start.minute), expected_time)
                self.assertEqual((req.people, req.name, req.contact), (people, name, phone))

    def test_full_assignment_script_t01_to_t19_and_bonus_b1_b2(self):
        """Run T01 through T19 + Bonus T14/B1/B2 in exact assignment order."""
        # Start from simulated pre-test date 2026-12-04 10:00 (clean empty system)
        self.book.set_simulated_time(self.base_now)
        self.pushed_events.clear()

        # T01: P01 訂 12/24 18:00，2 人 -> 成立，配 2 人桌
        t01 = self.send("訂位 12/24 18:00 2人 測試01 0900-000-001")
        self.assertIn("訂位成功", t01)
        self.assertIn("R0001", t01)
        self.assertIn("2 人桌", t01)
        self.assertIn("測試01（P01）", t01)

        # T02: P02 訂 12/24 18:00，3 人 -> 成立，配 4 人桌
        t02 = self.send("訂位 12/24 18:00 3人 測試02 0900-000-002")
        self.assertIn("訂位成功", t02)
        self.assertIn("R0002", t02)
        self.assertIn("4 人桌", t02)

        # T03: P02 訂 12/24 15:00，2 人 -> 拒絕並說明營業時間
        t03 = self.send("訂位 12/24 15:00 2人 測試02 0900-000-002")
        self.assertIn("營業時間", t03)
        self.assertIn("11:30–14:30", t03)
        self.assertIn("17:00–20:00", t03)

        # T04: P03～P07 各訂 12/24 18:00，2 人（後台補登）-> 18:00 的 2 人桌 6/6
        seed_result = self.book.seed_t04_fill()
        self.assertEqual(len(seed_result["created"]), 5)
        ov_t04 = self.book.dashboard_overview(date(2026, 12, 24))
        slot_18 = next(s for s in ov_t04["slot_summary"] if s["time"] == "18:00")
        self.assertEqual((slot_18["small_used"], slot_18["small_total"]), (6, 6))
        self.assertEqual((slot_18["large_used"], slot_18["large_total"]), (1, 6))

        # T05: P08 訂 12/24 18:00，2 人 -> 客滿詢問候補 -> 回覆「候補」-> W001 第 1 位
        t05_ask = self.send("訂位 12/24 18:00 2人 測試08 0900-000-008")
        self.assertIn("2 人桌已客滿", t05_ask)
        self.assertIn("候補", t05_ask)
        t05_confirm = self.send("候補")
        self.assertIn("W001", t05_confirm)
        self.assertIn("第 1 位", t05_confirm)

        # T06: P09 訂 12/24 18:00，2 人 -> 客滿詢問候補 -> 回覆「候補」-> W002 第 2 位
        t06_ask = self.send("訂位 12/24 18:00 2人 測試09 0900-000-009")
        self.assertIn("2 人桌已客滿", t06_ask)
        t06_confirm = self.send("候補")
        self.assertIn("W002", t06_confirm)
        self.assertIn("第 2 位", t06_confirm)

        # T07: 查詢 P09 的候補編號 W002 -> 顯示第 2 位
        t07 = self.send("查詢 W002")
        self.assertIn("W002", t07)
        self.assertIn("第 2 位", t07)

        # T08: 查詢 P03 的訂位編號（X = R0003）-> 顯示 P03 的訂位內容
        t08 = self.send("查詢 R0003")
        self.assertIn("R0003", t08)
        self.assertIn("測試03（P03）", t08)
        self.assertIn("0900-000-003", t08)

        # T09: 查詢 0900-000-001 -> 列出 P01 的訂位
        t09 = self.send("查詢 0900-000-001")
        self.assertIn("R0001", t09)
        self.assertIn("測試01（P01）", t09)

        # T10: 查詢 R9999 -> 提示查無此訂位，不出錯
        t10 = self.send("查詢 R9999")
        self.assertIn("查無訂位編號 R9999", t10)

        # T11: P01 訂 12/24 18:30，4 人 -> 提出重複訂位疑問，回覆「取消」-> 不成立、4 人桌不變
        t11_ask = self.send("訂位 12/24 18:30 4人 測試01 0900-000-001")
        self.assertIn("R0001", t11_ask)
        self.assertIn("重疊", t11_ask)
        self.assertIn("確認", t11_ask)
        # While pending, table count MUST NOT increase!
        ov_pending = self.book.dashboard_overview(date(2026, 12, 24))
        slot_18_pending = next(s for s in ov_pending["slot_summary"] if s["time"] == "18:00")
        self.assertEqual(slot_18_pending["large_used"], 1)

        t11_cancel = self.send("取消")
        self.assertIn("不受影響", t11_cancel)
        ov_after_t11 = self.book.dashboard_overview(date(2026, 12, 24))
        self.assertEqual(len(ov_after_t11["reservations"]), 7)  # P01..P07 only

        # T12: 同 T11，這次回覆「確認」-> 成立第二筆訂位（R0008，18:30，4 人桌）
        t12_ask = self.send("訂位 12/24 18:30 4人 測試01 0900-000-001")
        self.assertIn("重疊", t12_ask)
        t12_confirm = self.send("確認")
        self.assertIn("訂位成功", t12_confirm)
        self.assertIn("R0008", t12_confirm)
        self.assertIn("18:30", t12_confirm)
        self.assertIn("4 人桌", t12_confirm)

        # T13: P01 訂 12/24 12:00，2 人 -> 不重疊，直接成立（R0009）不提問
        t13 = self.send("訂位 12/24 12:00 2人 測試01 0900-000-001")
        self.assertIn("訂位成功", t13)
        self.assertIn("R0009", t13)
        self.assertNotIn("重疊", t13)

        # T14 (加分版): 取消 X (R0003) -> P08 (W001) 收到 10 分鐘保留通知 -> 回覆「確認」-> 成立訂位 R0010
        self.pushed_events.clear()
        t14_cancel = self.send("取消 R0003")
        self.assertIn("R0003", t14_cancel)
        self.assertIn("W001", t14_cancel)
        self.assertEqual(len(self.pushed_events), 1)
        self.assertEqual(self.pushed_events[0].kind, "hold_offer")
        self.assertEqual(self.pushed_events[0].reference, "W001")
        self.assertIn("10 分鐘內", self.pushed_events[0].message)

        t14_confirm = self.send("確認")
        self.assertIn("候補遞補確認成功", t14_confirm)
        self.assertIn("R0010", t14_confirm)
        self.assertIn("測試08（P08）", t14_confirm)

        # T15: 查詢 P09 (W002) -> 變成「第 1 位」；網頁 18:00 2 人桌仍是 6/6
        t15 = self.send("查詢 W002")
        self.assertIn("第 1 位", t15)
        ov_t15 = self.book.dashboard_overview(date(2026, 12, 24))
        slot_18_t15 = next(s for s in ov_t15["slot_summary"] if s["time"] == "18:00")
        self.assertEqual((slot_18_t15["small_used"], slot_18_t15["small_total"]), (6, 6))

        # T16: 模擬時間設為 12/24 11:00 -> 只發 T13（R0009, 12:00）的提醒，18:00 不發
        self.pushed_events.clear()
        t16 = self.send("設定時間 2026-12-24 11:00")
        self.assertIn("2026-12-24 11:00", t16)
        self.assertIn("R0009", t16)
        self.assertEqual([ev.reference for ev in self.pushed_events], ["R0009"])

        # T17: 模擬時間設為 12/24 17:00 -> 18:00 的各筆（含 P08 的 R0010）發提醒；R0003 (X) 不發；P09 候補不發
        self.pushed_events.clear()
        t17 = self.send("設定時間 2026-12-24 17:00")
        self.assertIn("2026-12-24 17:00", t17)
        self.assertNotIn("R0003", t17)
        self.assertNotIn("W002", t17)
        self.assertNotIn("測試09", t17)
        self.assertIn("R0001", t17)
        self.assertIn("R0002", t17)
        self.assertIn("R0004", t17)
        self.assertIn("R0010", t17)
        # LINE-booked 18:00 bookings (R0001 P01, R0002 P02, R0010 P08) received LINE push!
        self.assertEqual({ev.reference for ev in self.pushed_events}, {"R0001", "R0002", "R0010"})
        # R0008 (18:30) must NOT fire yet!
        self.assertNotIn("R0008", t17)

        # T18: 模擬時間設為 12/24 17:30 -> 這時才發 T12（R0008, 18:30）的提醒
        self.pushed_events.clear()
        t18 = self.send("設定時間 2026-12-24 17:30")
        self.assertIn("R0008", t18)
        self.assertEqual([ev.reference for ev in self.pushed_events], ["R0008"])

        # T19: 網頁切到 12/24（顯示所有訂位、桌位使用與候補名單），切到 12/25（空）
        ov_1224 = self.book.dashboard_overview(date(2026, 12, 24))
        self.assertEqual(len(ov_1224["reservations"]), 9)  # R0001,2,4,5,6,7,8,9,10 (R0003 cancelled)
        self.assertEqual(len(ov_1224["waitlists"]), 1)
        self.assertEqual(ov_1224["waitlists"][0]["waitlist_id"], "W002")
        self.assertEqual(ov_1224["waitlists"][0]["position"], 1)

        ov_1225 = self.book.dashboard_overview(date(2026, 12, 25))
        self.assertEqual(ov_1225["reservations"], [])
        self.assertEqual(ov_1225["waitlists"], [])
        self.assertEqual(ov_1225["slot_summary"], [])

        # B1 (模擬時間 12/24 17:30): 取消 P04 (R0004) -> P09 (W002) 收到保留通知；網頁顯示保留給 P09；其他人訂不到
        self.pushed_events.clear()
        b1_cancel = self.send("取消 R0004")
        self.assertIn("R0004", b1_cancel)
        self.assertIn("W002", b1_cancel)
        self.assertEqual(len(self.pushed_events), 1)
        self.assertEqual(self.pushed_events[0].kind, "hold_offer")
        self.assertEqual(self.pushed_events[0].reference, "W002")
        self.assertIn("17:40", self.pushed_events[0].message)

        ov_b1 = self.book.dashboard_overview(date(2026, 12, 24))
        self.assertEqual(len(ov_b1["active_holds"]), 1)
        self.assertEqual(ov_b1["active_holds"][0]["persona"], "P09")
        slot_18_b1 = next(s for s in ov_b1["slot_summary"] if s["time"] == "18:00")
        self.assertEqual((slot_18_b1["small_used"], slot_18_b1["small_confirmed"], slot_18_b1["small_held"]), (6, 5, 1))
        held_chips = [t for t in slot_18_b1["tables"] if t["state"] == "held"]
        self.assertEqual(len(held_chips), 1)
        self.assertIn("保留給 測試09（P09）", held_chips[0]["label"])

        # Confirm another customer CANNOT steal the held table!
        b1_blocked = self.send("訂位 12/24 18:00 2人 測試03 0900-000-003")
        self.assertIn("2 人桌已客滿", b1_blocked)
        self.assertIn("保留中", b1_blocked)
        self.send("取消")  # Decline waitlist so queue stays empty for B2

        # B2: 模擬時間設為 17:41，P09 不回覆 -> P09 收到逾時通知；候補已空，桌位釋出 -> 2 人桌變 5/6
        self.pushed_events.clear()
        b2 = self.send("設定時間 2026-12-24 17:41")
        self.assertIn("保留逾時", b2)
        self.assertIn("W002", b2)
        self.assertEqual(len(self.pushed_events), 1)
        self.assertEqual(self.pushed_events[0].kind, "hold_timeout")
        self.assertEqual(self.pushed_events[0].reference, "W002")

        ov_b2 = self.book.dashboard_overview(date(2026, 12, 24))
        self.assertEqual(ov_b2["active_holds"], [])
        self.assertEqual(ov_b2["waitlists"], [])
        slot_18_b2 = next(s for s in ov_b2["slot_summary"] if s["time"] == "18:00")
        self.assertEqual((slot_18_b2["small_used"], slot_18_b2["small_total"]), (5, 6))

    def test_restart_rebuilds_queue_heaps_and_hash_tables_from_sqlite(self):
        self.book.set_simulated_time(self.base_now)
        # Fill 6 two-person tables at 18:00
        for idx in range(1, 7):
            code = f"P0{idx}"
            name, phone = TEST_PERSONAS[code]
            self.send(f"訂位 12/24 18:00 2人 {name} {phone}")
        # Queue P08 (W001) and P09 (W002)
        self.send("訂位 12/24 18:00 2人 測試08 0900-000-008")
        self.send("候補")
        self.send("訂位 12/24 18:00 2人 測試09 0900-000-009")
        self.send("候補")
        # Cancel R0001 -> W001 gets hold (10:00 -> 10:10), W002 stays #1 in queue
        self.send("取消 R0001")

        # Simulate full server restart by instantiating a brand new ReservationBook on the same SQLite file!
        restarted_pushes: list[NotificationEvent] = []
        restarted = ReservationBook(self.path, push_callback=restarted_pushes.append)

        self.assertTrue(restarted.is_simulated_time)
        self.assertIn("R0002", restarted.query("R0002"))
        self.assertIn("R0002", restarted.query("0900-000-002"))
        self.assertIn("第 1 位", restarted.query("W002"))
        self.assertIn("W001", restarted.index.active_holds_by_wid)

        # Advance time past W001's 10-minute expiry -> W001 expires AND cascades hold to W002!
        res = restarted.set_simulated_time(self.base_now + timedelta(minutes=11))
        kinds = [e["kind"] for e in res["triggered_events"]]
        self.assertEqual(kinds, ["hold_timeout", "hold_offer"])
        self.assertIn("W002", restarted.index.active_holds_by_wid)

        # Decline W002 -> table released
        decline_msg = restarted.decline_waitlist_hold(waitlist_id="W002")
        self.assertIn("桌位已釋出", decline_msg)
        ov = restarted.dashboard_overview(date(2026, 12, 24))
        slot_18 = next(s for s in ov["slot_summary"] if s["time"] == "18:00")
        self.assertEqual(slot_18["small_used"], 5)

    def test_duplicate_detection_against_existing_waitlist_and_separate_table_queues(self):
        self.book.set_simulated_time(self.base_now)
        # Fill all 6 two-person tables at 18:00
        for idx in range(1, 7):
            name, phone = TEST_PERSONAS[f"P0{idx}"]
            self.send(f"訂位 12/24 18:00 2人 {name} {phone}")
        # P08 joins 2-person waitlist
        self.send("訂位 12/24 18:00 2人 測試08 0900-000-008")
        self.assertIn("W001", self.send("候補"))

        # Feature ④: Same phone (P08) tries booking overlapping slot while waitlisted -> must ask!
        dup_wl = self.send("訂位 12/24 18:30 4人 測試08 0900-000-008")
        self.assertIn("W001", dup_wl)
        self.assertIn("重疊", dup_wl)
        self.assertIn("不受影響", self.send("取消"))

        # Separate 4-person queue check: fill all 6 four-person tables -> 4-person waitlist is independent of 2-person queue!
        for idx in range(1, 7):
            self.book.add_manual(f"large-{idx}", date(2026, 12, 24), "18:00", 4, f"0911-000-00{idx}", name=f"大桌{idx}")
        self.assertIn("4 人桌已客滿", self.send("訂位 12/24 18:00 4人 測試09 0900-000-009"))
        wl4 = self.send("候補")
        self.assertIn("第 1 位", wl4)  # Independent 4-person queue starts at #1 even though 2-person queue has W001!

    def test_dashboard_http_api_and_webhook_signature(self):
        secret = "test-channel-secret"
        app = create_app(
            secret,
            "",
            reservation_path=self.path,
            push_enabled=False,
            enable_background_ticker=False,
        )
        with TestClient(app) as client:
            # Root redirects to /dashboard/
            resp = client.get("/", follow_redirects=False)
            self.assertEqual(resp.status_code, 307)
            self.assertEqual(resp.headers["location"], "/dashboard/")

            # Dashboard page & local open API work out of the box without tokens
            self.assertEqual(client.get("/dashboard/").status_code, 200)
            res = client.get("/dashboard/reservations?day=2026-12-24")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["can_manage"])
            self.assertEqual(data["reservations"], [])

            # Seed T04 via HTTP API
            seed_resp = client.post("/dashboard/manage/seed-t04", json={})
            self.assertEqual(seed_resp.status_code, 200)
            self.assertEqual(len(seed_resp.json()["created"]), 5)

            # Set simulated time via HTTP API
            sim_resp = client.post("/dashboard/manage/sim-time", json={"datetime": "2026-12-24T17:00"})
            self.assertEqual(sim_resp.status_code, 200)
            self.assertEqual(len(sim_resp.json()["triggered_events"]), 5)

            # Reset via HTTP API
            reset_resp = client.post("/dashboard/manage/reset", json={})
            self.assertEqual(reset_resp.status_code, 200)
            self.assertEqual(client.get("/dashboard/reservations?day=2026-12-24").json()["reservations"], [])

            # Webhook signature verification
            body = json.dumps({"events": []}).encode("utf-8")
            bad = client.post("/webhook", content=body, headers={"x-line-signature": "bad"})
            self.assertEqual(bad.status_code, 401)
            sig = base64.b64encode(hmac.digest(secret.encode("utf-8"), body, "sha256")).decode("ascii")
            good = client.post("/webhook", content=body, headers={"x-line-signature": sig})
            self.assertEqual(good.status_code, 200)


if __name__ == "__main__":
    unittest.main()
