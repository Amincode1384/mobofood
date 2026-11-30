# -*- coding: utf-8 -*-
"""تستهای صف واقعی مأموریتها (آیتم ۴۴) — بدون سختافزار و بدون Celery."""

import threading
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from restaurant import mission_queue, mission_statuses as ms
from restaurant.mission_dispatch import DispatchError
from restaurant.models import Mission, Order
from restaurant.robot_transport import (
    InMemoryRobotTransport, RobotDisconnectedError, set_robot_transport,
)

User = get_user_model()


def make_mission(table="4", status=ms.STATUS_PENDING, priority=0, robot="RBOT-01"):
    order = Order.objects.create(table=table, total=100, status="ready")
    return Mission.objects.create(
        order=order, destination_table=table, robot_id=robot,
        status=status, priority=priority,
    )


class MissionQueueTests(TestCase):
    def setUp(self):
        self.transport = InMemoryRobotTransport()
        set_robot_transport(self.transport)
        Mission.objects.all().delete()
        Order.objects.all().delete()

    def tearDown(self):
        set_robot_transport(None)

    def test_01_pending_mission_enters_queue(self):
        mission = make_mission()
        self.assertTrue(mission_queue.enqueue(mission))
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_QUEUED)
        self.assertIsNotNone(mission.queued_at)

    def test_02_invalid_state_cannot_enter_queue(self):
        mission = make_mission(status=ms.STATUS_COMPLETED)
        self.assertFalse(mission_queue.enqueue(mission))
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_COMPLETED)

    def test_03_enqueue_pending_scans_all_pending(self):
        make_mission(table="4")
        make_mission(table="5")
        make_mission(table="6", status=ms.STATUS_QUEUED)
        self.assertEqual(mission_queue.enqueue_pending(), 2)
        self.assertEqual(
            Mission.objects.filter(status=ms.STATUS_QUEUED).count(), 3
        )

    def test_04_priority_and_fifo_order(self):
        low = make_mission(table="4", priority=0)
        high = make_mission(table="5", priority=9)
        mid = make_mission(table="6", priority=5)
        for mission in (low, high, mid):
            mission_queue.enqueue(mission)
        claimed = [
            mission_queue.claim_next().pk for _ in range(3)
        ]
        self.assertEqual(claimed, [high.pk, mid.pk, low.pk])

    def test_05_claim_records_attempt_and_robot(self):
        mission = make_mission(robot="")
        mission_queue.enqueue(mission)
        claimed = mission_queue.claim_next(robot_id="RBOT-01")
        self.assertEqual(claimed.pk, mission.pk)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, ms.STATUS_ASSIGNED)
        self.assertEqual(claimed.robot_id, "RBOT-01")
        self.assertEqual(claimed.attempts, 1)
        self.assertIsNotNone(claimed.last_attempt_at)

    def test_06_second_worker_gets_next_mission_or_none(self):
        first = make_mission(table="4")
        second = make_mission(table="5")
        mission_queue.enqueue(first)
        mission_queue.enqueue(second)
        self.assertEqual(mission_queue.claim_next().pk, first.pk)
        self.assertEqual(mission_queue.claim_next().pk, second.pk)
        self.assertIsNone(mission_queue.claim_next())

    def test_07_sent_mission_is_not_claimed_again(self):
        mission = make_mission()
        mission_queue.enqueue(mission)
        mission_queue.run_once(transport=self.transport)
        mission.refresh_from_db()
        # InMemoryRobotTransport answers accepted -> dispatch promotes to ASSIGNED.
        self.assertEqual(mission.status, ms.STATUS_ASSIGNED)
        self.assertNotEqual(mission.last_command_id, "")
        # Once a command has been sent, the queue must not claim it again
        # (avoids sending the movement command twice).
        self.assertIsNone(mission_queue.claim_next())
        self.assertEqual(len(self.transport.sent_commands), 1)

    def test_08_failed_dispatch_is_recorded(self):
        broken = InMemoryRobotTransport(default_status="disconnected")
        set_robot_transport(broken)
        mission = make_mission()
        mission_queue.enqueue(mission)
        result = mission_queue.run_once(transport=broken)
        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "robot_disconnected")
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_FAILED)

    def test_09_crashed_worker_claims_are_identifiable(self):
        mission = make_mission(status=ms.STATUS_ASSIGNED)
        old = timezone.now() - timedelta(seconds=999)
        Mission.objects.filter(pk=mission.pk).update(last_attempt_at=old)
        recovered = mission_queue.recover_stale_claims()
        self.assertIn(mission.mission_uid, recovered)
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_FAILED)
        self.assertEqual(mission.error_type, "worker_crash")

    def test_10_missions_survive_worker_restart(self):
        first = make_mission(table="4")
        second = make_mission(table="5")
        mission_queue.enqueue(first)
        mission_queue.enqueue(second)
        # A "restart" creates no in-memory queue: only the DB holds the state.
        self.assertEqual(Mission.objects.filter(status=ms.STATUS_QUEUED).count(), 2)
        self.assertEqual(mission_queue.claim_next().pk, first.pk)

    def test_11_management_command_once(self):
        mission = make_mission()
        mission_queue.enqueue(mission)
        out = mock.Mock()
        call_command("run_mission_queue", "--once", stdout=out)
        mission.refresh_from_db()
        self.assertEqual(mission.status, ms.STATUS_ASSIGNED)
        self.assertIn("claimed", out.write.call_args[0][0])

    @override_settings(MISSION_DEFAULT_ROBOT_ID="RBOT-07")
    def test_12_default_robot_setting_is_used(self):
        mission = make_mission(robot="")
        mission_queue.enqueue(mission)
        claimed = mission_queue.claim_next()
        self.assertEqual(claimed.robot_id, "RBOT-07")


class MissionQueueConcurrencyTests(TransactionTestCase):
    def test_two_threads_cannot_claim_the_same_mission(self):
        mission = make_mission()
        mission_queue.enqueue(mission)
        results = []
        barrier = threading.Barrier(2)

        def claim():
            connection.close()
            barrier.wait(timeout=10)
            claimed = mission_queue.claim_next(worker_id="concurrent")
            results.append(claimed.pk if claimed else None)
            connection.close()

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertEqual(len(results), 2)
        self.assertEqual(len([pk for pk in results if pk == mission.pk]), 1)
        mission.refresh_from_db()
        self.assertEqual(mission.attempts, 1)
