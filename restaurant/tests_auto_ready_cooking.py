# -*- coding: utf-8 -*-
"""
تست‌های انتقال خودکار «در حال آماده‌سازی» → «آمادهٔ ارسال».

قاعدهٔ کار: جمع زمان آماده‌سازی سفارش = Σ (زمان هر غذا × تعداد).
وقتی این زمان تمام شود، سفارش بدون دکمه و بدون دخالت آشپز باید وارد
ستون «آمادهٔ ارسال» شود و مأموریت ربات به‌صورت Idempotent ساخته شود.
"""

import datetime

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from .models import Mission, Order, OrderItem
from .order_ready import advance_expired_cooking_orders, mark_order_ready

ORDERS_URL = "/api/orders/"


def make_order(*, eta_delta=datetime.timedelta(minutes=5), status="cooking", table="8"):
    """سفارش با زمان شروع پخت و مهلت مشخص (eta_delta منفی = زمان گذشته)."""
    now = timezone.now()
    order = Order.objects.create(
        table=table,
        total=100000,
        status=status,
        cooking_started_at=now,
        eta_at=now + eta_delta,
    )
    OrderItem.objects.create(
        order=order,
        name="کباب",
        quantity=2,
        price=50000,
        cooking_minutes=3,
    )
    return order


class AutoReadyTransitionTests(TestCase):
    def test_expired_cooking_order_moves_to_ready(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))

        changed = advance_expired_cooking_orders()

        self.assertEqual(changed, 1)
        order.refresh_from_db()
        self.assertEqual(order.status, "ready")
        # آماده شدن غذا به معنی تحویل نیست
        self.assertNotEqual(order.status, "done")

    def test_mission_is_created_once_on_auto_ready(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))

        advance_expired_cooking_orders()
        advance_expired_cooking_orders()

        missions = Mission.objects.filter(order=order)
        self.assertEqual(missions.count(), 1)
        self.assertEqual(missions.first().destination_table, "8")

    def test_order_with_time_left_stays_cooking(self):
        order = make_order(eta_delta=datetime.timedelta(minutes=5))

        changed = advance_expired_cooking_orders()

        self.assertEqual(changed, 0)
        order.refresh_from_db()
        self.assertEqual(order.status, "cooking")
        self.assertFalse(Mission.objects.filter(order=order).exists())

    def test_sent_orders_are_not_touched_by_auto_ready(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5), status="sent")

        advance_expired_cooking_orders()

        order.refresh_from_db()
        self.assertEqual(order.status, "sent")

    def test_mark_order_ready_ignores_non_cooking_orders(self):
        order = make_order(eta_delta=datetime.timedelta(minutes=5), status="ready")

        self.assertFalse(mark_order_ready(order))
        self.assertFalse(Mission.objects.filter(order=order).exists())


class KitchenApiAutoReadyTests(TestCase):
    def setUp(self):
        staff, _ = User.objects.get_or_create(
            username="auto_ready_staff", defaults={"is_staff": True}
        )
        self.client = Client(enforce_csrf_checks=False)
        self.client.force_login(staff)

    def test_orders_api_returns_expired_order_in_ready_column(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))

        response = self.client.get(ORDERS_URL)

        self.assertEqual(response.status_code, 200)
        payload = next(o for o in response.json() if o["id"] == order.id)
        self.assertEqual(payload["status"], "ready")
        order.refresh_from_db()
        self.assertEqual(order.status, "ready")
        self.assertTrue(Mission.objects.filter(order=order).exists())

    def test_orders_api_keeps_running_order_in_cooking(self):
        order = make_order(eta_delta=datetime.timedelta(minutes=5))

        response = self.client.get(ORDERS_URL)

        payload = next(o for o in response.json() if o["id"] == order.id)
        self.assertEqual(payload["status"], "cooking")

    def test_orders_api_reports_total_cooking_time_per_item(self):
        order = make_order(eta_delta=datetime.timedelta(minutes=5))

        response = self.client.get(ORDERS_URL)

        payload = next(o for o in response.json() if o["id"] == order.id)
        total = sum(
            i["cooking_minutes"] * i["quantity"] for i in payload["items"]
        )
        self.assertEqual(total, 6)
        self.assertIsNotNone(payload["eta_at"])
