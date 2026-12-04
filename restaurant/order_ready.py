"""
انتقال «در حال آماده‌سازی» → «آمادهٔ ارسال».

این ماژول یک منبع واحد است تا سه مسیر زیر دقیقاً یک شکل رفتار کنند:

  1. تایمر سرور (`timer_watcher`) وقتی زمان آماده‌سازی تمام می‌شود.
  2. اسکن زمان‌محور API داشبورد (`get_orders`) تا حتی وقتی هیچ تبلی
     داشبوردی باز نیست یا سرور بدون ترد تایمر اجرا شده، وضعیت درست شود.
  3. دکمهٔ پیشین «آماده شد» که حالا داشبورد خودکار همان را صدا می‌زند.

هیچ‌کدام سفارش را «تحویل‌شده» نمی‌کنند؛ `done` فقط با تأیید دریافت ثبت می‌شود.
"""

import logging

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


def mark_order_ready(order, *, broadcast=True):
    """
    سفارش را از `cooking` به `ready` می‌برد و مأموریت ربات را
    به‌صورت Idempotent (OneToOne) می‌سازد.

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

    with transaction.atomic():
        order.status = order_status.STATUS_READY
        order.save(update_fields=["status"])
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
