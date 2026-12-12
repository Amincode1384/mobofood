# -*- coding: utf-8 -*-
"""
تستهای Timeout و Retry مأموریتها (آیتم ۵۳).

پوشش:
  * ارسالِ تأییدنشده مهلت `next_attempt_at` میگیرد (ROBOT_ACK_TIMEOUT_SECONDS).
  * سقف صفِ Timeout: مأموریتِ سررسیدشده با error_type=timeout به failed
    میرود و هیچ فرمان دوبارهای ارسال نمیشود (ارسال کورکورانه ممنوع).
  * مهلتِ هنوزنرسیده claim نمیشود.
  * گزارش دیرهنگام ربات پس از Timeout وضعیت واقعی را اصلاح میکند
    (با `late_ack` در SystemErrorLog)؛ گزارش با command_id اشتباه رد میشود.
  * Retry فقط برای خطاهای قابلتکرار (robot_disconnected/transport_error)
    با backoff زمانبندی میشود؛ `robot_timeout` هرگز retry نمیشود.
  * تلاش مجدد همان command_id قبلی را reuse میکند (idempotency آیتم ۵۳-D).

هیچ سختافزار یا Redis/Celery در کار نیست.
"""

from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.test import TestCase, override_settings
from django.utils import timezone

from restaurant import mission_queue, mission_statuses as ms
from restaurant.error_logs import SystemErrorLog
from restaurant.mission_dispatch import dispatch_mission
from restaurant.models import Mission, Order
from restaurant.robot_transport import (
    ChannelRobotTransport, InMemoryRobotTransport, set_robot_transport,
)
from RestaurantRobot.asgi import application

ROBOT_ID = "RBOT-01"
WS_TOKEN = "timeout-retry-token-2026"


def make_mission(table="4", status=ms.STATUS_PENDING, priority=0, robot=ROBOT_ID):
    order = Order.objects.create(table=table, total=100, status="ready")
    return Mission.objects.create(
        order=order, destination_table=table, robot_id=robot,
        status=status, priority=priority,
    )


