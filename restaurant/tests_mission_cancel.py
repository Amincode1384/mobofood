# -*- coding: utf-8 -*-
"""
تستهای لغو مأموریت (آیتم ۴۷).

پوشش: لغو pending/queued بدون فرمان ربات، لغو assigned/in_progress با فرمان
CANCEL استاندارد، لغو تکراری idempotent، رد لغو توسط ربات، لغوِ تأییدنشده
(نامشخص)، و بستهشدن روزنهٔ replay بعد از لغو.
"""

import json

from asgiref.sync import async_to_sync, sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from restaurant import mission_queue, mission_statuses as ms
from restaurant.mission_cancel import CancelError, cancel_mission
from restaurant.mission_dispatch import (
    DispatchError, MissionNotDispatchableError, dispatch_mission,
)
from restaurant.models import Mission, Order
from restaurant.robot_transport import (
    CommandOutcome, ChannelRobotTransport, InMemoryRobotTransport,
    RobotTransport, set_robot_transport,
)
from RestaurantRobot.asgi import application

User = get_user_model()

WS_TOKEN = "cancel-ws-token-2026"


def _staff_client():
    user, _ = User.objects.get_or_create(
        username="cancel_test_staff", defaults={"is_staff": True},
    )
    client = Client()
    client.force_login(user)
    return client


def _mission(status, *, table="20", robot="RBOT-01"):
    order = Order.objects.create(table=table, total=100, status="ready")
    return Mission.objects.create(
        order=order, destination_table=table, status=status, robot_id=robot,
    )


class _BaseFakeTransport(RobotTransport):
    """transport شبیهسازیشده با رفتار قابل تنظیم برای فرمان لغو."""

    def __init__(self, *, cancel_received=True, cancel_accepted=True,
                 move_accepted=True):
        self.cancel_received = cancel_received
        self.cancel_accepted = cancel_accepted
        self.move_accepted = move_accepted
        self.cancel_commands = []
        self.sent_commands = []
        self._outcomes = {}
        self._cancel_outcomes = {}

    def send_move_command(self, command, *, mission_uid, robot_id):
        self.sent_commands.append(command)
        outcome = CommandOutcome(
            command["command_id"],
            "accepted" if self.move_accepted else "rejected",
            received=True, accepted=self.move_accepted,
        )
        self._outcomes[str(mission_uid)] = outcome
        return outcome

    def send_cancel_command(self, command, *, mission_uid, robot_id):
        self.cancel_commands.append(command)
        outcome = CommandOutcome(
            command["command_id"],
            "accepted" if self.cancel_accepted else "rejected",
            received=self.cancel_received, accepted=self.cancel_accepted,
        )
        if self.cancel_received:
            self._cancel_outcomes[str(mission_uid)] = outcome
        return outcome

    def acknowledge(self, *, command_id, robot_id, status,
                    error_code=None, error_message=None):
        return CommandOutcome(
            command_id, status,
            received=status in ("accepted", "received", "completed"),
            accepted=status in ("accepted", "received", "completed"),
            error_code=error_code, error_message=error_message,
        )

    def outcome_for(self, mission_uid):
        return self._outcomes.get(str(mission_uid))

    def cancel_outcome_for(self, mission_uid):
        return self._cancel_outcomes.get(str(mission_uid))

    def record_cancel_outcome(self, mission_uid, outcome):
        self._cancel_outcomes[str(mission_uid)] = outcome


