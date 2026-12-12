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
    جلوگیری از ارسال دوباره توسط dispatch_mission که نتیجه قبلی را از outcome store میخواند (idempotency).
    """
    now = timezone.now()
    return Mission.objects.filter(
        status=ms.STATUS_QUEUED,
    ).exclude(
        # لغوِ درخواستشده: دیگر نباید از صف انتخاب شود.
        cancel_status__in=["requested", "confirmed"],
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
        ).exclude(
            cancel_status__in=["requested", "confirmed"]
        ).update(**fields)
        if not updated:
            return None

    return Mission.objects.get(pk=candidate.pk)


def claim_mission(mission, *, robot_id=None):
    """
    یک مأموریت مشخص (queued) را انحصاری claim میکند و به assigned میبرد.

    تفاوت با ``claim_next``: ترتیب صف نادیده گرفته نمیشود؛ فقط همان مأموریتی
    claim میشود که فراخواننده درخواست کرده است (مسیر «ارسال سفارش» که باید
    بیدرنگ فرمان همان میز را بفرستد).

    Returns: Mission | None — None یعنی claim ممکن نبود (وضعیت عوض شده).
    """
    default_robot = str(_setting("MISSION_DEFAULT_ROBOT_ID", "") or "").strip()
    with _CLAIM_LOCK, transaction.atomic():
        fields = {
            "status": ms.STATUS_ASSIGNED,
            "last_attempt_at": timezone.now(),
            "attempts": F("attempts") + 1,
        }
        chosen_robot = (robot_id or mission.robot_id or default_robot or "").strip()
        if chosen_robot:
            fields["robot_id"] = chosen_robot
        updated = Mission.objects.filter(
            pk=mission.pk, status=ms.STATUS_QUEUED
        ).exclude(
            cancel_status__in=["requested", "confirmed"]
        ).update(**fields)
        if not updated:
            return None
    return Mission.objects.get(pk=mission.pk)


def start_mission(mission, *, robot_id=None, transport=None, worker_id="inline"):
    """
    مسیر کوتاه و کامل «مأموریت تازه → فرمان واقعی برای ربات».

    pending → queued → assigned → dispatch (movement_command + transport).
    هرگز in_progress را خودش نمینویسد؛ آن فقط با گزارش ربات ثبت میشود.

    Returns: dict نتیجهٔ dispatch_mission
    Raises: mission_dispatch.DispatchError (مأموریت در آن حالت failed ثبت شده)
    """
    from .mission_dispatch import DispatchError, dispatch_mission

    if mission.status == ms.STATUS_PENDING:
        enqueue(mission)
        mission.refresh_from_db()

    if mission.status == ms.STATUS_QUEUED:
        claimed = claim_mission(mission, robot_id=robot_id)
        if claimed is not None:
            mission = claimed

    if mission.status not in (
        ms.STATUS_QUEUED, ms.STATUS_ASSIGNED,
    ):
        raise DispatchError(
            f"مأموریت در وضعیت {mission.status!r} قابل ارسال نیست.",
            code="mission_not_dispatchable", http_status=409,
        )

    return dispatch_mission(
        mission_uid=mission.mission_uid,
        robot_id=mission.robot_id or robot_id,
        transport=transport,
    )


def mark_failed(mission, *, code, message, ack_status=None):
    """ثبت شکست مأموریت و خطای آن (fail-open در ثبت خطا).

    ``ack_status`` فقط برای Timeout لازم است: تشخیص «گزارش دیرهنگام ربات»
    در Consumer بر پایهٔ ``ack_status == "timeout"`` است؛ بدون آن، پاسخ
    واقعیِ ربات پس از سقف Timeoutِ صف نادیده گرفته میشد.
    """
    safe = sanitize_error_text(str(message or code), 300)
    values = {
        "status": ms.STATUS_FAILED,
        "error_type": str(code)[:50],
        "error_message": safe,
        "completed_at": timezone.now(),
    }
    if ack_status:
        values["ack_status"] = str(ack_status)[:20]
    with transaction.atomic():
        Mission.objects.filter(pk=mission.pk).exclude(
            status__in=ms.FINAL_STATUSES
        ).update(**values)
    record_system_error(
        level="ERROR",
        source="mission",
        code=str(code)[:64],
        message=safe,
        mission_uid=str(mission.mission_uid),
        robot_id=getattr(mission, "robot_id", "") or "",
        path="restaurant.mission_queue",
    )


def _acknowledged(mission):
    """آیا ربات آخرین فرمان را تأیید کرده است؟ (از دید دیتابیس)"""
    return str(getattr(mission, "ack_status", "") or "") == "acknowledged"


def _unconfirmed_send(mission, transport):
    """آیا آخرین ارسالِ این مأموریت بدون تأیید ربات مانده است؟"""
    if _acknowledged(mission) or not getattr(mission, "last_command_id", ""):
        return False
    if transport is None:
        return True
    outcome = transport.outcome_for(str(mission.mission_uid))
    if outcome is None:
        return True  # store از پردازش دیگری است؛ به دیتابیس اکتفا میکنیم.
    return not bool(outcome.received)


def recover_stale_claims(*, now=None):
    """
    مأموریتهای claimed/in_progress قدیمی را قابل شناسایی میکند.

    یک Worker پس از Crash نمیتواند مأموریت را آزاد کند؛ بنابراین مأموریت به
    failed با error_type=worker_crash در میآید و NEVER بهصورت خودکار دوباره
    ارسال نمیشود (جلوگیری از اجرای دوبارهٔ فرمان حرکتی).

    مأموریتهایی که ربات فرمان آنها را تأیید کرده (در حال حرکت واقعیاند) و
    مأموریتهای لغوِ درخواستشده از این چرخه معافاند.
    """
    now = now or timezone.now()
    stale_after = int(_setting("MISSION_STALE_AFTER_SECONDS", 300))
    threshold = now - timedelta(seconds=stale_after)
    stale = Mission.objects.filter(
        status__in=[ms.STATUS_ASSIGNED, ms.STATUS_IN_PROGRESS],
        last_attempt_at__isnull=False,
        last_attempt_at__lte=threshold,
    ).exclude(cancel_status__in=["requested", "confirmed", "failed"])
    recovered = []
    for mission in stale:
        if _acknowledged(mission):
            continue  # ربات رسیده است؛ مأموریت واقعاً در حال اجراست.
        mark_failed(mission, code="worker_crash", message="Worker crash detected")
        recovered.append(mission.mission_uid)
    return recovered


def run_once(*, worker_id="queue-1", robot_id=None, transport=None):
    """یک دور کامل صف: recovery → enqueue → claim → (Timeout) → dispatch."""
    if transport is None:
        from .robot_transport import get_robot_transport
        transport = get_robot_transport()

    enqueued = enqueue_pending()
    recovered = recover_stale_claims()
    mission = claim_next(worker_id=worker_id, robot_id=robot_id)
    if mission is None:
        return {
            "claimed": False, "enqueued": enqueued,
            "recovered": len(recovered), "success": False,
        }

    retry_enabled = bool(_setting("ROBOT_RETRY_ENABLED", False))
    max_attempts = int(_setting("ROBOT_RETRY_MAX_ATTEMPTS", 2))

    # Timeout (آیتم ۵۳): آخرین فرمان تأیید نشده است. اگر Retry مجاز نباشد یا
    # سهمیهٔ تلاش تمام شده باشد، مأموریت به timeout میرود و هرگز دوباره
    # ارسال نمیشود (فرمان ممکن است به ربات رسیده باشد).
    if _unconfirmed_send(mission, transport):
        attempts = int(mission.attempts or 0)
        # تلاش فعلی (attempts) همان claimی است که همین حالا گرفته شده؛
        # تا وقتی ≤ سهمیه باشد یک بار دیگر فرمان ساخته میشود.
        if not (retry_enabled and attempts <= max_attempts):
            mark_failed(
                mission, code="timeout",
                message="پاسخ ربات در پنجرهٔ Timeout دریافت نشد؛ "
                        "ارسال مجدد خودکار انجام نشد.",
                ack_status="timeout",
            )
            return {
                "claimed": True, "enqueued": enqueued, "recovered": len(recovered),
                "success": False, "code": "timeout", "timed_out": True,
                "mission_uid": str(mission.mission_uid),
            }

    try:
        result = dispatch_mission(
            mission_uid=mission.mission_uid,
            robot_id=mission.robot_id or robot_id,
            transport=transport,
        )
    except DispatchError as exc:
        # «robot_timeout» عمداً غایب است: Timeout یعنی فرمان ممکن است به ربات
        # رسیده باشد؛ ارسال مجدد کورکورانه میتواند حرکت را دوباره اجرا کند.
        # فقط خطاهایی که تحویل را رد کردهاند قابل تکرارند.
        retryable = {"robot_disconnected", "transport_error"}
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
