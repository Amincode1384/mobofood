# -*- coding: utf-8 -*-
"""
تست‌های اتصال واقعی «سفارش سایت → مأموریت → صف → فرمان ربات → گزارش ربات».

مسیر واقعی بیرون از سخت‌افزار:
  create_order/ready_order → Mission(pending) → queued → assigned
  → MOVE_TO_TABLE با destination_id همان میز → ChannelRobotTransport
  → RobotConsumer → ack ربات → وضعیت مأموریت.

این تست‌ها با شبیه‌ساز/لایهٔ داخلی اجرا می‌شوند، نه با ESP32 واقعی.
"""

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, TransactionTestCase, override_settings

from restaurant import mission_statuses as ms
from restaurant.mission_dispatch import dispatch_mission
from restaurant.models import Mission, Order
from restaurant.robot_transport import (
    ChannelRobotTransport,
    InMemoryRobotTransport,
    set_robot_transport,
)
from RestaurantRobot.asgi import application

User = get_user_model()

ROBOT_ID = "RBOT-01"
TOKEN = "flow-test-token-1234"


def staff_client():
    user, _ = User.objects.get_or_create(
        username="flow_staff", defaults={"is_staff": True}
    )
    client = Client()
    client.force_login(user)
    return client


def make_cooking_order(table, *, client):
    order = Order.objects.create(table=table, total=100, status="cooking")
    return order


class OrderToRobotCommandTests(TestCase):
    """سفارش «در حال آماده‌سازی» → مأموریت → فرمان استاندارد برای ربات."""

    def setUp(self):
        self.transport = InMemoryRobotTransport()
        set_robot_transport(self.transport)
        self.client = staff_client()
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    def _ready(self, table="4"):
        order = make_cooking_order(table, client=self.client)
        response = self.client.post(f"/api/orders/{order.id}/ready/")
        self.assertEqual(response.status_code, 200, response.content)
        return Order.objects.get(pk=order.pk)

    def test_order_table_sets_mission_destination(self):
        order = self._ready("4")
        mission = Mission.objects.get(order=order)
        self.assertEqual(mission.destination_table, "4")
        self.assertEqual(mission.status, ms.STATUS_PENDING)

    def test_send_order_produces_move_command_for_that_table(self):
        order = self._ready("4")
        response = self.client.post(f"/api/orders/{order.id}/send/")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()

        # سفارش واقعاً sent شد و فرمان با مقصد TABLE_04 ساخته شد.
        order.refresh_from_db()
        self.assertEqual(order.status, "sent")
        self.assertEqual(data["destination_id"], "TABLE_04")

        self.assertEqual(len(self.transport.sent_commands), 1)
        command = self.transport.sent_commands[0]
        self.assertEqual(command["command_type"], "MOVE_TO_TABLE")
        self.assertEqual(command["destination_id"], "TABLE_04")
        self.assertEqual(command["robot_id"], ROBOT_ID)

        mission = Mission.objects.get(order=order)
        self.assertEqual(mission.status, ms.STATUS_ASSIGNED)
        self.assertEqual(mission.ack_status, "acknowledged")

    def test_each_table_routes_to_its_own_destination(self):
        expectations = {"1": "TABLE_01", "2": "TABLE_02", "4": "TABLE_04"}
        orders = {table: self._ready(table) for table in expectations}

        for table, order in orders.items():
            response = self.client.post(f"/api/orders/{order.id}/send/")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["destination_id"], expectations[table])

        sent = {c["mission_id"]: c["destination_id"] for c in self.transport.sent_commands}
        for table, order in orders.items():
            mission = Mission.objects.get(order=order)
            self.assertEqual(sent[str(mission.mission_uid)], expectations[table])

    def test_invalid_table_never_creates_a_mission(self):
        order = Order.objects.create(table="9", total=100, status="cooking")
        response = self.client.post(f"/api/orders/{order.id}/ready/")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json().get("code"), "invalid_destination_table")
        self.assertFalse(Mission.objects.filter(order=order).exists())

    def test_robot_offline_keeps_order_ready_and_records_failure(self):
        offline = InMemoryRobotTransport(default_status="disconnected")
        set_robot_transport(offline)

        order = self._ready("2")
        response = self.client.post(f"/api/orders/{order.id}/send/")

        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json().get("code"), "robot_disconnected")

        order.refresh_from_db()
        self.assertEqual(order.status, "ready")  # ادعای ارسال نمی‌شود
        self.assertIsNotNone(order.auto_send_at)  # تلاش بعدی زمان‌بندی شده
        mission = Mission.objects.get(order=order)
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.error_type, "robot_communication_failed")

    def test_second_send_is_rejected(self):
        order = self._ready("1")
        self.assertEqual(self.client.post(f"/api/orders/{order.id}/send/").status_code, 200)
        second = self.client.post(f"/api/orders/{order.id}/send/")
        self.assertEqual(second.status_code, 400)
        self.assertEqual(len(self.transport.sent_commands), 1)

    def test_mission_list_exposes_queue_and_error_fields(self):
        order = self._ready("3")
        self.client.post(f"/api/orders/{order.id}/send/")
        mission = Mission.objects.get(order=order)

        response = self.client.get("/api/missions/?status=assigned&status=queued")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["success"])
        codes = [m["mission_code"] for m in payload["missions"]]
        self.assertIn(mission.mission_code, codes)
        item = next(m for m in payload["missions"] if m["mission_code"] == mission.mission_code)
        self.assertIn("ack_status", item)
        self.assertEqual(item["destination_table"], "3")