class CancelServiceTests(TestCase):
    def setUp(self):
        self.transport = InMemoryRobotTransport()
        set_robot_transport(self.transport)
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    # 1) pending → لغو سریع، بدون فرمان ربات
    def test_cancel_pending_is_local(self):
        mission = _mission(ms.STATUS_PENDING)
        result = cancel_mission(mission_uid=mission.mission_uid, reason="انصراف")
        mission.refresh_from_db()

        self.assertTrue(result["success"])
        self.assertTrue(result["confirmed"])
        self.assertEqual(mission.status, ms.STATUS_CANCELLED)
        self.assertEqual(mission.cancel_status, "confirmed")
        self.assertEqual(mission.cancel_reason, "انصراف")
        self.assertEqual(mission.error_message, "انصراف")
        self.assertIsNotNone(mission.completed_at)
        self.assertIsNotNone(mission.cancel_confirmed_at)
        self.assertEqual(self.transport.cancel_commands, [])

    # 2) queued → از صف حذف و لغو میشود
    def test_cancel_queued_removes_from_queue(self):
        mission = _mission(ms.STATUS_QUEUED)
        mission_queue.enqueue_pending()
        cancel_mission(mission_uid=mission.mission_uid, reason="لیست انتظار")
        mission.refresh_from_db()

        self.assertEqual(mission.status, ms.STATUS_CANCELLED)
        self.assertIsNone(mission_queue.claim_next())
        self.assertEqual(
            mission_queue.ordered_queryset().filter(pk=mission.pk).count(), 0,
        )

    # 3) assigned → فرمان CANCEL استاندارد ارسال و پذیرش میشود
    def test_cancel_assigned_sends_standard_cancel_command(self):
        mission = _mission(ms.STATUS_ASSIGNED)
        result = cancel_mission(mission_uid=mission.mission_uid, reason="تغییر میز")
        mission.refresh_from_db()

        self.assertEqual(len(self.transport.cancel_commands), 1)
        command = self.transport.cancel_commands[0]
        self.assertEqual(command["command_type"], "CANCEL")
        self.assertEqual(command["destination_id"], "")
        self.assertEqual(command["robot_id"], "RBOT-01")
        self.assertEqual(command["mission_id"], str(mission.mission_uid))

        self.assertEqual(mission.status, ms.STATUS_CANCELLED)
        self.assertEqual(mission.cancel_status, "confirmed")
        self.assertEqual(mission.cancel_command_id, command["command_id"])
        self.assertTrue(result["robot_command_sent"])

    # 4) in_progress → همان رفتار لغو با فرمان ربات
    def test_cancel_in_progress(self):
        mission = _mission(ms.STATUS_IN_PROGRESS)
        cancel_mission(mission_uid=mission.mission_uid)
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_CANCELLED)
        self.assertEqual(len(self.transport.cancel_commands), 1)

    # 5) لغو تکراری → idempotent، بدون فرمان دوم
    def test_repeat_cancel_is_idempotent(self):
        mission = _mission(ms.STATUS_ASSIGNED)
        first = cancel_mission(mission_uid=mission.mission_uid, reason="اول")
        second = cancel_mission(mission_uid=mission.mission_uid, reason="دوم")

        self.assertTrue(second["success"])
        self.assertTrue(second.get("idempotent_cancel"))
        # علت و زمان لغوِ اول حفظ میشود.
        self.assertEqual(second["reason"], "اول")
        mission.refresh_from_db()
        self.assertEqual(mission.cancel_reason, "اول")
        self.assertEqual(len(self.transport.cancel_commands), 1)
        self.assertTrue(first["success"])

    # 6) مأموریت نهایی → 409
    def test_completed_mission_cannot_be_cancelled(self):
        mission = _mission(ms.STATUS_COMPLETED)
        with self.assertRaises(CancelError) as ctx:
            cancel_mission(mission_uid=mission.mission_uid)
        self.assertEqual(ctx.exception.code, "mission_not_cancellable")
        self.assertEqual(ctx.exception.http_status, 409)
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_COMPLETED)
        self.assertEqual(self.transport.cancel_commands, [])

    def test_failed_mission_cannot_be_cancelled(self):
        mission = _mission(ms.STATUS_FAILED)
        with self.assertRaises(CancelError) as ctx:
            cancel_mission(mission_uid=mission.mission_uid)
        self.assertEqual(ctx.exception.http_status, 409)

    # 7) رد شدن لغو توسط ربات → مأموریت در وضعیت قبلی میماند
    def test_rejected_cancel_keeps_mission_active(self):
        transport = _BaseFakeTransport(cancel_accepted=False)
        set_robot_transport(transport)
        mission = _mission(ms.STATUS_IN_PROGRESS)

        with self.assertRaises(CancelError) as ctx:
            cancel_mission(mission_uid=mission.mission_uid, transport=transport)

        self.assertEqual(ctx.exception.code, "cancel_rejected")
        self.assertEqual(ctx.exception.http_status, 409)
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_IN_PROGRESS)
        self.assertEqual(mission.cancel_status, "failed")

    # 8) لغو تأییدنشده → گزارش صادقانهٔ «نامشخص»، بدون تغییر وضعیت
    def test_unconfirmed_cancel_is_reported_as_unconfirmed(self):
        transport = _BaseFakeTransport(cancel_received=False)
        set_robot_transport(transport)
        mission = _mission(ms.STATUS_ASSIGNED)

        result = cancel_mission(mission_uid=mission.mission_uid, transport=transport)

        self.assertTrue(result["success"])
        self.assertFalse(result["confirmed"])
        self.assertTrue(result["unconfirmed"])
        self.assertEqual(result["cancel_status"], "requested")
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_ASSIGNED)
        self.assertEqual(mission.cancel_status, "requested")
        self.assertEqual(len(transport.cancel_commands), 1)

    # 9) لغوِ درخواستشده جلوی ارسال فرمان جدید را میگیرد
    def test_dispatch_after_cancel_requested_is_blocked(self):
        transport = _BaseFakeTransport(cancel_received=False)
        set_robot_transport(transport)
        mission = _mission(ms.STATUS_ASSIGNED)
        cancel_mission(mission_uid=mission.mission_uid, transport=transport)

        with self.assertRaises(MissionNotDispatchableError):
            dispatch_mission(mission_uid=mission.mission_uid, transport=transport)

    # 10) روزنهٔ replay: dispatch بعد از لغوِ قطعی success نمیدهد
    def test_dispatch_after_final_cancel_is_blocked(self):
        mission = _mission(ms.STATUS_PENDING)
        dispatch_mission(mission_uid=mission.mission_uid, transport=self.transport)
        cancel_mission(mission_uid=mission.mission_uid, reason="لغو")

        with self.assertRaises(MissionNotDispatchableError):
            dispatch_mission(mission_uid=mission.mission_uid, transport=self.transport)

    # 11) مأموریت لغوشده هرگز claim نمیشود
    def test_cancelled_mission_is_never_claimed(self):
        mission = _mission(ms.STATUS_QUEUED)
        mission_queue.enqueue(mission)
        cancel_mission(mission_uid=mission.mission_uid)
        self.assertIsNone(mission_queue.claim_next())

    def test_missing_mission_raises_404(self):
        with self.assertRaises(CancelError) as ctx:
            cancel_mission(mission_uid="00000000-0000-0000-0000-000000000099")
        self.assertEqual(ctx.exception.http_status, 404)


