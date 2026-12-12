# -*- coding: utf-8 -*-
"""
تست‌های انتقال خودکار «آمادهٔ ارسال» → «ارسال‌شده» با تاخیر ۲ دقیقه
و هماهنگی با صف ارسال (وقتی سفارشی در «ارسال‌شده» باشد، ready می‌ماند).
"""

import datetime

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from .models import Mission, Order, OrderItem
from .order_ready import (
    advance_expired_cooking_orders,
    advance_expired_ready_orders,
    schedule_next_ready_dispatch,
)

ORDERS_URL = "/api/orders/"


def make_order(*, eta_delta=datetime.timedelta(minutes=5), status="cooking", table="4"):
    now = timezone.now()
    order = Order.objects.create(
        table=table,
        total=100000,
        status=status,
        cooking_started_at=now,
        eta_at=now + eta_delta,
        auto_send_at=None,
    )
    OrderItem.objects.create(
        order=order,
        name="کباب",
        quantity=2,
        price=50000,
        cooking_minutes=3,
    )
    return order


class AutoDispatchReadyTests(TestCase):
    def test_ready_without_sent_schedules_two_minute_dispatch(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))

        changed = advance_expired_cooking_orders()

        self.assertEqual(changed, 1)
        order.refresh_from_db()
        self.assertEqual(order.status, "ready")
        self.assertIsNotNone(order.auto_send_at)
        # حدوداً ۲ دقیقه بعد
        delta = (order.auto_send_at - timezone.now()).total_seconds()
        self.assertGreater(delta, 90)
        self.assertLessEqual(delta, 125)

    def test_ready_with_sent_stays_waiting(self):
        make_order(status="sent", eta_delta=datetime.timedelta(minutes=5), table="1")
        cooking = make_order(eta_delta=datetime.timedelta(seconds=-5), table="4")

        changed = advance_expired_cooking_orders()

        self.assertEqual(changed, 1)
        cooking.refresh_from_db()
        self.assertEqual(cooking.status, "ready")
        self.assertIsNone(cooking.auto_send_at)

    def test_expired_ready_auto_dispatches_to_sent(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))

        advance_expired_cooking_orders()  # -> ready, auto_send_at ~ now+2min
        order.refresh_from_db()
        self.assertEqual(order.status, "ready")

        # منقضی کردن تایمر ارسال
        order.auto_send_at = timezone.now() - datetime.timedelta(seconds=5)
        order.save(update_fields=["auto_send_at"])

        changed = advance_expired_ready_orders()

        self.assertEqual(changed, 1)
        order.refresh_from_db()
        self.assertEqual(order.status, "sent")
        self.assertIsNone(order.auto_send_at)
        # فرمان واقعاً ارسال شد؛ «در حال حرکت» فقط با گزارش ربات ثبت می‌شود.
        self.assertTrue(
            Mission.objects.filter(order=order, status=Mission.STATUS_ASSIGNED).exists()
        )

    def test_ready_with_pending_dispatch_does_not_double_schedule(self):
        first = make_order(eta_delta=datetime.timedelta(seconds=-5), table="1")
        advance_expired_cooking_orders()  # first -> ready, auto_send_at set

        second = make_order(eta_delta=datetime.timedelta(seconds=-5), table="2")
        advance_expired_cooking_orders()  # second -> ready, but pending exists -> wait

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, "ready")
        self.assertEqual(second.status, "ready")
        self.assertIsNotNone(first.auto_send_at)
        self.assertIsNone(second.auto_send_at)

    def test_schedule_next_ready_when_slot_free(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))
        advance_expired_cooking_orders()  # ready + auto_send_at set
        order.refresh_from_db()
        # شبیه‌سازی «منتظر»: پاک کردن تایمر
        order.auto_send_at = None
        order.save(update_fields=["auto_send_at"])

        scheduled = schedule_next_ready_dispatch()

        self.assertEqual(scheduled, 1)
        order.refresh_from_db()
        self.assertIsNotNone(order.auto_send_at)

    def test_schedule_does_nothing_when_sent_exists(self):
        make_order(status="sent", eta_delta=datetime.timedelta(minutes=5), table="1")
        order = make_order(eta_delta=datetime.timedelta(seconds=-5), table="2")
        advance_expired_cooking_orders()  # ready, but sent exists -> wait
        order.refresh_from_db()
        self.assertIsNone(order.auto_send_at)

        scheduled = schedule_next_ready_dispatch()
        self.assertEqual(scheduled, 0)
        order.refresh_from_db()
        self.assertIsNone(order.auto_send_at)

    def test_schedule_does_nothing_when_pending_dispatch_exists(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))
        advance_expired_cooking_orders()  # ready + auto_send_at set
        # یک ready منتظر دیگر
        waiting = make_order(eta_delta=datetime.timedelta(seconds=-5), table="2")
        advance_expired_cooking_orders()
        waiting.refresh_from_db()
        self.assertIsNone(waiting.auto_send_at)

        scheduled = schedule_next_ready_dispatch()
        self.assertEqual(scheduled, 0)


class KitchenApiAutoDispatchTests(TestCase):
    def setUp(self):
        staff, _ = User.objects.get_or_create(
            username="auto_dispatch_staff", defaults={"is_staff": True}
        )
        self.client = Client(enforce_csrf_checks=False)
        self.client.force_login(staff)

    def test_orders_api_auto_dispatches_expired_ready(self):
        order = make_order(eta_delta=datetime.timedelta(seconds=-5))
        advance_expired_cooking_orders()
        order.refresh_from_db()
        order.auto_send_at = timezone.now() - datetime.timedelta(seconds=5)
        order.save(update_fields=["auto_send_at"])

        response = self.client.get(ORDERS_URL)

        self.assertEqual(response.status_code, 200)
        payload = next(o for o in response.json() if o["id"] == order.id)
        self.assertEqual(payload["status"], "sent")
        order.refresh_from_db()
        self.assertEqual(order.status, "sent")

    def test_orders_api_keeps_waiting_ready_when_sent_exists(self):
        make_order(status="sent", eta_delta=datetime.timedelta(minutes=5), table="1")
        cooking = make_order(eta_delta=datetime.timedelta(seconds=-5), table="2")

        response = self.client.get(ORDERS_URL)

        self.assertEqual(response.status_code, 200)
        payload = next(o for o in response.json() if o["id"] == cooking.id)
        self.assertEqual(payload["status"], "ready")
        self.assertIsNone(payload["auto_send_at"])