@override_settings(ROBOT_API_TOKEN=TOKEN)
class RobotAckCycleTests(TransactionTestCase):
    """چرخهٔ کامل روی WebSocket واقعی: فرمان → ack → in_progress → completed."""

    def setUp(self):
        set_robot_transport(ChannelRobotTransport())
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    def _make_mission(self):
        order = Order.objects.create(table="4", total=100, status="sent")
        return Mission.objects.create(
            order=order, destination_table="4", robot_id=ROBOT_ID,
            status=ms.STATUS_QUEUED,
        )

    def test_robot_receives_command_and_completes_mission(self):
        mission = self._make_mission()
        url = f"/ws/robots/{ROBOT_ID}/?token={TOKEN}"

        async def run():
            communicator = WebsocketCommunicator(application, url)
            connected, _ = await communicator.connect(timeout=3)
            self.assertTrue(connected)
            hello = await communicator.receive_json_from(timeout=3)
            self.assertEqual(hello.get("event"), "connected")

            await database_sync_to_async(dispatch_mission)(mission_uid=mission.mission_uid)

            frame = await communicator.receive_json_from(timeout=5)
            self.assertEqual(frame.get("event"), "command")
            command = frame["command"]
            self.assertEqual(command["destination_id"], "TABLE_04")
            self.assertEqual(command["mission_id"], str(mission.mission_uid))

            for status in ("accepted", "in_progress", "completed"):
                await communicator.send_json_to({
                    "event": "ack",
                    "command_id": command["command_id"],
                    "mission_id": command["mission_id"],
                    "status": status,
                })
                reply = await communicator.receive_json_from(timeout=5)
                self.assertEqual(reply.get("event"), "ack_received")

            await communicator.disconnect()

            refreshed = await database_sync_to_async(Mission.objects.get)(pk=mission.pk)
            self.assertEqual(refreshed.status, ms.STATUS_COMPLETED)
            self.assertEqual(refreshed.ack_status, "acknowledged")
            self.assertIsNotNone(refreshed.started_at)

        async_to_sync(run)()

    def test_duplicate_ack_is_rejected(self):
        mission = self._make_mission()
        url = f"/ws/robots/{ROBOT_ID}/?token={TOKEN}"

        async def run():
            communicator = WebsocketCommunicator(application, url)
            await communicator.connect(timeout=3)
            await communicator.receive_json_from(timeout=3)

            await database_sync_to_async(dispatch_mission)(mission_uid=mission.mission_uid)
            command = (await communicator.receive_json_from(timeout=5))["command"]

            ack = {
                "event": "ack",
                "command_id": command["command_id"],
                "mission_id": command["mission_id"],
                "status": "in_progress",
            }
            await communicator.send_json_to(ack)
            first = await communicator.receive_json_from(timeout=5)
            self.assertEqual(first.get("event"), "ack_received")

            await communicator.send_json_to(ack)
            second = await communicator.receive_json_from(timeout=5)
            self.assertEqual(second.get("event"), "error")
            self.assertEqual(second.get("code"), "duplicate_response")
            await communicator.disconnect()

        async_to_sync(run)()

    def test_ack_with_unknown_mission_is_rejected(self):
        url = f"/ws/robots/{ROBOT_ID}/?token={TOKEN}"

        async def run():
            communicator = WebsocketCommunicator(application, url)
            await communicator.connect(timeout=3)
            await communicator.receive_json_from(timeout=3)
            await communicator.send_json_to({
                "event": "ack",
                "command_id": "6f1b8a54-0000-4000-8000-000000000000",
                "mission_id": "6f1b8a54-0000-4000-8000-000000000001",
                "status": "completed",
            })
            reply = await communicator.receive_json_from(timeout=5)
            self.assertEqual(reply.get("event"), "error")
            self.assertEqual(reply.get("code"), "mission_not_found")
            await communicator.disconnect()

        async_to_sync(run)()