class CancelApiTests(TestCase):
    """قرارداد HTTP endpoint لغو."""

    def setUp(self):
        self.client = _staff_client()
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def test_cancel_api_returns_structured_fields(self):
        mission = _mission(ms.STATUS_ASSIGNED)
        resp = self.client.post(
            f"/api/missions/{mission.mission_uid}/cancel/",
            {"reason": "مشتری درخواست لغو داد"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertTrue(data["confirmed"])
        self.assertEqual(data["status"], Mission.STATUS_CANCELLED)
        self.assertEqual(data["cancel_status"], "confirmed")
        self.assertIn("command_id", data)

    def test_cancel_api_repeat_is_200_not_409(self):
        mission = _mission(ms.STATUS_PENDING)
        first = self.client.post(f"/api/missions/{mission.mission_uid}/cancel/")
        second = self.client.post(f"/api/missions/{mission.mission_uid}/cancel/")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertTrue(second.json()["success"])
        self.assertTrue(second.json().get("idempotent_cancel"))

    def test_cancel_api_final_is_409(self):
        mission = _mission(ms.STATUS_COMPLETED)
        resp = self.client.post(f"/api/missions/{mission.mission_uid}/cancel/")
        self.assertEqual(resp.status_code, 409)
        data = resp.json()
        self.assertFalse(data["success"])
        self.assertEqual(data["code"], "mission_not_cancellable")

    def test_cancel_api_stores_reason_structured(self):
        mission = _mission(ms.STATUS_QUEUED)
        self.client.post(
            f"/api/missions/{mission.mission_uid}/cancel/",
            {"reason": "مشتری از میز جابهجا شد"},
            content_type="application/json",
        )
        mission.refresh_from_db()
        self.assertEqual(mission.cancel_reason, "مشتری از میز جابهجا شد")
        self.assertEqual(mission.error_message, "مشتری از میز جابهجا شد")

    def test_cancel_api_requires_staff(self):
        mission = _mission(ms.STATUS_ASSIGNED)
        anon = Client()
        resp = anon.post(f"/api/missions/{mission.mission_uid}/cancel/")
        self.assertEqual(resp.status_code, 403)
        mission.refresh_from_db()
        self.assertNotEqual(mission.status, Mission.STATUS_CANCELLED)


class ChannelCancelOverWebSocketTests(TestCase):
    """لغو از مسیر واقعی channels (بدون سختافزار).

    جریان: سرویس لغو فرمان CANCEL را پخش میکند (بی‌درنگ، پاسخ `requested`)،
    ربات از طریق WebSocket پاسخ `cancel_ack` میدهد و Consumer مأموریت را به
    `cancelled/confirmed` میبرد. این همان مسیری است که قبلاً بهخاطر فراخوانی
    متد ناموجود `_wait_for_cancel_ack` با AttributeError میشکست.
    """

    @override_settings(ROBOT_API_TOKEN=WS_TOKEN)
    def test_cancel_round_trip_over_websocket(self):
        transport = ChannelRobotTransport()
        set_robot_transport(transport)
        self.addCleanup(set_robot_transport, None)
        mission = _mission(ms.STATUS_ASSIGNED, table="31")
        mission_uid = str(mission.mission_uid)
        steps = []

        async def run():
            comm = WebsocketCommunicator(
                application, f"/ws/robots/RBOT-01/?token={WS_TOKEN}",
            )
            connected, _ = await comm.connect(timeout=2)
            assert connected, "robot WS not connected"
            await comm.receive_json_from(timeout=2)  # {"event": "connected"}

            # 1) سرویس لغو: ارسال CANCEL بی‌درنگ است؛ پاسخ صادقانه «نامشخص».
            result = await sync_to_async(cancel_mission)(
                mission_uid=mission_uid, reason="تغییر میز",
            )
            steps.append(("cancel_result", result["confirmed"],
                          result["cancel_status"]))

            # 2) فرمان CANCEL باید به ربات رسیده باشد.
            frame = await comm.receive_json_from(timeout=2)
            command = frame.get("command") or {}
            steps.append(("command", command.get("command_type"),
                          command.get("command_id")))
            self.assertEqual(frame.get("event"), "command")
            self.assertEqual(command.get("command_type"), "CANCEL")
            self.assertEqual(command.get("mission_id"), mission_uid)

            # 3) ربات تأیید لغو را گزارش میکند.
            await comm.send_json_to({
                "event": "cancel_ack",
                "command_id": command.get("command_id"),
                "mission_id": mission_uid,
                "status": "accepted",
            })
            ack = await comm.receive_json_from(timeout=2)
            steps.append(("ack", ack.get("cancel_confirmed"),
                          ack.get("mission_status")))
            await comm.disconnect()

        async_to_sync(run)()

        mission.refresh_from_db()
        print("\n[cancel-ws] steps:", steps)
        # ارسال بی‌درنگ: پاسخ اولیه تأییدنشده و صادقانه است.
        self.assertEqual(steps[0], ("cancel_result", False, "requested"))
        self.assertEqual(steps[1][0], "command")
        self.assertEqual(steps[1][1], "CANCEL")
        # تأیید ربات از طریق WebSocket → وضعیت نهایی.
        self.assertEqual(steps[2], ("ack", True, ms.STATUS_CANCELLED))
        self.assertEqual(mission.status, ms.STATUS_CANCELLED)
        self.assertEqual(mission.cancel_status, "confirmed")
        # همان command_id فرمان CANCEL در دیتابیس ثبت شده است.
        self.assertEqual(mission.cancel_command_id, steps[1][2])
        self.assertIsNotNone(mission.cancel_confirmed_at)

    @override_settings(ROBOT_API_TOKEN=WS_TOKEN)
    def test_repeat_cancel_does_not_rebroadcast(self):
        """درخواست تکراری لغو همان CANCEL را دوباره پخش نمیکند."""
        transport = ChannelRobotTransport()
        set_robot_transport(transport)
        self.addCleanup(set_robot_transport, None)
        mission = _mission(ms.STATUS_ASSIGNED, table="32")
        mission_uid = str(mission.mission_uid)
        broadcasts = []
        original_broadcast = transport._broadcast

        def counting_broadcast(command, robot_id):
            broadcasts.append(command.get("command_type"))
            return original_broadcast(command, robot_id)

        transport._broadcast = counting_broadcast

        first = cancel_mission(mission_uid=mission_uid, reason="اول")
        second = cancel_mission(mission_uid=mission_uid, reason="دوم")

        self.assertFalse(first["confirmed"])
        self.assertFalse(second["confirmed"])
        self.assertEqual(second.get("unconfirmed"), True)
        self.assertEqual(broadcasts, ["CANCEL"])
        # همان command_id برای تلاش دوم reuse شد.
        mission.refresh_from_db()
        self.assertEqual(mission.cancel_command_id,
                         transport.cancel_outcomes[mission_uid].command_id)
