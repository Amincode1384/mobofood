# -*- coding: utf-8 -*-
"""
صف واقعی مأموریتهای ربات (آیتم ۴۴).

این ماژول تنها جایی است که «مأموریت بعدی» را انتخاب میکند. بر خلاف وضعیت
سادهٔ `queued` در دیتابیس، در اینجا:

  1. مأموریتهای pending بهصف میشوند (enqueue_pending).
  2. ترتیب انتخاب: اولویت بالاتر، سپس قدیمیترین queued_at، سپس شناسه.
  3. تنها یک Worker میتواند مأموریت را claim کند (UPDATE شرطی + قفل فرآیند).
  4. هر claim یک تلاش محسوب میشود و `last_attempt_at` ثبت میگردد.
  5. claimهای قدیمی (Crash Worker) به failed با error_type=worker_crash تبدیل میشوند.
  6. خطاها در SystemErrorLog ثبت میشوند.

محدودیت SQLite: `select_for_update` در SQLitenoop است؛ تضمین انحصار با
`UPDATE ... WHERE status=queued` و بررسی تعداد ردیفهای بهروزشده صورت میگرد.
SQLite نوشتنها را سریال میکند (`OPTIONS.timeout=20`)؛ قفل thread-local
نیز همزمانی داخل یک فرآیند را پوشش میدهد. برای چند پردازش مستقل روی دیتابیس
دیگری (PostgreSQL) همان الگو با select_for_update معتبر است.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from . import mission_statuses as ms
from .error_logs import record_system_error, sanitize_error_text
from .mission_dispatch import DispatchError, dispatch_mission
from .models import Mission

logger = logging.getLogger(__name__)

# قفل داخل فرآیند: جلوگیری از اینکه دو thread یک مأموریت را همزمان claim کنند.
_CLAIM_LOCK = threading.Lock()


def _setting(name, default):
    return getattr(settings, name, default)


def ordered_queryset():
    """ترتیب ثابت و قابل پیشبینی برای انتخاب مأموریت بعدی.

    فقط مأموریتهایی که زمان تلاش بعدی رسانده است (null یعنی propagated فوراً)
    قابل claim هستند؛ تأخیر retry را از طریق poll interval و این فیلتر فراهم می کند.
    جلوگیری از ارسال دوبارώνンمة توسط `dispatch_mission` که نتیجه قبلی را از outcome store میخواند (idempotency).
    """
    now = timezone.now()
    return Mission.objects.filter(
        status=ms.STATUS_QUEUED,
    ).filter(
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
    ).order_by("-priority", "queued_at", "created_at", "pk")


def enqueue(mission, *, priority=None):
    """یک مأموریت pending را وارد صف میکند. True یعنی وارد صف شد."""
    if mission.status != ms.STATUS_PENDING:
        return False
    new_priority = mission.priority if priority is None else int(priority)
    with transaction.atomic():
        updated = Mission.objects.filter(
            pk=mission.pk, status=ms.STATUS_PENDING
        ).update(
            status=ms.STATUS_QUEUED,
            queued_at=timezone.now(),
            priority=new_priority,
        )
    if updated:
        mission.refresh_from_db()
    return bool(updated)


def enqueue_pending():
    """تمام مأموریتهای pending را بهصف میکند؛ تعداد آنها را برمیگرداند."""
    count = 0
    for mission in Mission.objects.filter(status=ms.STATUS_PENDING).order_by("pk"):
        if enqueue(mission):
            count += 1
    return count


def claim_next(*, worker_id=None, robot_id=None):
    """
    یک مأموریت queued را بهطور انحصاری claim میکند و آن را `assigned` میکند.

    Returns: Mission | None
    """
    default_robot = str(_setting("MISSION_DEFAULT_ROBOT_ID", "") or "").strip()
    with _CLAIM_LOCK, transaction.atomic():
        candidate = ordered_queryset().select_for_update().first()
        if candidate is None:
            return None

        fields = {
            "status": ms.STATUS_ASSIGNED,
            "last_attempt_at": timezone.now(),
            "attempts": F("attempts") + 1,
        }
        chosen_robot = (robot_id or candidate.robot_id or default_robot or "").strip()
        if chosen_robot:
            fields["robot_id"] = chosen_robot

        # شرط status در WHERE تنها ضمانت انحصار در SQLite است.
        updated = Mission.objects.filter(
            pk=candidate.pk, status=ms.STATUS_QUEUED
        ).update(**fields)
        if not updated:
            return None

    return Mission.objects.get(pk=candidate.pk)


def mark_failed(mission, *, code, message):
    """ثبت شکست مأموریت و خطای آن (fail-open در ثبت خطا)."""
    safe = sanitize_error_text(str(message or code), 300)
    with transaction.atomic():
        Mission.objects.filter(pk=mission.pk).exclude(
            status__in=ms.FINAL_STATUSES
        ).update(
            status=ms.STATUS_FAILED,
            error_type=str(code)[:50],
            error_message=safe,
            completed_at=timezone.now(),
        )
    record_system_error(
        level="ERROR",
        source="mission",
        code=str(code)[:64],
        message=safe,
        mission_uid=str(mission.mission_uid),
        robot_id=getattr(mission, "robot_id", "") or "",
        path="restaurant.mission_queue",
    )


def recover_stale_claims(*, now=None):
    """
    مأموریتهای claimed/in_progress قدیمی را قابل شناسایی میکند.

    یک Worker پس از Crash نمیتواند مأموریت را آزاد کند؛ بنابراین مأموریت به
    failed با error_type=worker_crash در میآید و NEVER بهصورت خودکار دوباره
    ارسال نمیشود (جلوگیری از اجرای دوبارهٔ فرمان حرکتی).
    """
    now = now or timezone.now()
    stale_after = int(_setting("MISSION_STALE_AFTER_SECONDS", 300))
    threshold = now - timedelta(seconds=stale_after)
    stale = Mission.objects.filter(
        status__in=[ms.STATUS_ASSIGNED, ms.STATUS_IN_PROGRESS],
        last_attempt_at__isnull=False,
        last_attempt_at__lte=threshold,
    )
    recovered = []
    for mission in stale:
        mark_failed(mission, code="worker_crash", message="Worker crash detected")
        recovered.append(mission.mission_uid)
    return recovered


def run_once(*, worker_id="queue-1", robot_id=None, transport=None):
    """یک دور کامل صف: recovery → enqueue → claim → dispatch."""
    enqueued = enqueue_pending()
    recovered = recover_stale_claims()
    mission = claim_next(worker_id=worker_id, robot_id=robot_id)
    if mission is None:
        return {
            "claimed": False, "enqueued": enqueued,
            "recovered": len(recovered), "success": False,
        }

    try:
        result = dispatch_mission(
            mission_uid=mission.mission_uid,
            robot_id=mission.robot_id or robot_id,
            transport=transport,
        )
    except DispatchError as exc:
        retryable = {"robot_timeout", "robot_disconnected", "transport_error"}
        max_attempts = int(_setting("ROBOT_RETRY_MAX_ATTEMPTS", 2))
        retry_enabled = bool(_setting("ROBOT_RETRY_ENABLED", False))
        should_retry = (
            retry_enabled
            and exc.code in retryable
            and int(mission.attempts or 0) < max_attempts
        )
        if should_retry:
            base = float(_setting("ROBOT_RETRY_BACKOFF_SECONDS", 1))
            mult = float(_setting("ROBOT_RETRY_BACKOFF_MULTIPLIER", 2))
            backoff = base * (mult ** (int(mission.attempts or 0) - 1))
            next_at = timezone.now() + timedelta(seconds=backoff)
            with transaction.atomic():
                Mission.objects.filter(pk=mission.pk).update(
                    status=ms.STATUS_QUEUED,
                    next_attempt_at=next_at,
                    error_type=exc.code,
                    error_message=sanitize_error_text(exc.message, 300),
                )
            return {
                "claimed": True, "enqueued": enqueued, "recovered": len(recovered),
                "success": False, "code": exc.code, "retry_scheduled": True,
                "next_attempt_at": next_at.isoformat(),
                "mission_uid": str(mission.mission_uid),
            }
        mark_failed(mission, code=exc.code, message=exc.message)
        return {
            "claimed": True, "enqueued": enqueued, "recovered": len(recovered),
            "success": False, "code": exc.code,
            "mission_uid": str(mission.mission_uid),
        }

    return {
        "claimed": True, "enqueued": enqueued, "recovered": len(recovered),
        "success": True, "mission_uid": str(mission.mission_uid),
        "command_id": result.get("command_id"),
        "command_status": result.get("command_status"),
    }


def run_forever(*, worker_id="queue-1", robot_id=None):
    """حلقهٔ Worker مخصوص فرآیند جداگانه (بدون Celery)."""
    interval = float(_setting("MISSION_QUEUE_POLL_SECONDS", 2))
    while True:
        try:
            run_once(worker_id=worker_id, robot_id=robot_id)
        except Exception:
            logger.exception("Mission queue iteration failed")
        time.sleep(interval)
