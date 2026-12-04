# -*- coding: utf-8 -*-
"""
تست‌های جریان جدید برد آشپزخانه:

- ستون «سفارش‌های جدید» حذف شده است.
- سفارش تازه بدون تأیید آشپزخانه مستقیم وارد «در حال آماده‌سازی» می‌شود،
  با تایمر آماده‌سازی و صف سفارش‌های قبلی.
- بقیهٔ چرخه (آمادهٔ ارسال → ارسال‌شده → تأیید تحویل) و موجودی/آیدمپوتنسی
  دست‌نخورده مانده‌اند.
"""

import json
import uuid

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase

from .models import Category, Food, Order, OrderItem
from .order_security import TOKEN_HEADER

CREATE_ORDER_URL = "/api/create_order/"


class AutoStartCookingTests(TestCase):
    def setUp(self):
        cache.clear()

        self.category = Category.objects.create(name="غذای جریان", icon="🍽")
        self.kabab = Food.objects.create(
            category=self.category,
            name="کباب",
            price=250000,
            stock=50,
            cooking_minutes=12,
        )
        self.omelet = Food.objects.create(
            category=self.category,
            name="املت",
            price=50000,
            stock=50,
            cooking_minutes=5,
        )

        staff, _ = User.objects.get_or_create(
            username="auto_start_staff", defaults={"is_staff": True}
        )
        self.staff_client = Client(enforce_csrf_checks=False)
        self.staff_client.force_login(staff)

        self.client = Client(enforce_csrf_checks=False)

    # helpers ---------------------------------------------------------
    def place_order(self, items, table=1, seat="T1-top"):
        """items: لیستی از (Food, quantity)."""
        payload = {
            "table": table,
            "seats": [seat],
            "foods": [{"id": food.id, "qty": qty} for food, qty in items],
            "idempotency_key": uuid.uuid4().hex,
        }
        return self.client.post(
            CREATE_ORDER_URL, data=json.dumps(payload), content_type="application/json"
        )

    def track(self, order_id, token):
        response = Client().get(
            f"/api/orders/{order_id}/", headers={TOKEN_HEADER: token}
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    # ---------------------------------------------------------------
    # ۱. ورود خودکار به آماده‌سازی
    # ---------------------------------------------------------------
    def test_new_order_goes_straight_to_cooking(self):
        response = self.place_order([(self.kabab, 1)])
        self.assertEqual(response.status_code, 200, response.content)

        body = response.json()
        self.assertEqual(body["status"], "cooking")
        self.assertEqual(body["total_cooking_minutes"], 12)

        order = Order.objects.get(id=body["order_id"])
        self.assertEqual(order.status, "cooking")
        self.assertIsNotNone(order.cooking_started_at)
        self.assertIsNotNone(order.eta_at)
        self.assertAlmostEqual(
            (order.eta_at - order.cooking_started_at).total_seconds(),
            12 * 60,
            delta=2,
        )

    def test_cooking_order_has_no_item_left_in_new_status(self):
        order_id = self.place_order([(self.omelet, 2)]).json()["order_id"]

        self.assertFalse(Order.objects.filter(id=order_id, status="new").exists())
        self.assertEqual(Order.objects.get(id=order_id).status, "cooking")

    def test_cooking_minutes_multiply_by_quantity(self):
        body = self.place_order([(self.omelet, 2), (self.kabab, 1)]).json()

        # 5×2 + 12×1 = 22
        self.assertEqual(body["total_cooking_minutes"], 22)

    def test_second_order_is_queued_behind_the_first(self):
        first = self.place_order([(self.kabab, 1)]).json()
        self.assertEqual(first["total_cooking_minutes"], 12)

        second = self.place_order([(self.omelet, 1)], table=2, seat="T2-top").json()

        # 5 (خودش) + 12 (سفارش در حال پخت) = 17
        self.assertEqual(second["total_cooking_minutes"], 17)

    def test_order_without_prep_time_still_enters_cooking(self):
        # غذا بدون زمان پخت نباید سفارش را از برد غیب کند.
        pasta = Food.objects.create(
            category=self.category,
            name="پاستا",
            price=80000,
            stock=10,
            cooking_minutes=0,
        )

        body = self.place_order([(pasta, 1)]).json()

        self.assertEqual(body["status"], "cooking")
        self.assertGreater(body["total_cooking_minutes"], 0)
        self.assertIsNotNone(Order.objects.get(id=body["order_id"]).eta_at)

    # ---------------------------------------------------------------
    # ۲. ستون‌های داشبورد
    # ---------------------------------------------------------------
    def test_dashboard_has_no_new_orders_column(self):
        page = self.staff_client.get("/dashboard/").content.decode("utf-8")

        self.assertNotIn('data-column="new"', page)
        self.assertNotIn('id="colNew"', page)
        self.assertNotIn("سفارش‌های جدید", page)

        # ستون آماده‌سازی با همان شناسه‌های قبلی سرجایش است.
        self.assertIn('data-column="cooking"', page)
        self.assertIn('id="colCooking"', page)
        self.assertIn("در حال آماده‌سازی", page)

    def test_new_order_appears_on_board_as_cooking(self):
        order_id = self.place_order([(self.kabab, 1)]).json()["order_id"]

        rows = self.staff_client.get("/api/orders/").json()
        row = next(item for item in rows if item["id"] == order_id)

        self.assertEqual(row["status"], "cooking")
        self.assertIsNotNone(row["cooking_started_at"])
        self.assertIsNotNone(row["eta_at"])

    def test_customer_tracking_shows_preparation_right_after_order(self):
        body = self.place_order([(self.kabab, 1)]).json()

        payload = self.track(body["order_id"], body["tracking_token"])

        self.assertEqual(payload["status"], "cooking")
        self.assertEqual(payload["status_label"], "غذای شما در حال آماده‌سازی است")
        current = [s for s in payload["steps"] if s["state"] == "current"]
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["key"], "cooking")
        self.assertLessEqual(payload["progress"], 40)

    # ---------------------------------------------------------------
    # ۳. عملکردهای قبلی نباید بشکنند
    # ---------------------------------------------------------------
    def test_accept_is_rejected_and_timer_unchanged(self):
        body = self.place_order([(self.kabab, 1)]).json()
        order = Order.objects.get(id=body["order_id"])
        eta_before = order.eta_at

        response = self.staff_client.post(
            f"/api/orders/{order.id}/accept/",
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, "cooking")
        self.assertEqual(order.eta_at, eta_before)

    def test_ready_and_send_chain_still_works(self):
        order_id = self.place_order([(self.kabab, 1)]).json()["order_id"]

        ready = self.staff_client.post(
            f"/api/orders/{order_id}/ready/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(ready.status_code, 200, ready.content)
        self.assertEqual(Order.objects.get(id=order_id).status, "ready")

        sent = self.staff_client.post(
            f"/api/orders/{order_id}/send/",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(sent.status_code, 200, sent.content)
        self.assertEqual(Order.objects.get(id=order_id).status, "sent")

    def test_stock_is_still_decreased_once(self):
        self.place_order([(self.kabab, 2)])

        self.kabab.refresh_from_db()
        self.assertEqual(self.kabab.stock, 48)

    def test_idempotent_replay_keeps_cooking_and_one_stock_deduction(self):
        payload = {
            "table": 3,
            "seats": ["T3-top"],
            "foods": [{"id": self.kabab.id, "qty": 1}],
            "idempotency_key": uuid.uuid4().hex,
        }
        first = self.client.post(
            CREATE_ORDER_URL, data=json.dumps(payload), content_type="application/json"
        )
        second = self.client.post(
            CREATE_ORDER_URL, data=json.dumps(payload), content_type="application/json"
        )

        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(first.json()["order_id"], second.json()["order_id"])

        order = Order.objects.get(id=first.json()["order_id"])
        self.assertEqual(order.status, "cooking")
        self.assertEqual(Order.objects.filter(seats="T3-top").count(), 1)
        self.kabab.refresh_from_db()
        self.assertEqual(self.kabab.stock, 49)

    def test_order_items_are_saved_with_menu_prep_time(self):
        order_id = self.place_order([(self.kabab, 1)]).json()["order_id"]

        item = OrderItem.objects.get(order_id=order_id)
        self.assertEqual(item.name, "کباب")
        self.assertEqual(item.quantity, 1)
        self.assertEqual(item.cooking_minutes, 12)
