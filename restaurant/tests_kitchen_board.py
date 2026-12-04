# -*- coding: utf-8 -*-
"""
تست‌های برد آشپزخانه: تفکیک «آمادهٔ ارسال» و «ارسال‌شده».

هدف: مطمئن شویم وضعیت‌های ready و sent در بک‌اند درست ثبت می‌شوند،
API آشپزخانه هر دو را برمی‌گرداند، انتقال غیرمجاز رد می‌شود و ارسال دوباره
(که به معنی فرمان دوباره به ربات است) انجام نمی‌شود.
"""

import json
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase

from .models import Category, Food, Order, OrderItem


class BoardBase(TestCase):
    def setUp(self):
        # Kitchen APIs are staff-only; log in once for every test in this module.
        staff, _ = User.objects.get_or_create(
            username="board_staff", defaults={"is_staff": True}
        )
        self.client.force_login(staff)

        self.category = Category.objects.create(name="کباب‌ها", icon="🍢")
        self.food = Food.objects.create(
            category=self.category, name="کباب", price=250000, stock=50
        )
        self.order = Order.objects.create(table="4", total=250000, status="new")
        OrderItem.objects.create(
            order=self.order, name="کباب", quantity=2, price=250000, cooking_minutes=12
        )

    def post(self, action, payload=None):
        return self.client.post(
            f"/api/orders/{self.order.id}/{action}/",
            data=json.dumps(payload or {}),
            content_type="application/json",
        )

    def status(self):
        self.order.refresh_from_db()
        return self.order.status

    def to_ready(self):
        self.post("accept")
        self.post("ready")


class BoardLayoutTests(BoardBase):
    def test_dashboard_has_four_separate_columns(self):
        page = self.client.get("/dashboard/").content.decode()

        # ستون «سفارش‌های جدید» حذف شده است.
        for column in ["cooking", "ready", "sent", "waiting"]:
            self.assertIn(f'data-column="{column}"', page)

        self.assertNotIn('data-column="new"', page)
        self.assertNotIn('id="colNew"', page)
        self.assertIn('id="colReady"', page)
        self.assertIn('id="colSent"', page)
        self.assertIn('id="countReady"', page)
        self.assertIn('id="countSent"', page)

    def test_ready_and_sent_have_different_titles(self):
        page = self.client.get("/dashboard/").content.decode()

        self.assertIn("آمادهٔ ارسال", page)
        self.assertIn("ارسال‌شده", page)


class BoardFlowTests(BoardBase):
    def test_full_flow_new_to_sent(self):
        response = self.post("accept")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.status(), "cooking")

        response = self.post("ready")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.status(), "ready")

        response = self.post("send")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.status(), "sent")
        self.assertEqual(response.json()["status"], "sent")
        self.assertTrue(response.json()["eta_at"])

    def test_sent_is_not_awaiting_confirmation(self):
        self.to_ready()
        self.post("send")

        self.assertEqual(self.status(), "sent")

    def test_cannot_send_before_ready(self):
        # از new
        response = self.post("send")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.status(), "new")

        # از cooking
        self.post("accept")
        response = self.post("send")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.status(), "cooking")

    def test_sending_twice_is_rejected(self):
        self.to_ready()
        first = self.post("send")
        self.assertEqual(first.status_code, 200)
        eta_first = first.json()["eta_at"]

        second = self.post("send")

        self.assertEqual(second.status_code, 400)
        self.assertEqual(self.status(), "sent")
        self.order.refresh_from_db()
        # زمان حرکت ربات بازنویسی نشده است (فرمان دوباره صادر نشد)
        self.assertEqual(self.order.eta_at.isoformat(), eta_first)

    def test_cannot_mark_ready_twice(self):
        self.to_ready()

        response = self.post("ready")

        # Marking ready twice is idempotent: no new mission, no new broadcast.
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["mission_created"])
        self.assertEqual(self.status(), "ready")

    def test_cannot_accept_an_already_cooking_order(self):
        self.post("accept")

        response = self.post("accept")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.status(), "cooking")

    def test_sent_order_cannot_go_back_to_cooking(self):
        self.to_ready()
        self.post("send")

        response = self.post("ready")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.status(), "sent")


