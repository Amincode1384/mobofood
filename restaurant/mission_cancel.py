# -*- coding: utf-8 -*-
"""
لغو مأموریت (آیتم ۴۷).

قوانین:
  1. pending / queued  → لغو سریع در دیتابیس؛ هیچ فرمانی به ربات نمیرود
     (مأموریت هنوز به ربات نرسیده) و از صف آیندهٔ اجرا حذف میشود.
  2. assigned / in_progress → فرمان استاندارد `CANCEL` ساخته و از طریق
     transport ارسال میشود؛ نتیجه (پذیرش/رد/نامشخص) ثبت میگردد.
       - پذیرش ربات   → وضعیت نهایی `cancelled` + `cancel_status=confirmed`
       - عدم پاسخ     → `cancel_status=requested`؛ مأموریت در وضعیت فعلی
                        میماند و پاسخ نامشخص بهصورت شفاف گزارش میشود
                        (لغو را موفقیتآمیزِ تأییدنشده نمینامیم).
       - رد ربات      → `cancel_status=failed` و خطای `cancel_rejected`.
  3. cancelled → لغو تکراری = پاسخ idempotent موفق (کد ۲۰۰، نه ۴۰۹).
  4. completed / failed → `mission_not_cancellable` با کد ۴۰۹.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import mission_statuses as ms
from .error_logs import record_system_error, sanitize_error_text
from .models import Mission
from .robot_transport import (
    RobotDisconnectedError, RobotTimeoutError, RobotTransportError,
    get_robot_transport,
)

logger = logging.getLogger(__name__)

REASON_MAX_LENGTH = 500

# وضعیتهایی که میتوانند لغو شوند.
CANCELLABLE_STATUSES = (
    ms.STATUS_PENDING,
    ms.STATUS_QUEUED,
    ms.STATUS_ASSIGNED,
    ms.STATUS_IN_PROGRESS,
)

# لغو لازم دارد ربات از آن باخبر شود.
ROBOT_ASSIGNED_STATUSES = (ms.STATUS_ASSIGNED, ms.STATUS_IN_PROGRESS)

CANCEL_STATUS_REQUESTED = "requested"
CANCEL_STATUS_CONFIRMED = "confirmed"
CANCEL_STATUS_FAILED = "failed"


class CancelError(Exception):
    """خطای قابل کنترل لغو با کد و کد HTTP پایدار."""

    code = "cancel_error"
    http_status = 400

    def __init__(self, message, code=None, http_status=None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if http_status:
            self.http_status = http_status


class _DeferredError:
    """
    خطایی که باید *بعد از* اتمام تراکنش raise شود.

    اگر CancelError مستقیم از داخل ``with transaction.atomic()`` بالا برود،
    Django کل تراکنش را rollback میکند و ثبتِ «لغو رد شد» هم پاک میشود؛
    بنابراین خطا را با این کانتینر برمیگردانیم و بیرون raise میکنیم.
    """

    def __init__(self, error: CancelError, log=None):
        self.error = error
        self.log = log  # (code, message, robot_id) برای ثبت خطا بیرون از تراکنش


def _clean_reason(reason) -> str:
    text = sanitize_error_text(str(reason or ""), REASON_MAX_LENGTH)
    return (text or "").strip()


def _load(mission_uid=None, mission_code=None):
    if not mission_uid and not mission_code:
        raise CancelError("شناسهٔ مأموریت لازم است.", code="missing_mission_id")
    query = Mission.objects.all()
    try:
        if mission_uid:
            return query.select_for_update().get(mission_uid=mission_uid)
        return query.select_for_update().get(mission_code=mission_code)
    except Mission.DoesNotExist:
        raise CancelError("مأموریت پیدا نشد.", code="mission_not_found",
                          http_status=404)
    except (ValueError, TypeError) as exc:  # uuid نامعتبر
        raise CancelError("مأموریت پیدا نشد.", code="mission_not_found",
                          http_status=404) from exc


def _result(mission, *, success, confirmed, message, extra=None):
    payload = {
        "success": success,
        "mission_uid": str(mission.mission_uid),
        "mission_code": mission.mission_code,
        "status": mission.status,
        "cancel_status": mission.cancel_status or "",
        "confirmed": bool(confirmed),
        "command_id": mission.cancel_command_id or "",
        "reason": mission.cancel_reason or "",
        "robot_id": mission.robot_id or "",
        "order_id": mission.order_id,
        "message": message,
    }
    if extra:
        payload.update(extra)
    return payload


def _apply_cancel(mission, *, reason, confirmed, command_id="", robot_sent=False):
    """ثبت نتیجهٔ لغو با به‌روزرسانی شرطی (ضد Race بین دو درخواست همزمان)."""
    now = timezone.now()
    values = {
        "cancel_reason": reason,
        "cancel_requested_at": mission.cancel_requested_at or now,
        "cancel_command_id": command_id or mission.cancel_command_id or "",
        "cancel_status": CANCEL_STATUS_CONFIRMED if confirmed else CANCEL_STATUS_REQUESTED,
        "cancel_confirmed_at": now if confirmed else None,
    }
    if confirmed:
        values["status"] = ms.STATUS_CANCELLED
        values["completed_at"] = now
        values["error_message"] = reason
        values["next_attempt_at"] = None
        values["error_type"] = ""

    updated = Mission.objects.filter(
        pk=mission.pk, status__in=CANCELLABLE_STATUSES
    ).update(**values)
    mission.refresh_from_db()
    return bool(updated)


def _conflict_result(mission):
    """وضعیت همزمان عوض شده: لغو اعمال نشده → پاسخ صادقانه (نه سکوت)."""
    mission.refresh_from_db()
    if mission.status == ms.STATUS_CANCELLED:
        return _result(
            mission, success=True, confirmed=True,
            message="این مأموریت قبلاً لغو شده است.",
            extra={"idempotent_cancel": True},
        )
    raise CancelError(
        f"وضعیت مأموریت همزمان تغییر کرد ({mission.status!r})؛ لغو اعمال نشد.",
        code="cancel_conflict", http_status=409,
    )


def _record_error(*, code, message, mission, robot_id=""):
    record_system_error(
        level="WARNING",
        source="mission",
        code=code,
        message=sanitize_error_text(str(message), 300),
        mission_uid=str(mission.mission_uid),
        robot_id=robot_id,
        path="restaurant.mission_cancel",
    )


def _cancel_impl(*, mission_uid=None, mission_code=None, reason="",
                 transport=None, robot_id=None):
    """
    بدنهٔ لغو داخل یک تراکنش. خطاها/نتایج را برمیگرداند؛ raise‌هایی که بعد از
    نوشتن در دیتابیس رخ میدهند باید از نوع ``_CancelAbort`` باشند.
    """
    safe_reason = _clean_reason(reason)

    with transaction.atomic():
        mission = _load(mission_uid, mission_code)

        # 1) لغو تکراری → پاسخ idempotent موفق.
        if mission.status == ms.STATUS_CANCELLED:
            return _result(
                mission, success=True, confirmed=True,
                message="این مأموریت قبلاً لغو شده است.",
                extra={"idempotent_cancel": True},
            )

        # 2) وضعیت نهایی → قابل لغو نیست.
        if mission.status in ms.FINAL_STATUSES:
            raise CancelError(
                f"مأموریت در وضعیت {mission.status!r} قابل لغو نیست؛ "
                "فقط وضعیتهای pending/queued/assigned/in_progress قابل لغو هستند.",
                code="mission_not_cancellable", http_status=409,
            )

        if mission.status not in CANCELLABLE_STATUSES:
            raise CancelError(
                f"مأموریت در وضعیت {mission.status!r} قابل لغو نیست.",
                code="mission_not_cancellable", http_status=409,
            )

        # 3) pending / queued → لغو مستقیم، بدون فرمان ربات.
        if mission.status in (ms.STATUS_PENDING, ms.STATUS_QUEUED):
            if not _apply_cancel(mission, reason=safe_reason, confirmed=True):
                return _conflict_result(mission)
            return _result(
                mission, success=True, confirmed=True,
                message="مأموریت از صف حذف و لغو شد.",
                extra={"robot_command_sent": False},
            )

        # 4) assigned / in_progress → فرمان CANCEL به ربات.
        destination_robot = (
            robot_id or mission.robot_id
            or str(getattr(settings, "MISSION_DEFAULT_ROBOT_ID", "") or "")
        ).strip()

        if not destination_robot:
            # هیچ رباتی این مأموریت را ندارد → لغو نرم‌افزاری کافی است.
            if not _apply_cancel(mission, reason=safe_reason, confirmed=True):
                return _conflict_result(mission)
            return _result(
                mission, success=True, confirmed=True,
                message="مأموریت لغو شد (هیچ رباتی به آن تخصیص نیافته بود).",
                extra={"robot_command_sent": False},
            )

        transport = transport or get_robot_transport()

        from .movement_command import build_cancel_command, CommandValidationError
        try:
            command = build_cancel_command(
                mission_uid=mission.mission_uid,
                robot_id=destination_robot,
                command_id=mission.cancel_command_id or None,
            )
        except CommandValidationError as exc:
            raise CancelError(
                f"فرمان لغو قابل ساخت نیست: {exc}",
                code="invalid_command", http_status=500,
            )

        # ثبت درخواست لغو پیش از ارسال شبکه (بدون تغییر وضعیت مأموریت).
        Mission.objects.filter(pk=mission.pk).update(
            cancel_reason=safe_reason,
            cancel_requested_at=mission.cancel_requested_at or timezone.now(),
            cancel_command_id=command["command_id"],
            cancel_status=CANCEL_STATUS_REQUESTED,
        )
        mission.refresh_from_db()

        try:
            outcome = transport.send_cancel_command(
                command,
                mission_uid=str(mission.mission_uid),
                robot_id=destination_robot,
            )
        except RobotDisconnectedError as exc:
            # هیچ تحویلی انجام نشد؛ لغو ناموفق ثبت و خطا بیرون از تراکنش raise میشود.
            Mission.objects.filter(pk=mission.pk).update(
                cancel_status=CANCEL_STATUS_FAILED,
                cancel_command_id=command["command_id"],
                cancel_reason=safe_reason,
            )
            return _DeferredError(
                CancelError(
                    "اتصال با ربات قطع است؛ فرمان لغو به ربات نرسید و مأموریت "
                    "در وضعیت فعلی ماند.",
                    code="cancel_not_delivered", http_status=503,
                ),
                log=("cancel_not_delivered", str(exc), destination_robot),
            )
        except (RobotTimeoutError, RobotTransportError) as exc:
            # فرمان ممکن است رسیده باشد یا نرسیده باشد → نامشخص ثبت میشود.
            # ثبت خطا داخل تراکنش مشکلی ندارد چون استثنایی بالا نمیرود.
            _record_error(code="cancel_unconfirmed", message=exc,
                          robot_id=destination_robot, mission=mission)
            mission.refresh_from_db()
            return _result(
                mission, success=True, confirmed=False,
                message="فرمان لغو ارسال شد اما پاسخی دریافت نشد؛ وضعیت لغو "
                        "نامشخص است و مأموریت در وضعیت قبلی ماند.",
                extra={"robot_command_sent": True, "unconfirmed": True},
            )

        if outcome is None or not outcome.received:
            mission.refresh_from_db()
            return _result(
                mission, success=True, confirmed=False,
                message="فرمان لغو ارسال شد؛ پاسخ ربات دریافت نشد (نامشخص).",
                extra={"robot_command_sent": True, "unconfirmed": True},
            )

        if not outcome.accepted:
            Mission.objects.filter(pk=mission.pk).update(
                cancel_status=CANCEL_STATUS_FAILED,
                cancel_command_id=str(outcome.command_id),
                cancel_reason=safe_reason,
            )
            mission.refresh_from_db()
            return _DeferredError(
                CancelError(
                    "ربات فرمان لغو را نپذیرفت؛ مأموریت در وضعیت قبلی ماند.",
                    code="cancel_rejected", http_status=409,
                ),
                log=("cancel_rejected",
                     outcome.error_message or "robot rejected the cancel",
                     destination_robot),
            )

        # پذیرش ربات → لغو نهایی میشود.
        _apply_cancel(
            mission, reason=safe_reason, confirmed=True,
            command_id=str(outcome.command_id), robot_sent=True,
        )
        mission.refresh_from_db()
        return _result(
            mission, success=True, confirmed=True,
            message="فرمان لغو توسط ربات پذیرفته شد؛ مأموریت لغو شد.",
            extra={"robot_command_sent": True},
        )


def cancel_mission(*, mission_uid=None, mission_code=None, reason="",
                   transport=None, robot_id=None):
    """
    اجرای لغو مأموریت طبق قوانین بالا.

    Returns:
        dict: پاسخ سرویس (success / confirmed / status / cancel_status ...)

    Raises:
        CancelError: برای مأموریت غیرقابل لغو، پیدا نشدن، یا شکستِ پذیرش لغو.
    """
    try:
        result = _cancel_impl(
            mission_uid=mission_uid, mission_code=mission_code, reason=reason,
            transport=transport, robot_id=robot_id,
        )
    except CancelError:
        # خطاهای قبل از هر نوشتنی؛ rollback بیضرر است.
        raise

    if isinstance(result, _DeferredError):
        # ثبت خطا بیرون از تراکنش تا rollback آن را پاک نکند.
        if result.log:
            code, message, robot = result.log
            try:
                _record_error(code=code, message=message, robot_id=robot,
                              mission=_MissionRef(mission_uid, mission_code))
            except Exception:
                logger.exception("cancel error logging failed")
        raise result.error

    return result


class _MissionRef:
    """حداقلِ شناسه برای ثبت خطای لغو بدون کوئری دیتابیس اضافه."""

    def __init__(self, mission_uid=None, mission_code=None):
        self.mission_uid = mission_uid or ""
        self.mission_code = mission_code or ""


def cancel_status_label(status: str) -> str:
    return {
        "": "درخواست نشده",
        CANCEL_STATUS_REQUESTED: "درخواست شده (تأیید نشده)",
        CANCEL_STATUS_CONFIRMED: "تأیید شده",
        CANCEL_STATUS_FAILED: "رد شد",
    }.get(status, status)
