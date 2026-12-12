"""
انتقال «در حال آماده‌سازی» → «آمادهٔ ارسال» و سپس «ارسال‌شده».

این ماژول یک منبع واحد است تا مسیرهای زیر دقیقاً یک شکل رفتار کنند:

  1. تایمر سرور (`timer_watcher`) وقتی زمان آماده‌سازی تمام می‌شود.
  2. اسکن زمان‌محور API داشبورد (`get_orders`) تا حتی وقتی هیچ تبلی
     داشبوردی باز نیست یا سرور بدون ترد تایمر اجرا شده، وضعیت درست شود.
  3. دکمهٔ پیشین «آماده شد» که حالا داشبورد خودکار همان را صدا می‌زند.

قوانین جدید (صف ارسال):
  - وقتی سفارشی وارد «آمادهٔ ارسال» می‌شود، اگر سفارشی در «ارسال‌شده
    (در مسیر)» باشد، در «آمادهٔ ارسال» می‌ماند (auto_send_at = None).
  - اگر هیچ سفارشی در «ارسال‌شده» نباشد، پس از ۲ دقیقه خودکار
    وارد «ارسال‌شده» می‌شود (auto_send_at = now + 2 دقیقه).
  - وقتی یک سفارش از «ارسال‌شده» خارج شد، اولین سفارش منتظر
    «آمادهٔ ارسال» تایمر ۲ دقیقه می‌گیرد.

هیچ‌کدام سفارش را «تحویل‌شده» نمی‌کنند؛ `done` فقط با تأیید دریافت ثبت می‌شود.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import order_statuses as order_status
from .events import broadcast_order_event
from .models import (
    Mission,
    Order,
    _validate_destination_table,
    can_replace_mission_for_order,
)

logger = logging.getLogger(__name__)

AUTO_SEND_DELAY = timedelta(minutes=2)


def _has_sent_orders():
    return Order.objects.filter(status=order_status.STATUS_SENT).exists()


def _travel_seconds():
    return max(int(getattr(settings, "ROBOT_DELIVERY_SECONDS", 60)), 1)


# اگر ارسال فرمان به ربات ناموفق بود، سفارش در «آمادهٔ ارسال» می‌ماند و
# پس از این مدت دوباره تلاش می‌شود (نه حلقهٔ سریع، نه ادعای موفقیت).
AUTO_SEND_RETRY_DELAY = timedelta(minutes=2)


def _ensure_mission(order):
    """مأموریت سفارش را idempotent برمی‌گرداند (می‌سازد اگر نبود)."""
    mission = getattr(order, "mission", None)
    if mission is not None:
        return mission
    destination = str(order.table)
    _validate_destination_table(destination)
    try:
        return Mission.objects.create(
            order=order,
            destination_table=destination,
            status=Mission.STATUS_PENDING,
        )
    except IntegrityError:
        return Mission.objects.get(order=order)


def dispatch_order(order, *, now=None, broadcast=True, transport=None):
    """
    سفارش «آمادهٔ ارسال» را به ربات می‌فرستد.

    مسیر واقعی: سفارش → مأموریت (pending) → صف (queued) → claim (assigned)
    → فرمان MOVE_TO_TABLE با مقصد همان میز → ربات.

    سفارش فقط وقتی «ارسال‌شده» می‌شود که فرمان واقعاً از لایهٔ ارتباطی تحویل
    شده باشد. اگر ربات در دسترس نباشد، سفارش در «آمادهٔ ارسال» می‌ماند،
    مأموریت failed ثبت می‌شود و تلاش بعدی ۲ دقیقه بعد انجام می‌شود.

    Returns: dict با کلیدهای success/code/message/mission/...
    """
    from .mission_dispatch import DispatchError

    if order.status != order_status.STATUS_READY:
        return {
            "success": False,
            "code": "order_not_ready",
            "message": "فقط سفارش آماده را می‌توان به ربات فرستاد.",
        }

    now = now or timezone.now()

    try:
        mission = _ensure_mission(order)
    except (ValidationError, IntegrityError):
        logger.warning("Dispatch skipped for order #%s: mission not created", order.id)
        return {
            "success": False,
            "code": "mission_create_failed",
            "message": "ایجاد مأموریت ربات ناموفق بود.",
        }

    if mission.status not in (
        Mission.STATUS_PENDING,
        Mission.STATUS_QUEUED,
        Mission.STATUS_ASSIGNED,
    ):
        return {
            "success": False,
            "code": "mission_not_dispatchable",
            "message": "این مأموریت قابل ارسال نیست.",
            "mission": mission,
        }

    from .mission_queue import start_mission

    try:
        result = start_mission(mission, transport=transport)
    except DispatchError as exc:
        # فرمان نرسید: سفارش «ارسال‌شده» اعلام نمی‌شود.
        order.auto_send_at = now + AUTO_SEND_RETRY_DELAY
        order.save(update_fields=["auto_send_at"])
        if broadcast:
            from .views import serialize_order

            broadcast_order_event("order_updated", serialize_order(order))
            mission.refresh_from_db()
            broadcast_order_event(
                "mission_updated",
                {
                    "mission_code": mission.mission_code,
                    "mission_uid": str(mission.mission_uid),
                    "status": mission.status,
                    "error_type": mission.error_type,
                    "error_message": mission.error_message,
                    "order_id": order.id,
                    "order_table": order.table,
                },
            )
        logger.warning(
            "Order #%s dispatch to robot failed: %s (%s)", order.id, exc.code, exc.message
        )
        return {
            "success": False,
            "code": exc.code,
            "message": exc.message,
            "mission": mission,
        }

    mission.refresh_from_db()

    with transaction.atomic():
        order.status = order_status.STATUS_SENT
        order.eta_at = now + timedelta(seconds=_travel_seconds())
        order.auto_send_at = None
        order.save(update_fields=["status", "eta_at", "auto_send_at"])

    if broadcast:
        from .views import serialize_order

        broadcast_order_event("order_updated", serialize_order(order))
        broadcast_order_event(
            "mission_updated",
            {
                "mission_code": mission.mission_code,
                "mission_uid": str(mission.mission_uid),
                "status": mission.status,
                "ack_status": mission.ack_status,
                "destination_table": mission.destination_table,
                "robot_id": mission.robot_id,
                "order_id": order.id,
                "order_table": order.table,
            },
        )

    logger.info(
        "Order #%s ready -> sent; mission %s command %s (%s)",
        order.id, mission.mission_code, result.get("command_id"),
        result.get("command_status"),
    )
    return {
        "success": True,
        "mission": mission,
        "command_id": result.get("command_id"),
        "destination_id": result.get("destination_id"),
        "command_status": result.get("command_status"),
        "received": result.get("received"),
        "mission_status": mission.status,
    }


def dispatch_ready_order(order, *, now=None, broadcast=True, transport=None):
    """نسخهٔ bool برای تایمر/اسکن خودکار. True یعنی سفارش واقعاً sent شد."""
    return bool(
        dispatch_order(
            order, now=now, broadcast=broadcast, transport=transport,
        ).get("success")
    )


def mark_order_ready(order, *, broadcast=True):
    """
    سفارش را از `cooking` به `ready` می‌برد و مأموریت ربات را
    به‌صورت Idempotent (OneToOne) می‌سازد.

    قانون صف ارسال: اگر سفارشی در «ارسال‌شده» باشد، auto_send_at = None
    (منتظر می‌ماند)؛ در غیر این صورت auto_send_at = now + 2 دقیقه.

    خروجی True فقط وقتی است که وضعیت واقعاً تغییر کرده باشد.
    """
    if not order_status.can_transition(order.status, order_status.STATUS_READY):
        return False

    destination = str(order.table)
    try:
        _validate_destination_table(destination)
    except ValidationError:
        logger.warning(
            "Auto-ready skipped for order #%s: invalid table %r", order.id, destination
        )
        return False

    existing_mission = getattr(order, "mission", None)
    if not can_replace_mission_for_order(existing_mission):
        logger.warning(
            "Auto-ready skipped for order #%s: active mission already exists", order.id
        )
        return False

    now = timezone.now()
    has_sent = _has_sent_orders()

    # اگر سفارش دیگری در حال حاضر تایمر ارسال دارد، این یکی منتظر می‌ماند.
    has_pending_dispatch = (
        (not has_sent)
        and Order.objects.filter(
            status=order_status.STATUS_READY, auto_send_at__isnull=False
        ).exists()
    )

    with transaction.atomic():
        order.status = order_status.STATUS_READY
        if has_sent or has_pending_dispatch:
            order.auto_send_at = None
        else:
            order.auto_send_at = now + AUTO_SEND_DELAY
        order.save(update_fields=["status", "auto_send_at"])
        try:
            mission, created = Mission.objects.get_or_create(
                order=order,
                defaults={
                    "destination_table": destination,
                    "status": Mission.STATUS_PENDING,
                },
            )
        except IntegrityError:
            mission = Mission.objects.get(order=order)
            created = False

    if created:
        broadcast_order_event(
            "mission_updated",
            {
                "mission_code": mission.mission_code,
                "mission_uid": str(mission.mission_uid),
                "status": mission.status,
                "order_id": order.id,
            },
        )

    if broadcast:
        # Local import: views.py خودش از این ماژول استفاده می‌کند.
        from .views import serialize_order

        broadcast_order_event("order_updated", serialize_order(order))

    logger.info("Order #%s cooking finished -> ready", order.id)
    return True


def advance_expired_cooking_orders(now=None):
    """
    هر سفارش `cooking` که `eta_at` آن گذشته است را به «آمادهٔ ارسال» می‌برد.

    خروجی: تعداد سفارش‌هایی که واقعاً جابه‌جا شدند.
    """
    now = now or timezone.now()
    changed = 0

    expired = Order.objects.filter(
        status=order_status.STATUS_COOKING,
        eta_at__isnull=False,
        eta_at__lte=now,
    )
    for order in expired:
        try:
            if mark_order_ready(order):
                changed += 1
        except Exception:  # fail-safe: یک سفارش خراب بقیه را متوقف نکند
            logger.exception("Auto-ready failed for order #%s", order.id)

    return changed


def advance_expired_ready_orders(now=None):
    """
    هر سفارش `ready` که `auto_send_at` آن گذشته است را به «ارسال‌شده» می‌برد.

    خروجی: تعداد سفارش‌هایی که واقعاً جابه‌جا شدند.
    """
    now = now or timezone.now()
    changed = 0

    expired = Order.objects.filter(
        status=order_status.STATUS_READY,
        auto_send_at__isnull=False,
        auto_send_at__lte=now,
    )
    for order in expired:
        try:
            if dispatch_ready_order(order, now=now):
                changed += 1
        except Exception:
            logger.exception("Auto-dispatch failed for order #%s", order.id)

    return changed


def schedule_next_ready_dispatch(now=None):
    """
    اگر هیچ سفارشی در «ارسال‌شده» نباشد، اولین سفارش منتظر
    «آمادهٔ ارسال» (auto_send_at = None) تایمر ۲ دقیقه می‌گیرد.

    خروجی: تعداد سفارش‌هایی که زمان‌بندی شدند.
    """
    now = now or timezone.now()
    if _has_sent_orders():
        return 0

    # اگر سفارشی در حال حاضر تایمر ارسال دارد، دوباره زمان‌بندی نکن.
    if Order.objects.filter(
        status=order_status.STATUS_READY,
        auto_send_at__isnull=False,
    ).exists():
        return 0

    waiting = Order.objects.filter(
        status=order_status.STATUS_READY,
        auto_send_at__isnull=True,
    ).order_by("id")
    target = waiting.first()
    if target is None:
        return 0

    target.auto_send_at = now + AUTO_SEND_DELAY
    target.save(update_fields=["auto_send_at"])

    from .views import serialize_order

    broadcast_order_event("order_updated", serialize_order(target))
    logger.info("Order #%s scheduled for auto-dispatch", target.id)
    return 1