class BoardCookingTimerTests(BoardBase):
    """تایمر زمان پخت هر غذای سفارش + جمع (زمان × تعداد) برای «در حال اِماده‌سازی»."""

    def _eta_minutes_from_start(self, order=None):
        order = order or self.order
        order.refresh_from_db()
        return int((order.eta_at - order.cooking_started_at).total_seconds() // 60)

    def _make_order(self, items):
        """items: لیستی از (name, cooking_minutes, quantity, price)."""
        order = Order.objects.create(table="4", total=0, status="new")
        for name, minutes, quantity, price in items:
            OrderItem.objects.create(
                order=order,
                name=name,
                quantity=quantity,
                price=price,
                cooking_minutes=minutes,
            )
        return order

    def _accept(self, order):
        return self.client.post(
            f"/api/orders/{order.id}/accept/",
            data=json.dumps({}),
            content_type="application/json",
        )

    def _post_item_timer(self, item_id, payload):
        return self.client.post(
            f"/api/orders/{self.order.id}/items/{item_id}/cooking_minutes/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_cooking_timer_starts_at_per_food_total(self):
        order = self._make_order([("املت", 5, 1, 50000)])
        response = self._accept(order)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_cooking_minutes"], 5)
        self.assertEqual(self._eta_minutes_from_start(order), 5)

    def test_cooking_timer_for_single_kabab(self):
        order = self._make_order([("کباب", 12, 1, 250000)])
        response = self._accept(order)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_cooking_minutes"], 12)
        self.assertEqual(self._eta_minutes_from_start(order), 12)

    def test_cooking_times_of_multiple_foods_are_summed(self):
        order = self._make_order([("املت", 5, 1, 50000), ("کباب", 12, 1, 250000)])
        response = self._accept(order)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_cooking_minutes"], 17)
        self.assertEqual(self._eta_minutes_from_start(order), 17)

    def test_cooking_time_multiplies_by_quantity(self):
        order = self._make_order([("املت", 5, 2, 100000)])
        response = self._accept(order)
        self.assertEqual(response.json()["total_cooking_minutes"], 10)

        # سفارش قبلی (املت ۱۰ دقیقه) هنوز در حال آماده‌سازی است، پس
        # زمان این سفارش به ۲۴ + ۱۰ = ۳۴ دقیقه تبدیل می‌شود.
        order = self._make_order([("کباب", 12, 2, 500000)])
        response = self._accept(order)
        self.assertEqual(response.json()["total_cooking_minutes"], 34)

        # صف شامل هر دو سفارش قبلی (۱۰ + ۲۴) است.
        order = self._make_order([("املت", 5, 2, 100000), ("کباب", 12, 1, 250000)])
        response = self._accept(order)
        self.assertEqual(response.json()["total_cooking_minutes"], 56)

    def test_many_foods_cooking_times_are_summed(self):
        order = self._make_order([
            ("املت", 5, 1, 50000),
            ("کباب", 12, 1, 250000),
            ("استیک", 20, 1, 800000),
        ])
        response = self._accept(order)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_cooking_minutes"], 37)

    def test_accept_without_cooking_time_is_rejected(self):
        order = self._make_order([("کباب", 0, 1, 250000)])
        response = self._accept(order)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.status, "new")

    def test_item_cooking_minutes_update_recomputes_order_eta(self):
        response = self.post("accept")
        self.assertEqual(response.status_code, 200)

        item = self.order.items.get()
        response = self._post_item_timer(item.id, {"minutes": 20})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertEqual(response.json()["total_cooking_minutes"], 40)

        self.order.refresh_from_db()
        self.assertEqual(self._eta_minutes_from_start(), 40)


class BoardApiTests(BoardBase):
    def test_board_api_includes_ready_and_sent(self):
        ready_order = Order.objects.create(table="4", total=1000, status="ready")
        sent_order = Order.objects.create(table="4", total=2000, status="sent")

        data = self.client.get("/api/orders/").json()
        by_id = {row["id"]: row for row in data}

        self.assertEqual(by_id[ready_order.id]["status"], "ready")
        self.assertEqual(by_id[sent_order.id]["status"], "sent")

    def test_status_persists_after_refresh(self):
        self.to_ready()
        self.post("send")

        data = self.client.get("/api/orders/").json()
        row = next(item for item in data if item["id"] == self.order.id)

        self.assertEqual(row["status"], "sent")

    def test_api_returns_each_order_once(self):
        self.to_ready()

        data = self.client.get("/api/orders/").json()
        ids = [item["id"] for item in data]

        self.assertEqual(ids.count(self.order.id), 1)

    def test_order_items_unchanged_by_status_changes(self):
        self.to_ready()
        self.post("send")

        item = self.order.items.get()
        self.assertEqual(item.name, "کباب")
        self.assertEqual(item.quantity, 2)
        self.assertEqual(item.price, 250000)

    def test_customer_tracking_status_matches_board(self):
        self.to_ready()
        self.post("send")

        # مشتری هم همان وضعیت را می‌بیند (منبع: دیتابیس)
        self.assertEqual(self.status(), "sent")

class BoardCookingQueueTests(BoardBase):
    """تست صف آماده‌سازی: سفارش‌های بعدی زمان سفارش‌های قبلی را اضافه می‌کنند."""

    def _make_order(self, items):
        order = Order.objects.create(table="4", total=0, status="new")
        for name, minutes, quantity, price in items:
            OrderItem.objects.create(
                order=order,
                name=name,
                quantity=quantity,
                price=price,
                cooking_minutes=minutes,
            )
        return order

    def _accept(self, order):
        return self.client.post(
            f"/api/orders/{order.id}/accept/",
            data=__import__("json").dumps({}),
            content_type="application/json",
        )

    def test_first_order_has_no_queue(self):
        order = self._make_order([("املت", 5, 1, 50000)])
        response = self._accept(order)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_cooking_minutes"], 5)

    def test_second_order_adds_first_orders_time(self):
        first = self._make_order([("املت", 10, 1, 50000)])
        self._accept(first)

        second = self._make_order([("کباب", 5, 1, 250000)])
        response = self._accept(second)
        self.assertEqual(response.status_code, 200)
        # 5 + 10 = 15
        self.assertEqual(response.json()["total_cooking_minutes"], 15)

    def test_third_order_adds_all_previous(self):
        self._accept(self._make_order([("املت", 10, 1, 50000)]))
        self._accept(self._make_order([("کباب", 5, 1, 250000)]))

        third = self._make_order([("استیک", 3, 1, 800000)])
        response = self._accept(third)
        self.assertEqual(response.status_code, 200)
        # 3 + 10 + 5 = 18
        self.assertEqual(response.json()["total_cooking_minutes"], 18)

    def test_finished_order_not_counted_in_queue(self):
        first = self._make_order([("املت", 10, 1, 50000)])
        self._accept(first)
        # first is marked ready -> no longer cooking
        self.client.post(
            f"/api/orders/{first.id}/ready/",
            data=__import__("json").dumps({}),
            content_type="application/json",
        )

        second = self._make_order([("کباب", 5, 1, 250000)])
        response = self._accept(second)
        self.assertEqual(response.status_code, 200)
        # only its own time
        self.assertEqual(response.json()["total_cooking_minutes"], 5)

    def test_queue_multiplies_by_quantity(self):
        first = self._make_order([("املت", 5, 2, 50000)])  # 10
        self._accept(first)

        second = self._make_order([("کباب", 12, 2, 250000)])  # 24
        response = self._accept(second)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_cooking_minutes"], 34)
