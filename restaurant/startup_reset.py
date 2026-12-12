# -*- coding: utf-8 -*-
"""صفر کردن وضعیت عملیاتی در هر بار بالا آمدن سرور.

هدف: هر بار که سرور بالا می‌آید، میزها و صندلی‌ها خالی باشند؛ حتی اگر
چند روز پیش مشتری میزی را رزرو کرده باشد. این کار فقط هنگام بالا آمدن
پروسهٔ سرور (import شدن ``RestaurantRobot.wsgi`` یا ``RestaurantRobot.asgi``)
اجرا می‌شود، نه در ریفرش صفحه توسط مرورگر.

چه چیزی پاک می‌شود:
  * ``Order`` (و به‌صورت cascade آیتم‌های سفارش و مأموریت‌های ربات)
  * ``OrderIdempotencyKey`` (تا کلیدهای سفارش‌های پاک‌شده باقی نمانند)

چه چیزی دست‌نخورده می‌ماند:
  * منو، دسته‌بندی‌ها، غذاها، موجودی و تنظیمات
  * گزارش خطاهای سیستم (``SystemErrorLog``)
"""

import logging
import os
import sys

logger = logging.getLogger(__name__)


def _is_test_run():
    """در تست‌ها دیتابیس نباید پاک شود (فیکسچرهای همان تست حذف می‌شدند)."""
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    return any(arg in ("test", "pytest") for arg in sys.argv)


def reset_operational_state():
    """همهٔ سفارش‌ها و رزروهای قبلی را پاک می‌کند.

    Returns:
        int | None: تعداد سفارش‌های پاک‌شده، یا ``None`` اگر اجرا نشد/خطا داد.
    """
    if _is_test_run():
        return None

    # با STARTUP_RESET_ORDERS=0 وضعیت عملیاتی بین ری‌استارت‌ها حفظ می‌شود؛
    # لازم برای آزمون «مأموریت فعال بعد از ری‌استارت Backend».
    from django.conf import settings

    if not getattr(settings, "STARTUP_RESET_ORDERS", True):
        logger.info("startup reset disabled by settings.STARTUP_RESET_ORDERS")
        return None

    # import داخل تابع: قبل از آماده شدن app registry قابل import نیست.
    from django.db import DatabaseError, transaction

    from restaurant.models import Order, OrderIdempotencyKey

    try:
        with transaction.atomic():
            order_count = Order.objects.count()
            # کلید idempotency با SET_NULL به سفارش وصل است؛ اگر پاک نشود،
            # تکرار همان کلید بعد از ری‌استارت پاسخ اشتباه می‌دهد.
            OrderIdempotencyKey.objects.all().delete()
            Order.objects.all().delete()
    except DatabaseError:
        # مثلاً قبل از اولین migrate جدولی وجود ندارد؛ سرور باید بالا بیاید.
        logger.warning(
            "startup reset skipped: database not ready", exc_info=True
        )
        return None

    logger.info(
        "startup reset: cleared %s order(s) and all seat reservations",
        order_count,
    )
    return order_count
