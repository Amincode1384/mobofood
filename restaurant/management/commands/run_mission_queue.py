# -*- coding: utf-8 -*-
"""Worker صف مأموریتها: مأموریت بعدی را انتخاب و ارسال میکند."""

from django.conf import settings
from django.core.management.base import BaseCommand

from restaurant import mission_queue


class Command(BaseCommand):
    help = "Process the robot mission queue (no Celery/Redis required)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once", action="store_true",
            help="Run a single queue iteration and exit (useful in tests/CI).",
        )
        parser.add_argument(
            "--robot-id", dest="robot_id", default=None,
            help="Default robot for missions without an assigned robot.",
        )
        parser.add_argument(
            "--worker-id", dest="worker_id", default="queue-1",
            help="Stable worker identifier used in logs.",
        )

    def handle(self, *args, **options):
        robot_id = options.get("robot_id") or getattr(
            settings, "MISSION_DEFAULT_ROBOT_ID", ""
        ) or None
        worker_id = options.get("worker_id") or "queue-1"
        if options.get("once"):
            result = mission_queue.run_once(worker_id=worker_id, robot_id=robot_id)
            self.stdout.write(self.style.SUCCESS(repr(result)))
            return
        self.stdout.write("Mission queue worker started (worker=%s)." % worker_id)
        try:
            mission_queue.run_forever(worker_id=worker_id, robot_id=robot_id)
        except KeyboardInterrupt:
            self.stdout.write("Mission queue worker stopped.")
