# -*- coding: utf-8 -*-
"""
تستهای Timeout و Retry (آیتم ۵۳) روی لایهٔ Channel — بدون سختافزار.

قرارداد:
  * ارسال در Channel هرگز مسدود نمیشود؛ ``ROBOT_ACK_TIMEOUT_SECONDS`` به‌صورت
    *مهلت* اعمال میشود (``next_attempt_at``).
  * پیش از سررسید مهلت، ارسال دوبارهٔ همان فرمان مسدود است (idempotency).
  * پس از سررسید مهلت و نبود تأیید: بدون Retry → ``failed`` با
    ``error_type=timeout`` و بدون ارسال مجدد؛ با Retry → همان فرمان دوباره
    پخش میشود (همان ``command_id`` تا ربات آن را تکراری تشخیص دهد).
  * مأموریتی که ربات تأیید کرده هرگز به‌عنوان timeout/crash شکست نمیخورد.
"""

import time
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from restaurant import mission_queue, mission_statuses as ms
from restaurant.models import Mission, Order
from restaurant.robot_transport import (
    ChannelRobotTransport, set_robot_transport,
)


def make_mission(table="4", status=ms.STATUS_PENDING, robot="RBOT-01"):
    order = Order.objects.create(table=table, total=100, status="ready")
    return Mission.objects.create(
        order=order, destination_table=table, robot_id=robot, status=status,
    )


@override_settings(ROBOT_ACK_TIMEOUT_SECONDS=0.2, ROBOT_RETRY_ENABLED=False)
class ChannelAckDeadlineTests(TestCase):
    def setUp(self):
        self.transport = ChannelRobotTransport()
        set_robot_transport(self.transport)
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    def _dispatch_once(self, broadcast, *, expire=False):
        mission = make_mission()
        mission_queue.enqueue(mission)
        if expire:
            # سررسید مهلت تأیید (زمان مجازی؛ بدون sleep).
            Mission.objects.filter(pk=mission.pk).update(
                next_attempt_at=timezone.now()
            )
        result = mission_queue.run_once(transport=self.transport)
        mission.refresh_from_db()
        return mission, result, broadcast.call_count

    def test_unconfirmed_send_records_ack_deadline(self):
        with mock.patch("restaurant.events.broadcast_robot_command") as broadcast:
            mission, result, sent = self._dispatch_once(broadcast)

        self.assertTrue(result["success"])
        self.assertEqual(sent, 1)
        # ارسالِ بدون تأیید: QUEUED + مهلت مشخص تا صف بتواند timeout را اعمال کند.
        self.assertEqual(mission.status, ms.STATUS_QUEUED)
        self.assertEqual(mission.ack_status, "pending")
        self.assertIsNotNone(mission.next_attempt_at)
        self.assertGreater(mission.next_attempt_at, timezone.now())
        self.assertTrue(mission.last_command_id)
        # پیش از سررسید مهلت قابل claim نیست (ارسال دوباره ممنوع).
        self.assertIsNone(mission_queue.claim_next())

    def test_deadline_without_ack_marks_timeout_and_never_resends(self):
        with mock.patch("restaurant.events.broadcast_robot_command") as broadcast:
            mission, _, _ = self._dispatch_once(broadcast)
            first_command = mission.last_command_id
            broadcast.reset_mock()

            Mission.objects.filter(pk=mission.pk).update(
                next_attempt_at=timezone.now()
            )
            result = mission_queue.run_once(transport=self.transport)
            mission.refresh_from_db()

        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "timeout")
        self.assertTrue(result["timed_out"])
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.error_type, "timeout")
        self.assertEqual(mission.ack_status, "timeout")
        self.assertIsNotNone(mission.completed_at)
        # بدون Retry هیچ فرمان دیگری پخش نمیشود (ممکن است به ربات رسیده باشد).
        self.assertEqual(broadcast.call_count, 0)
        self.assertEqual(mission.last_command_id, first_command)

    def test_mission_stays_failed_and_is_not_claimable_again(self):
        with mock.patch("restaurant.events.broadcast_robot_command") as broadcast:
            mission, _, _ = self._dispatch_once(broadcast)
            Mission.objects.filter(pk=mission.pk).update(
                next_attempt_at=timezone.now()
            )
            mission_queue.run_once(transport=self.transport)

        self.assertIsNone(mission_queue.claim_next())
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_FAILED)

    def test_acknowledged_mission_is_never_treated_as_stale(self):
        mission = make_mission(status=ms.STATUS_ASSIGNED)
        Mission.objects.filter(pk=mission.pk).update(
            ack_status="acknowledged",
            last_attempt_at=timezone.now() - timedelta(seconds=999),
        )
        recovered = mission_queue.recover_stale_claims()
        self.assertEqual(recovered, [])
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_ASSIGNED)


@override_settings(
    ROBOT_ACK_TIMEOUT_SECONDS=0.05,
    ROBOT_RETRY_ENABLED=True,
    ROBOT_RETRY_MAX_ATTEMPTS=3,
    ROBOT_RETRY_BACKOFF_SECONDS=0,
)
class ChannelRetryTests(TestCase):
    def setUp(self):
        self.transport = ChannelRobotTransport(timeout_seconds=0.05)
        set_robot_transport(self.transport)
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    def test_retry_resends_same_command_after_deadline(self):
        mission = make_mission()
        mission_queue.enqueue(mission)

        with mock.patch("restaurant.events.broadcast_robot_command") as broadcast:
            first = mission_queue.run_once(transport=self.transport)
            first_command = first["command_id"]
            self.assertEqual(broadcast.call_count, 1)

            # سررسید مهلت (guard) و سررسید مهلت صف.
            time.sleep(0.06)
            Mission.objects.filter(pk=mission.pk).update(
                next_attempt_at=timezone.now()
            )
            second = mission_queue.run_once(transport=self.transport)
            self.assertEqual(broadcast.call_count, 2)

        mission.refresh_from_db()
        self.assertTrue(second["success"])
        # همان command_id تا ربات دریافت تکراری را تشخیص دهد و دوباره اجرا نکند.
        self.assertEqual(second["command_id"], first_command)
        self.assertEqual(mission.last_command_id, first_command)
        self.assertEqual(mission.attempts, 2)
        # همچنان تأیید نشده؛ مهلت بعدی ثبت شده است.
        self.assertEqual(mission.ack_status, "pending")
        self.assertEqual(mission.status, ms.STATUS_QUEUED)
        self.assertGreater(mission.next_attempt_at, timezone.now())

    def test_retry_budget_exhaustion_ends_in_timeout(self):
        mission = make_mission()
        mission_queue.enqueue(mission)

        with mock.patch("restaurant.events.broadcast_robot_command") as broadcast:
            mission_queue.run_once(transport=self.transport)
            for _ in range(4):
                time.sleep(0.06)
                Mission.objects.filter(pk=mission.pk).update(
                    next_attempt_at=timezone.now()
                )
                mission_queue.run_once(transport=self.transport)
                mission.refresh_from_db()
                if mission.status == ms.STATUS_FAILED:
                    break

        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.error_type, "timeout")
        # ارسالهای مجاز: اولین تلاش + تلاشهای در چارچوب سهمیه.
        self.assertLessEqual(broadcast.call_count, 4)
        self.assertGreaterEqual(broadcast.call_count, 2)
        self.assertIsNone(mission_queue.claim_next())