class _CountingChannelTransport(ChannelRobotTransport):
    """ChannelRobotTransport که تعداد پخشهای واقعی را میشمارد."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.broadcasts = []

    def _broadcast(self, command, robot_id):
        self.broadcasts.append(
            (command.get("command_type"), str(command.get("command_id")))
        )
        return super()._broadcast(command, robot_id)


class AckDeadlineAndSweepTests(TestCase):
    def setUp(self):
        self.transport = _CountingChannelTransport()
        set_robot_transport(self.transport)
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    # 1) ارسال تأییدنشده → مهلت ack در دیتابیس ثبت میشود.
    def test_unconfirmed_send_sets_ack_deadline(self):
        mission = make_mission()
        result = mission_queue.run_once(transport=self.transport)
        self.assertTrue(result["success"], result)

        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_QUEUED)
        self.assertEqual(mission.ack_status, "pending")
        self.assertNotEqual(mission.last_command_id, "")
        self.assertIsNotNone(mission.next_attempt_at)

        delta = mission.next_attempt_at - timezone.now()
        # ROBOT_ACK_TIMEOUT_SECONDS پیشفرض ۵ ثانیه است.
        self.assertGreater(delta, timedelta(seconds=2))
        self.assertLessEqual(delta, timedelta(seconds=8))
        self.assertEqual(len(self.transport.broadcasts), 1)

    # 2) سررسیدِ مهلت بدون تأیید → failed + بدون هیچ ارسال دومی.
    @override_settings(ROBOT_RETRY_ENABLED=False)
    def test_sweep_times_out_without_resend(self):
        mission = make_mission()
        mission_queue.run_once(transport=self.transport)
        # مهلت را سررسیده میکنیم (شبیهسازی گذشت ROBOT_ACK_TIMEOUT_SECONDS).
        Mission.objects.filter(pk=mission.pk).update(
            next_attempt_at=timezone.now() - timedelta(seconds=1),
        )

        result = mission_queue.run_once(transport=self.transport)
        self.assertTrue(result.get("timed_out"), result)
        self.assertEqual(result["code"], "timeout")
        self.assertFalse(result["success"])

        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.error_type, "timeout")
        # برای تشخیص گزارش دیرهنگام Consumer به این فیلد نیاز دارد.
        self.assertEqual(mission.ack_status, "timeout")
        self.assertIsNotNone(mission.completed_at)
        # هیچ فرمان دومی پخش نشده است.
        self.assertEqual(len(self.transport.broadcasts), 1)
        self.assertEqual(
            SystemErrorLog.objects.filter(
                code="timeout", mission_uid=str(mission.mission_uid),
            ).count(), 1,
        )

    # 3) مهلت هنوز نرسیده → مأموریت claim نمیشود.
    def test_not_yet_due_deadline_is_not_claimed(self):
        mission = make_mission()
        mission_queue.run_once(transport=self.transport)
        mission.refresh_from_db()
        self.assertIsNotNone(mission.next_attempt_at)
        attempts_before = mission.attempts

        result = mission_queue.run_once(transport=self.transport)
        self.assertFalse(result["claimed"])

        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_QUEUED)
        self.assertEqual(mission.attempts, attempts_before)
        self.assertEqual(len(self.transport.broadcasts), 1)


class LateReportTests(TestCase):
    """گزارش دیرهنگام ربات پس از Timeout (آیتم ۵۳)."""

    def setUp(self):
        self.transport = _CountingChannelTransport()
        set_robot_transport(self.transport)
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    def _mission_timed_out_by_sweep(self, table="3"):
        """مأموریت واقعی که از مسیر صف ارسال و سپس timeout شده است."""
        mission = make_mission(table=table)
        mission_queue.run_once(transport=self.transport)
        Mission.objects.filter(pk=mission.pk).update(
            next_attempt_at=timezone.now() - timedelta(seconds=1),
        )
        result = mission_queue.run_once(transport=self.transport)
        self.assertTrue(result.get("timed_out"), result)
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.ack_status, "timeout")
        return mission

    def _report(self, *, command_id, status, mission_uid, event="status"):
        """یک گزارش ربات از طریق WebSocket واقعی ارسال و پاسخ را برمیگرداند."""

        async def run():
            comm = WebsocketCommunicator(
                application, f"/ws/robots/{ROBOT_ID}/?token={WS_TOKEN}",
            )
            connected, _ = await comm.connect(timeout=2)
            assert connected, "robot WS not connected"
            await comm.receive_json_from(timeout=2)  # connected event
            await comm.send_json_to({
                "event": event, "command_id": command_id,
                "mission_id": str(mission_uid), "status": status,
            })
            response = await comm.receive_json_from(timeout=2)
            await comm.disconnect()
            return response

        return async_to_sync(run)()

    @override_settings(ROBOT_API_TOKEN=WS_TOKEN)
    def test_late_report_after_timeout_resolves_mission(self):
        mission = self._mission_timed_out_by_sweep(table="4")
        command_id = mission.last_command_id
        self.assertTrue(command_id)

        response = self._report(
            command_id=command_id, status="completed",
            mission_uid=mission.mission_uid,
        )
        self.assertEqual(response.get("event"), "ack_received")
        self.assertEqual(response.get("mission_status"), ms.STATUS_COMPLETED)

        mission.refresh_from_db()
        # وضعیت واقعی جایگزِ وضعیت مصنوعیِ timeout شد.
        self.assertEqual(mission.status, ms.STATUS_COMPLETED)
        self.assertEqual(mission.ack_status, "acknowledged")
        self.assertEqual(mission.error_type, "")
        self.assertEqual(mission.error_message, "")
        self.assertTrue(
            SystemErrorLog.objects.filter(
                code="late_ack", mission_uid=str(mission.mission_uid),
            ).exists(),
            "late_ack باید در SystemErrorLog ثبت شود",
        )

    @override_settings(ROBOT_API_TOKEN=WS_TOKEN)
    def test_late_report_with_wrong_command_id_is_rejected(self):
        mission = self._mission_timed_out_by_sweep(table="4")
        response = self._report(
            command_id="11111111-2222-3333-4444-555555555555",
            status="completed",
            mission_uid=mission.mission_uid,
        )
        self.assertEqual(response.get("event"), "error")
        self.assertEqual(response.get("code"), "wrong_command_id")

        mission.refresh_from_db()
        # وضعیت خرابِ قبلی دستنخورده میماند.
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.error_type, "timeout")
        self.assertEqual(mission.ack_status, "timeout")


class RetryPolicyTests(TestCase):
    def setUp(self):
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    # 4) خطای قابلتکرار + Retry فعال → backoff زمانبندی میشود.
    @override_settings(
        ROBOT_RETRY_ENABLED=True,
        ROBOT_RETRY_MAX_ATTEMPTS=2,
        ROBOT_RETRY_BACKOFF_SECONDS=1,
        ROBOT_RETRY_BACKOFF_MULTIPLIER=2,
    )
    def test_retryable_error_schedules_backoff(self):
        broken = InMemoryRobotTransport(default_status="disconnected")
        set_robot_transport(broken)
        mission = make_mission()
        mission_queue.enqueue(mission)

        before = timezone.now()
        result = mission_queue.run_once(transport=broken)

        self.assertTrue(result.get("retry_scheduled"), result)
        self.assertEqual(result["code"], "robot_disconnected")
        self.assertFalse(result["success"])

        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_QUEUED)
        self.assertEqual(mission.error_type, "robot_disconnected")
        self.assertIsNotNone(mission.next_attempt_at)
        self.assertGreater(mission.next_attempt_at, before)
        self.assertLessEqual(
            mission.next_attempt_at, before + timedelta(seconds=5),
        )
        # فقط یک ارسال واقعی انجام شده است؛ تکرارِ بعدی پس از backoff.
        self.assertEqual(len(broken.sent_commands), 1)

    # 5) robot_timeout هرگز قابلتکرار نیست — حتی با Retry فعال.
    @override_settings(
        ROBOT_RETRY_ENABLED=True,
        ROBOT_RETRY_MAX_ATTEMPTS=5,
    )
    def test_robot_timeout_is_never_retried(self):
        slow = InMemoryRobotTransport(default_status="timeout")
        set_robot_transport(slow)
        mission = make_mission()
        mission_queue.enqueue(mission)

        result = mission_queue.run_once(transport=slow)

        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "robot_timeout")
        self.assertNotIn("retry_scheduled", result)

        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.error_type, "timeout")
        # هیچ ارسال دومی نباید انجام شده باشد.
        self.assertEqual(len(slow.sent_commands), 1)


class CommandIdReuseTests(TestCase):
    """Idempotency آیتم ۵۳-D: تلاش مجدد همان command_id قبلی."""

    def setUp(self):
        self.transport = _CountingChannelTransport()
        set_robot_transport(self.transport)
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    def test_unconfirmed_resend_reuses_command_id(self):
        mission = make_mission()
        first = dispatch_mission(
            mission_uid=mission.mission_uid, transport=self.transport,
        )
        self.assertEqual(first["command_status"], "sent")
        self.assertFalse(first["received"])

        # ارسالِ تأییدنشده: مأموریت در queued است و دوباره قابلارسال است.
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_QUEUED)

        second = dispatch_mission(
            mission_uid=mission.mission_uid, transport=self.transport,
        )
        # همان command_id reuse شد تا ربات دریافت تکراری را تشخیص دهد.
        self.assertEqual(second["command_id"], first["command_id"])
        self.assertFalse(second["idempotent_replay"])
        # فرمان دوباره پخش نشده است.
        self.assertEqual(len(self.transport.broadcasts), 1)
