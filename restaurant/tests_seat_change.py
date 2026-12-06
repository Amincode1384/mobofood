# -*- coding: utf-8 -*-
"""
تست‌های «تغییر میز و صندلی سفارش فعال» توسط خود مشتری.

قواعدی که این تست‌ها تضمین می‌کنند:

1. تا وقتی سفارش به ستون «ارسال‌شده» نرسیده (و تحویل/رد نشده)، مشتری
   می‌تواند میز و صندلی سفارشش را عوض کند و همان سفارش به میز جدید
   منتقل می‌شود؛ داشبورد و پیگیری مشتری هم میز تازه را نشان می‌دهند.
2. بعد از «ارسال‌شده» (و همچنین در انتظار تأیید/تحویل‌شده/رد‌شده)
   تغییر میز به‌طور کامل ممنوع است.
3. میز جدید باید شمارهٔ معتبر، متفاوت از میز قبلی و صندلی‌هایش آزاد باشد.
4. تغییر فقط با توکن پیگیری همان سفارش انجام می‌شود.
5. تغییر میز، تایمر آماده‌سازی، موجودی غذا و بقیهٔ چرخهٔ سفارش را
   دست نمی‌زند و مقصد مأموریت ربات را هم به میز جدید منتقل می‌کند.
"""

import json
import uuid

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase

from .models import Category, Food, Mission, Order
from .order_security import TOKEN_HEADER

CREATE_ORDER_URL = "/api/create_order/"
ORDERS_URL = "/api/orders/"


class SeatChangeTests(TestCase):
    def setUp(self):
        cache.clear()

        self.category = Category.objects.create(name="غذای تست میز", icon="🍽")
        self.kabab = Food.objects.create(
            category=self.category,
            name="کباب",
            price=250000,
            stock=50,
            cooking_minutes=10,
        )

        staff, _ = User.objects.get_or_create(
            username="seat_change_staff", defaults={"is_staff": True}
        )
        self.staff_client = Client(enforce_csrf_checks=False)
        self.staff_client.force_login(staff)

    # ---------------------------------------------------------------
    # ابزارها
    # ---------------------------------------------------------------
    def place_order(self, table=3, seats=None, qty=1):
        seats = seats or [f"{table}-top"]
        payload = {
            "table": table,
            "seats": seats,
            "foods": [{"id": self.kabab.id, "qty": qty}],
            "idempotency_key": uuid.uuid4().hex,
        }
        response = Client().post(
            CREATE_ORDER_URL,
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        return body["order_id"], body["tracking_token"]

    def change_seat(self, order_id, token, table, seats):
        headers = {TOKEN_HEADER: token} if token else {}
        return Client().post(
            f"/api/orders/{order_id}/change-seat/",
            data=json.dumps({"table": table, "seats": seats}),
            content_type="application/json",
            headers=headers,
        )

    def dashboard_order(self, order_id):
        response = self.staff_client.get(ORDERS_URL)
        self.assertEqual(response.status_code, 200, response.content)
        for entry in response.json():
            if entry["id"] == order_id:
                return entry
        self.fail(f"order {order_id} not found on dashboard board")

    # ---------------------------------------------------------------
    # ۱. تغییر مجاز در آشپزخانه
    # ---------------------------------------------------------------
    def test_active_order_moves_to_new_table_and_seat(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        before = Order.objects.get(id=order_id)
        eta_before = before.eta_at
        stock_before = Food.objects.get(id=self.kabab.id).stock

        response = self.change_seat(order_id, token, 1, ["1-left"])
        self.assertEqual(response.status_code, 200, response.content)

        body = response.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["table"], 1)
        self.assertEqual(body["seats"], ["1-left"])
        self.assertIn("1", body["table_label"])

        order = Order.objects.get(id=order_id)
        self.assertEqual(str(order.table), "1")
        self.assertEqual(order.seats, "1-left")
        self.assertEqual(order.status, "cooking")

        # تایمر و موجودی دست‌نخورده می‌مانند
        self.assertEqual(order.eta_at, eta_before)
        self.assertEqual(Food.objects.get(id=self.kabab.id).stock, stock_before)

    def test_dashboard_shows_new_table_after_change(self):
        order_id, token = self.place_order(table=4, seats=["4-bottom"])
        self.assertEqual(str(self.dashboard_order(order_id)["table"]), "4")

        response = self.change_seat(order_id, token, 2, ["2-top"])
        self.assertEqual(response.status_code, 200, response.content)

        self.assertEqual(str(self.dashboard_order(order_id)["table"]), "2")

    def test_customer_tracking_shows_new_table(self):
        order_id, token = self.place_order(table=2, seats=["2-top"])
        self.change_seat(order_id, token, 3, ["3-right"])

        response = Client().get(
            f"/api/orders/{order_id}/", headers={TOKEN_HEADER: token}
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(str(response.json()["table"]), "3")

    def test_change_keeps_total_and_items(self):
        order_id, token = self.place_order(table=1, seats=["1-top"], qty=2)
        before = Order.objects.get(id=order_id)

        self.change_seat(order_id, token, 2, ["2-top"])

        after = Order.objects.get(id=order_id)
        self.assertEqual(after.total, before.total)
        self.assertEqual(after.items.count(), 1)
        self.assertEqual(after.items.first().quantity, 2)

    def test_cooking_order_can_move_and_mission_follows(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        Order.objects.filter(id=order_id).update(status="cooking")
        mission = Mission.objects.create(
            order_id=order_id,
            destination_table="3",
            status=Mission.STATUS_PENDING,
        )

        response = self.change_seat(order_id, token, 4, ["4-top"])
        self.assertEqual(response.status_code, 200, response.content)

        mission.refresh_from_db()
        self.assertEqual(mission.destination_table, "4")

        order = Order.objects.get(id=order_id)
        self.assertEqual(str(order.table), "4")

    # ---------------------------------------------------------------
    # ۲. ممنوعیت از «آمادهٔ ارسال» به بعد
    # ---------------------------------------------------------------
    def test_change_blocked_when_order_is_ready(self):
        """ورود به ستون «آمادهٔ ارسال» یعنی مقصد قطعی شده است."""
        order_id, token = self.place_order(table=3, seats=["3-top"])
        Order.objects.filter(id=order_id).update(status="ready")

        response = self.change_seat(order_id, token, 1, ["1-top"])
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "seat_change_blocked")

        order = Order.objects.get(id=order_id)
        self.assertEqual(str(order.table), "3")
        self.assertEqual(order.seats, "3-top")

    def test_change_blocked_when_order_is_sent(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        Order.objects.filter(id=order_id).update(status="sent")

        response = self.change_seat(order_id, token, 1, ["1-top"])
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "seat_change_blocked")

        order = Order.objects.get(id=order_id)
        self.assertEqual(str(order.table), "3")
        self.assertEqual(order.seats, "3-top")

    def test_change_blocked_when_awaiting_confirmation(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        Order.objects.filter(id=order_id).update(status="awaiting_confirmation")

        response = self.change_seat(order_id, token, 1, ["1-top"])
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "seat_change_blocked")

    def test_change_blocked_when_order_done(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        Order.objects.filter(id=order_id).update(status="done")

        response = self.change_seat(order_id, token, 1, ["1-top"])
        self.assertEqual(response.status_code, 409, response.content)

    def test_change_blocked_when_order_rejected(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        Order.objects.filter(id=order_id).update(status="rejected")

        response = self.change_seat(order_id, token, 1, ["1-top"])
        self.assertEqual(response.status_code, 409, response.content)

    def test_change_blocked_mission_destination_untouched(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        mission = Mission.objects.create(
            order_id=order_id,
            destination_table="3",
            status=Mission.STATUS_IN_PROGRESS,
        )
        Order.objects.filter(id=order_id).update(status="sent")

        self.change_seat(order_id, token, 1, ["1-top"])

        mission.refresh_from_db()
        self.assertEqual(mission.destination_table, "3")

    # ---------------------------------------------------------------
    # ۳. اعتبارسنجی درخواست
    # ---------------------------------------------------------------
    def test_same_table_is_rejected(self):
        order_id, token = self.place_order(table=2, seats=["2-top"])

        response = self.change_seat(order_id, token, 2, ["2-left"])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "same_table")

    def test_seats_must_belong_to_chosen_table(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])

        response = self.change_seat(order_id, token, 1, ["2-top"])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "seat_table_mismatch")

    def test_invalid_table_number_is_rejected(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])

        response = self.change_seat(order_id, token, 99, ["99-top"])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "table_out_of_range")

    def test_empty_seats_are_rejected(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])

        response = self.change_seat(order_id, token, 1, [])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "seat_required")

    def test_invalid_seat_key_is_rejected(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])

        response = self.change_seat(order_id, token, 1, ["1-middle"])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["code"], "seat_invalid")

    # ---------------------------------------------------------------
    # ۴. اشغال صندلی
    # ---------------------------------------------------------------
    def test_seat_taken_by_other_active_order_is_rejected(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        self.place_order(table=2, seats=["2-top"])

        # صندلی مستقیماً گرفته‌شده رد می‌شود
        response = self.change_seat(order_id, token, 2, ["2-top"])
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "seat_taken")

        # هر صندلی دیگر همان میز هم (کل میز مشغول است) رد می‌شود
        response = self.change_seat(order_id, token, 2, ["2-left"])
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "seat_taken")

        # صندلی روی میز آزاد پذیرفته می‌شود
        response = self.change_seat(order_id, token, 4, ["4-top"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Order.objects.get(id=order_id).seats, "4-top")

    def test_own_seats_are_not_a_conflict(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])
        self.place_order(table=1, seats=["1-top"])

        # میز ۳ خودش قبلاً همان صندلی را داشته؛ نباید مانع تغییر شود
        response = self.change_seat(order_id, token, 4, ["4-top"])
        self.assertEqual(response.status_code, 200, response.content)

    def test_old_seats_are_freed_after_change(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])

        self.change_seat(order_id, token, 1, ["1-top"])

        seats = Client().get("/api/seats/status/").json()["occupied"]
        self.assertIn("1-top", seats)
        self.assertNotIn("3-top", seats)

        # مشتری دیگری می‌تواند همان میز/صندلی قبلی را رزرو کند
        another_id, _ = self.place_order(table=3, seats=["3-top"])
        self.assertIsNotNone(another_id)

    # ---------------------------------------------------------------
    # ۵. امنیت
    # ---------------------------------------------------------------
    def test_reserve_seats_blocks_whole_table(self):
        # رزرو یک صندلی از میز ۱ باید کل میز ۱ را تا انقضا مشغول کند
        resp = Client().post(
            "/api/seats/reserve/",
            data=json.dumps({"client_id": "client-a", "seats": ["1-top"], "table": 1}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        # هر صندلی دیگر همان میز توسط مشتری دیگر رد می‌شود
        resp2 = Client().post(
            "/api/seats/reserve/",
            data=json.dumps({"client_id": "client-b", "seats": ["1-left"], "table": 1}),
            content_type="application/json",
        )
        self.assertEqual(resp2.status_code, 409, resp2.content)
        self.assertEqual(resp2.json()["code"], "seat_taken")

        # میز دیگر همچنان آزاد است
        resp3 = Client().post(
            "/api/seats/reserve/",
            data=json.dumps({"client_id": "client-b", "seats": ["2-top"], "table": 2}),
            content_type="application/json",
        )
        self.assertEqual(resp3.status_code, 200, resp3.content)

    def test_seats_status_reports_table_countdown(self):
        # زمان سنج رزرو باید برای کارت همان میز برگردد (نه میزهای دیگر)
        resp = Client().post(
            "/api/seats/reserve/",
            data=json.dumps({"client_id": "client-timer", "seats": ["1-top"], "table": 1}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

        data = Client().get("/api/seats/status/").json()
        self.assertIn("timers", data)
        self.assertIn("1", data["timers"])
        self.assertGreater(data["timers"]["1"], 0)
        self.assertLessEqual(data["timers"]["1"], 300)
        self.assertNotIn("2", data["timers"])

    def test_change_requires_tracking_token(self):
        order_id, _token = self.place_order(table=3, seats=["3-top"])

        response = self.change_seat(order_id, None, 1, ["1-top"])
        self.assertEqual(response.status_code, 404, response.content)

        self.assertEqual(str(Order.objects.get(id=order_id).table), "3")

    def test_token_of_another_order_cannot_move_it(self):
        first_id, _first_token = self.place_order(table=3, seats=["3-top"])
        second_id, second_token = self.place_order(table=1, seats=["1-top"])

        response = self.change_seat(first_id, second_token, 2, ["2-top"])
        self.assertEqual(response.status_code, 404, response.content)

        self.assertEqual(str(Order.objects.get(id=first_id).table), "3")

    def test_get_method_not_allowed(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])

        response = Client().get(
            f"/api/orders/{order_id}/change-seat/", headers={TOKEN_HEADER: token}
        )
        self.assertEqual(response.status_code, 405, response.content)

    def test_kitchen_api_token_is_not_accepted(self):
        order_id, token = self.place_order(table=3, seats=["3-top"])

        # توکن مشتری نباید اجازهٔ عملیات آشپزخانه بدهد
        response = self.staff_client.post(
            f"/api/orders/{order_id}/send/",
            data=json.dumps({}),
            content_type="application/json",
            headers={TOKEN_HEADER: token},
        )
        self.assertEqual(response.status_code, 403, response.content)
