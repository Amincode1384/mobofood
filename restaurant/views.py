from django.conf import settings
from django.shortcuts import render, get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse, HttpResponse
from django.db import transaction, IntegrityError
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.contrib.auth.decorators import user_passes_test
from datetime import timedelta

import hashlib
import json
import re
import threading
import time
from functools import wraps

from django.db import connection, models

from .models import (
    Category,
    Food,
    Mission,
    Order,
    OrderIdempotencyKey,
    OrderItem,
    SeatReservation,
    _validate_destination_table,
    can_replace_mission_for_order,
)
from .events import broadcast_order_event, broadcast_order_removed
from .order_ready import (
    advance_expired_cooking_orders,
    advance_expired_ready_orders,
    schedule_next_ready_dispatch,
)
from .error_logs import SystemErrorLog, LEVEL_CHOICES, SOURCE_CHOICES
from .validators import validate_optional_phone, validate_table_number
from .table_config import get_table_numbers, get_floor_total_tables
from . import order_statuses as order_status
from . import mission_statuses as mission_status
from .order_security import (
    TOKEN_HEADER,
    authorize_order_request,
    bind_token_to_session,
    current_token,
    issue_token,
    rate_limited,
    request_carries_customer_token,
)


def mask_phone(phone):
    """
    ماشین حساب نمایش کوچک‌نمایی (PII masking): فقط ۴ رقم آخر شمارهٔ
    تلفن در پاسخ‌های عمومی/داخلی بازگشت داده می‌شود.
    """
    value = (phone or "").strip()
    if not value:
        return ""
    if len(value) <= 4:
        return "***"
    return value[-4:]


def serialize_order(order):
    """
    Single source of truth for how an Order looks as JSON — used by the
    REST endpoints, the WebSocket snapshot, and every broadcast event, so
    the kitchen dashboard always renders a consistent shape regardless of
    which channel the data arrived through.
    """
    items = [
        {
            "id": i.id,
            "name": i.name,
            "quantity": i.quantity,
            "price": i.price,
            "cooking_minutes": int(i.cooking_minutes),
        }
        for i in order.items.all()
    ]

    remaining_seconds = None
    if order.eta_at:
        remaining_seconds = max(int((order.eta_at - timezone.now()).total_seconds()), 0)

    return {
        "id": order.id,
        "table": order.table,
        "seats": order.seats,
        "customer_name": order.customer_name,
        "customer_phone": mask_phone(order.customer_phone),
        "status": order.status,
        "total": order.total,
        "items": items,
        # ISO timestamp - the client computes its own local countdown from
        # this instead of trusting a server-pushed "remaining_seconds" that
        # would go stale between events.
        "eta_at": order.eta_at.isoformat() if order.eta_at else None,
        "auto_send_at": order.auto_send_at.isoformat() if order.auto_send_at else None,
        "cooking_started_at": order.cooking_started_at.isoformat() if order.cooking_started_at else None,
        "remaining_seconds": remaining_seconds,
        "customer_confirmed": order.customer_confirmed,
        # ساعت سرور در همان لحظهٔ پاسخ؛ کلاینت با آن اختلاف ساعت خودش را
        # می‌سنجد تا شمارش معکوس به ساعت سیستم کاربر وابسته نباشد.
        "server_now": timezone.now().isoformat(),
        "created_at": order.created_at.isoformat(),
    }


# =========================================================
# 🔁 Idempotency — جلوگیری قطعی از ثبت سفارش تکراری
# =========================================================

# ۱۶ تا ۶۴ کاراکتر از حروف/اعداد/‌_-‌ (UUID استاندارد ۳۶ کاراکتر است)
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def _order_request_fingerprint(table, seats, foods):
    """
    اثر انگشت نرمال‌شدهٔ درخواست تا یک کلید Idempotency نتواند برای
    سفارش متفاوت (میز/صندلی/اقلام/تعداد) استفاده شود.

    از دادهٔ خام درخواست ساخته می‌شود تا حتی وقتی صندلی‌ها همین حالا
    توسط همان سفارش قبلی اشغال شده‌اند، Retry بتواند همان سفارش را
    بازیابی کند (بررسی تکرار باید قبل از بررسی اشغال صندلی انجام شود).
    """
    normalized_items = []
    for item in foods or []:
        try:
            normalized_items.append([int(item.get("id")), int(item.get("qty", 0))])
        except (ValueError, TypeError):
            continue

    payload = {
        "table": str(table),
        "seats": sorted(str(s).strip() for s in seats),
        "items": sorted(normalized_items, key=lambda pair: (pair[0], pair[1])),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _idempotent_replay_response(request, record, fingerprint):
    """
    پاسخ به درخواستی که کلیدش قبلاً دیده شده است.
    - کلید با درخواست متفاوت → 409 conflict
    - سفارش قبلی موجود → همان نتیجه (بدون ساخت سفارش/رویداد جدید)
    - عملیات قبلی هنوز در جریان → 409 processing

    اعتبارنامهٔ پیگیری همان سفارش دوباره (به‌صورت قطعی و بدون باطل‌شدن)
    به کلاینتی که کلید Idempotency را دارد برگردانده می‌شود؛ Retry شبکه
    نباید باعث گم‌شدن توکن پیگیری شود.
    """
    if record.fingerprint and record.fingerprint != fingerprint:
        return JsonResponse(
            {
                "success": False,
                "code": "idempotency_key_conflict",
                "error": "این شناسهٔ درخواست قبلاً برای سفارش دیگری استفاده شده است."
            },
            status=409
        )

    if record.order_id:
        order = record.order

        # توکن خام ذخیره نمی‌شود؛ از روی nonce همان سفارش بازتولید می‌شود.
        # اگر سفارشی nonce داشته باشد ولی hash نداشته باشد (دادهٔ ناقص/قدیمی)،
        # توکن بازتولیدشده معتبر نخواهد بود و باید تازه صادر شود.
        tracking_token = current_token(order) if order.tracking_token_hash else None
        if not tracking_token:
            tracking_token = issue_token(order)
        bind_token_to_session(request, order.id, tracking_token)

        return JsonResponse(
            {
                "success": True,
                "order_id": order.id,
                "total": order.total,
                "status": order.status,
                "tracking_token": tracking_token,
                "tracking_header": TOKEN_HEADER,
                "replayed": True,
                "message": "این سفارش قبلاً ثبت شده بود."
            }
        )

    return JsonResponse(
        {
            "success": False,
            "code": "processing",
            "error": "درخواست قبلی این سفارش در حال پردازش است. لطفاً کمی بعد دوباره تلاش کنید."
        },
        status=409
    )


# =========================================================
# صفحات
# =========================================================

def customer(request):
    """
    صفحهٔ سفارش مشتری.

    ورود دستی کاربر: انتخاب میز (۱ تا FLOOR_TOTAL_TABLES) — بدون QR Code و بدون قفل.
    """
    context = {
        'error_message': None,
        'table_numbers': get_table_numbers(),
        'floor_total_tables': get_floor_total_tables(),
    }

    return render(request, "customer.html", context)


@user_passes_test(lambda user: user.is_staff, login_url="/admin/login/")
def dashboard(request):
    """
    صفحهٔ آشپزخانه.

    برای کارکنان، پنل «مدیریت منو» هم داخل همین صفحه (در یک لایهٔ بازشو)
    رندر می‌شود؛ کاربران دیگر هیچ بخش مدیریتی در این صفحه نمی‌بینند.
    """
    context = {}

    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated and user.is_staff:
        context["categories"] = (
            Category.objects.prefetch_related("foods").order_by("id")
        )
        context["food_count"] = Food.objects.count()

    return render(request, "dashboard.html", context)


@user_passes_test(lambda user: user.is_staff, login_url="/admin/login/")
def system_errors(request):
    """
    داشبورد گزارش خطاهای سیستم (SystemErrorLog).

    فقط برای کارکنان (is_staff). جدول RTL با فیلتر روی:
    level، source، order_uid، mission_uid، robot_id و بازهٔ تاریخ.
    حداکثر ۲۰۰ ردیف جدید نمایش داده می‌شود.
    """
    from django.utils.dateparse import parse_date

    rows = SystemErrorLog.objects.all()

    level = request.GET.get("level", "").strip()
    source = request.GET.get("source", "").strip()
    order_uid = request.GET.get("order_uid", "").strip()
    mission_uid = request.GET.get("mission_uid", "").strip()
    robot_id = request.GET.get("robot_id", "").strip()
    date_from = request.GET.get("date_from", "").strip()
    date_to = request.GET.get("date_to", "").strip()

    # فقط مقادیر معتبر choices اعمال می‌شوند (بدون خطا برای ورودی عجیب).
    if level in dict(LEVEL_CHOICES):
        rows = rows.filter(level=level)
    if source in dict(SOURCE_CHOICES):
        rows = rows.filter(source=source)
    if order_uid:
        rows = rows.filter(order_uid=order_uid)
    if mission_uid:
        rows = rows.filter(mission_uid=mission_uid)
    if robot_id:
        rows = rows.filter(robot_id__icontains=robot_id)

    # فیلتر تاریخ فقط با ورودی معتبر ISO (YYYY-MM-DD).
    if date_from:
        parsed = parse_date(date_from)
        if parsed is not None:
            rows = rows.filter(created_at__date__gte=parsed)
    if date_to:
        parsed = parse_date(date_to)
        if parsed is not None:
            rows = rows.filter(created_at__date__lte=parsed)

    level_counts = {value: 0 for value, _label in LEVEL_CHOICES}
    for item in rows.values("level").annotate(n=models.Count("id")):
        level_counts[item["level"]] = item["n"]

    total = rows.count()
    page_rows = list(rows[:200])

    level_stats = [
        (value, label, level_counts[value]) for value, label in LEVEL_CHOICES
    ]

    context = {
        "rows": page_rows,
        "total": total,
        "shown": len(page_rows),
        "truncated": total > len(page_rows),
        "level_counts": level_counts,
        "level_stats": level_stats,
        "level_choices": LEVEL_CHOICES,
        "source_choices": SOURCE_CHOICES,
        "f": {
            "level": level,
            "source": source,
            "order_uid": order_uid,
            "mission_uid": mission_uid,
            "robot_id": robot_id,
            "date_from": date_from,
            "date_to": date_to,
        },
    }
    return render(request, "system_errors.html", context)


def order_tracking(request, id):
    """
    صفحهٔ مستقل پیگیری سفارش.

    فقط برای مالک سفارش: توکن باید در Session همین مرورگر (که هنگام ثبت
    سفارش ست شده) یا در Header باشد. بدون آن هیچ داده‌ای از سفارش در
    HTML رندر نمی‌شود.
    """
    order = Order.objects.filter(id=id).first()

    if order is None:
        return render(
            request,
            "error.html",
            {"error": "سفارش مورد نظر پیدا نشد."},
            status=404
        )

    authorized, _token = authorize_order_request(request, order)

    if not authorized:
        return render(
            request,
            "error.html",
            {
                "error": (
                    "دسترسی به این سفارش مجاز نیست. اگر مالک این سفارش هستید، "
                    "آن را از صفحهٔ سفارش‌گیری (دکمهٔ پیگیری) باز کنید."
                )
            },
            status=403
        )

    response = render(
        request,
        "order_tracking.html",
        {
            "order": order
        }
    )
    # صفحهٔ سفارش نباید در کش مرورگر/پروکسی ذخیره شود
    response["Cache-Control"] = "no-store, private"
    return response


# =========================================================
# غذاها
# =========================================================

def get_foods(request):

    categories = Category.objects.prefetch_related(
        "foods"
    )


    result=[]


    for category in categories:

        foods=[]


        for food in category.foods.all():

            # غذای غیرفعال حذف نمی‌شود؛ با `is_active: false` به مشتری
            # داده می‌شود تا کارت آن با برچسب «امروز ارائه نمی‌شود» و بدون
            # دکمهٔ افزودن نمایش داده شود. ثبت سفارشش هم در سرور رد می‌شود.
            foods.append({

                "id": food.id,

                "is_active": food.is_active,

                "name": food.name,

                "description": food.description,

                "price": food.price,

                "stock": food.stock,

                "category": category.name,

                "image":
                    food.image.url
                    if food.image
                    else ""

            })


        result.append({

            "id": category.id,

            "name": category.name,

            "icon": category.icon,

            "foods": foods

        })


    return JsonResponse(
        result,
        safe=False
    )

# =========================================================
# ایجاد غذا + عکس
# =========================================================

# =========================================================
# مدیریت منو (پنل کارکنان)
# =========================================================

MAX_FOOD_IMAGE_BYTES = 5 * 1024 * 1024
ALLOWED_FOOD_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
FOOD_NAME_MAX_LENGTH = 100
FOOD_DESCRIPTION_MAX_LENGTH = 1000

# سقف منطقی «مدت‌زمان آماده‌سازی» یک غذا در منو (دقیقه).
# ۲۴۰ دقیقه = ۴ ساعت؛ بالاترین زمان واقعی برای طولانی‌ترین غذای یک رستوران
# (غذاهای آرام‌پز) است و از اشتباه تایپی مثل «۵۰۰۰» جلوگیری می‌کند.
MAX_FOOD_COOKING_MINUTES = 240


def _staff_api_required(view_func):
    """
    APIهای مدیریت منو فقط برای کارکنان (is_staff).

    مشتری بدون ورود، حتی با دانستن آدرس API، نمی‌تواند غذا اضافه/حذف کند.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = getattr(request, "user", None)

        if user is None or not user.is_authenticated or not user.is_staff:
            return JsonResponse(
                {
                    "success": False,
                    "code": "staff_required",
                    "error": "برای این عملیات باید با حساب کارکنان وارد شوید.",
                },
                status=403,
            )

        return view_func(request, *args, **kwargs)

    wrapper.__name__ = view_func.__name__
    wrapper.__doc__ = view_func.__doc__
    return wrapper


def _kitchen_api_required(view_func):
    """
    APIهای آشپزخانه (تغییر وضعیت سفارش) فقط برای کارکنان واردشده.

    سه لایه در یک نقطه:
      1. احراز هویت + مجوز: کاربر باید وارد شده و is_staff باشد؛ ناشناس و
         مشتری حتی با دانستن URL هم نمی‌توانند وضعیت سفارش را عوض کنند.
      2. توکن پیگیری مشتری هیچ‌گاه مجوز عملیات آشپزخانه نیست.
      3. Fail-closed: هر خطای غیرمنتظره در بررسی هویت => 403.

    این دکوراتور فقط لایهٔ مجوز است؛ اعتبارسنجی انتقال وضعیت همچنان در
    `order_statuses.ALLOWED_TRANSITIONS` انجام می‌شود.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        # A customer tracking token is never a kitchen credential. Check it
        # first so the caller gets a precise "wrong credential type" error.
        if request_carries_customer_token(request):
            return JsonResponse(
                {
                    "success": False,
                    "code": "customer_token_not_allowed",
                    "error": "این عملیات برای اعتبارنامهٔ پیگیری مشتری مجاز نیست.",
                },
                status=403,
            )

        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated or not user.is_staff:
            return JsonResponse(
                {
                    "success": False,
                    "code": "kitchen_auth_required",
                    "error": (
                        "این عملیات فقط برای کارکنان آشپزخانه مجاز است. "
                        "لطفاً با حساب کارکنان وارد شوید."
                    ),
                },
                status=403,
            )

        return view_func(request, *args, **kwargs)

    wrapper.__name__ = view_func.__name__
    wrapper.__doc__ = view_func.__doc__
    return wrapper


def _validate_food_image(image):
    """
    اعتبارسنجی سرورساید تصویر غذا.

    Returns:
        str | None: پیام خطای فارسی، یا None اگر تصویر معتبر/خالی باشد.
    """
    if not image:
        return None

    if image.size > MAX_FOOD_IMAGE_BYTES:
        return "حجم تصویر نباید بیشتر از ۵ مگابایت باشد."

    content_type = (getattr(image, "content_type", "") or "").lower()
    if content_type not in ALLOWED_FOOD_IMAGE_TYPES:
        return "فرمت تصویر مجاز نیست. فقط JPG، PNG یا WebP قابل قبول است."

    # محتوای فایل هم باید واقعاً تصویر باشد (نه فقط پسوند/هدر دروغین)
    try:
        from PIL import Image

        Image.open(image).verify()
        image.seek(0)
    except Exception:
        return "فایل انتخاب‌شده تصویر معتبری نیست."

    return None


def _parse_cooking_minutes(value):
    """
    «مدت‌زمان آماده‌سازی (دقیقه)» را اعتبارسنجی و به عدد صحیح تبدیل می‌کند.

    سیاست: فقط عدد صحیح مثبت و حداکثر MAX_FOOD_COOKING_MINUTES پذیرفته
    می‌شود. مقدار خالی/صفر/منفی/اعشاری/متنی هیچ‌وقت به یک پیش‌فرض تبدیل
    نمی‌شود؛ ذخیره متوقف و پیام خطای قابل‌فهم برگردانده می‌شود.

    Returns:
        tuple[int | None, str | None]
    """
    if isinstance(value, bool):
        return None, "مدت‌زمان آماده‌سازی باید یک عدد صحیح مثبت باشد."

    if isinstance(value, int):
        minutes = value
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None, "مدت‌زمان آماده‌سازی (دقیقه) را وارد کنید."
        try:
            minutes = int(cleaned)
        except (ValueError, TypeError):
            return None, "مدت‌زمان آماده‌سازی باید یک عدد صحیح مثبت باشد."
    else:
        return None, "مدت‌زمان آماده‌سازی باید یک عدد صحیح مثبت باشد."

    if minutes <= 0:
        return None, "مدت‌زمان آماده‌سازی باید بیشتر از صفر دقیقه باشد."

    if minutes > MAX_FOOD_COOKING_MINUTES:
        return (
            None,
            f"مدت‌زمان آماده‌سازی نمی‌تواند بیشتر از {MAX_FOOD_COOKING_MINUTES} دقیقه باشد.",
        )

    return minutes, None


@_staff_api_required
def create_food(request):
    """
    ایجاد غذای جدید از پنل مدیریت منو.

    ورودی: multipart/form-data
        name, price, stock, category_id, cooking_minutes,
        description (اختیاری), image (اختیاری)
    """
    if request.method != "POST":
        return JsonResponse(
            {
                "success": False,
                "error": "POST only"
            },
            status=405
        )

    name = (request.POST.get("name") or "").strip()
    description = (request.POST.get("description") or "").strip()
    price_raw = request.POST.get("price", "")
    stock_raw = request.POST.get("stock", "0")
    cooking_raw = request.POST.get("cooking_minutes", "")
    category_id = request.POST.get("category_id")
    image = request.FILES.get("image")

    if not name:
        return JsonResponse(
            {"success": False, "error": "نام غذا وارد نشده است."},
            status=400
        )

    if len(name) > FOOD_NAME_MAX_LENGTH:
        return JsonResponse(
            {
                "success": False,
                "error": f"نام غذا نباید بیشتر از {FOOD_NAME_MAX_LENGTH} کاراکتر باشد."
            },
            status=400
        )

    if len(description) > FOOD_DESCRIPTION_MAX_LENGTH:
        return JsonResponse(
            {
                "success": False,
                "error": f"توضیحات نباید بیشتر از {FOOD_DESCRIPTION_MAX_LENGTH} کاراکتر باشد."
            },
            status=400
        )

    if not category_id:
        return JsonResponse(
            {"success": False, "error": "لطفاً دسته‌بندی غذا را انتخاب کنید."},
            status=400
        )

    try:
        price = int(price_raw)
        stock = int(stock_raw)
        category_id = int(category_id)
    except (ValueError, TypeError):
        return JsonResponse(
            {"success": False, "error": "اطلاعات وارد شده نامعتبر است."},
            status=400
        )

    if price < 0:
        return JsonResponse(
            {"success": False, "error": "قیمت نمی‌تواند منفی باشد."},
            status=400
        )

    if stock < 0:
        return JsonResponse(
            {"success": False, "error": "موجودی نمی‌تواند منفی باشد."},
            status=400
        )

    cooking_minutes, cooking_error = _parse_cooking_minutes(cooking_raw)
    if cooking_error:
        return JsonResponse(
            {"success": False, "error": cooking_error},
            status=400
        )

    try:
        category = Category.objects.get(id=category_id)
    except Category.DoesNotExist:
        return JsonResponse(
            {"success": False, "error": "دسته‌بندی انتخاب شده وجود ندارد."},
            status=404
        )

    image_error = _validate_food_image(image)
    if image_error:
        return JsonResponse(
            {"success": False, "error": image_error},
            status=400
        )

    # همهٔ اعتبارسنجی‌ها قبل از نوشتن انجام شد؛ درخواست رد‌شده هیچ ردیف/فایلی
    # در دیتابیس و media باقی نمی‌گذارد.
    food = Food.objects.create(
        category=category,
        name=name,
        description=description,
        price=price,
        stock=stock,
        cooking_minutes=cooking_minutes,
        image=image
    )

    return JsonResponse(
        {
            "success": True,
            "food": {
                "id": food.id,
                "name": food.name,
                "description": food.description,
                "category": food.category.name,
                "category_id": food.category_id,
                "category_icon": food.category.icon,
                "price": food.price,
                "stock": food.stock,
                "cooking_minutes": int(food.cooking_minutes),
                "is_active": food.is_active,
                "image": food.image.url if food.image else ""
            }
        }
    )


# =========================================================
# صفحهٔ مدیریت منو (کارکنان)
# =========================================================

@user_passes_test(lambda user: user.is_staff, login_url="/admin/login/")
def menu_management(request):
    """
    صفحهٔ مدیریت منو: فرم افزودن غذا + فهرست غذای موجود.

    دسته‌ها و غذاها سمت سرور رندر می‌شوند تا صفحه بعد از Refresh هم درست
    باشد و به موفقیت درخواست‌های JS وابسته نباشد.
    """
    categories = Category.objects.prefetch_related("foods").order_by("id")

    return render(
        request,
        "menu_management.html",
        {
            "categories": categories,
            "food_count": Food.objects.count(),
        }
    )


# =========================================================
# ویرایش غذا
# =========================================================

def _parse_non_negative_int(value, label):
    """
    ارزش عددی صحیح و نامنفی را برمی‌گرداند؛ در غیر این صورت پیام خطا.

    Returns:
        tuple[int | None, str | None]
    """
    if isinstance(value, bool):
        return None, f"{label} باید یک عدد صحیح و نامنفی باشد."

    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None, f"{label} را وارد کنید."
        try:
            number = int(cleaned)
        except (ValueError, TypeError):
            return None, f"{label} باید یک عدد صحیح و نامنفی باشد."
    else:
        return None, f"{label} باید یک عدد صحیح و نامنفی باشد."

    if number < 0:
        return None, f"{label} نمی‌تواند منفی باشد."

    return number, None


@_staff_api_required
def update_food(request, id):
    """
    ویرایش غذای موجود (بخشی — فقط کلیدهای ارسال‌شده تغییر می‌کنند).

    ورودی: application/json
        name, price, description, cooking_minutes (و اختیاراً stock)

    ویرایش بخشی است: هر کلیدی که ارسال نشود مقدار فعلی خود را نگه می‌دارد،
    پس تغییر سریع موجودی یا قیمت هیچ‌وقت زمان آماده‌سازی را پاک نمی‌کند.
    """
    if request.method != "PUT":
        return JsonResponse(
            {
                "success": False,
                "error": "PUT only"
            },
            status=405
        )

    try:
        food = Food.objects.get(id=id)
    except Food.DoesNotExist:
        return JsonResponse(
            {
                "success": False,
                "error": "غذا پیدا نشد."
            },
            status=404
        )

    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return JsonResponse(
            {
                "success": False,
                "error": "بدنهٔ درخواست معتبر نیست."
            },
            status=400
        )

    if not isinstance(data, dict):
        return JsonResponse(
            {
                "success": False,
                "error": "بدنهٔ درخواست معتبر نیست."
            },
            status=400
        )

    # ---- نام ----
    name = data.get("name", food.name)
    if not isinstance(name, str):
        return JsonResponse(
            {"success": False, "error": "نام غذا معتبر نیست."},
            status=400
        )

    name = name.strip()
    if not name:
        return JsonResponse(
            {"success": False, "error": "نام غذا نمی‌تواند خالی باشد."},
            status=400
        )

    if len(name) > FOOD_NAME_MAX_LENGTH:
        return JsonResponse(
            {
                "success": False,
                "error": f"نام غذا نباید بیشتر از {FOOD_NAME_MAX_LENGTH} کاراکتر باشد."
            },
            status=400
        )

    # ---- توضیحات ----
    description = data.get("description", food.description)
    if not isinstance(description, str):
        return JsonResponse(
            {"success": False, "error": "توضیحات معتبر نیست."},
            status=400
        )

    description = description.strip()
    if len(description) > FOOD_DESCRIPTION_MAX_LENGTH:
        return JsonResponse(
            {
                "success": False,
                "error": f"توضیحات نباید بیشتر از {FOOD_DESCRIPTION_MAX_LENGTH} کاراکتر باشد."
            },
            status=400
        )

    # ---- قیمت / موجودی ----
    price, price_error = _parse_non_negative_int(data.get("price", food.price), "قیمت")
    if price_error:
        return JsonResponse({"success": False, "error": price_error}, status=400)

    stock, stock_error = _parse_non_negative_int(data.get("stock", food.stock), "موجودی")
    if stock_error:
        return JsonResponse({"success": False, "error": stock_error}, status=400)

    # ---- مدت‌زمان آماده‌سازی ----
    update_fields = ["name", "description", "price", "stock"]
    if "cooking_minutes" in data:
        cooking_minutes, cooking_error = _parse_cooking_minutes(data.get("cooking_minutes"))
        if cooking_error:
            return JsonResponse({"success": False, "error": cooking_error}, status=400)
        food.cooking_minutes = cooking_minutes
        update_fields.append("cooking_minutes")

    food.name = name
    food.description = description
    food.price = price
    food.stock = stock
    food.save(update_fields=update_fields)

    return JsonResponse(
        {
            "success": True,
            "id": food.id,
            "name": food.name,
            "price": food.price,
            "stock": food.stock,
            "cooking_minutes": int(food.cooking_minutes),
            "is_active": food.is_active,
            "description": food.description,
            "category": food.category.name if food.category else "",
            "category_id": food.category_id,
            "image": food.image.url if food.image else "",
            "food": {
                "id": food.id,
                "name": food.name,
                "description": food.description,
                "price": food.price,
                "stock": food.stock,
                "cooking_minutes": int(food.cooking_minutes),
                "is_active": food.is_active,
                "category": food.category.name if food.category else "",
                "category_id": food.category_id,
                "category_icon": food.category.icon if food.category else "",
                "image": food.image.url if food.image else ""
            }
        }
    )


# =========================================================
# فعال / غیرفعال کردن موقت غذا
# =========================================================

@_staff_api_required
def set_food_active(request, id):
    """
    فعال یا غیرفعال کردن موقت یک غذا (بدون حذف رکورد).

    ورودی: application/json
        {"is_active": true | false}

    برخلاف حذف، این عملیات کامل برگشت‌پذیر است: غذا در دیتابیس می‌ماند،
    سفارش‌های قبلی دست‌نخورده‌اند و با یک درخواست دیگر دوباره به منو
    برمی‌گردد. مقدار `stock` (موجودی فیزیکی) هم دست‌نخورده می‌ماند.
    """
    if request.method != "POST":
        return JsonResponse(
            {
                "success": False,
                "error": "POST only"
            },
            status=405
        )

    try:
        food = Food.objects.get(id=id)
    except Food.DoesNotExist:
        return JsonResponse(
            {
                "success": False,
                "error": "غذا پیدا نشد."
            },
            status=404
        )

    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return JsonResponse(
            {
                "success": False,
                "error": "بدنهٔ درخواست معتبر نیست."
            },
            status=400
        )

    if not isinstance(data, dict) or "is_active" not in data:
        return JsonResponse(
            {
                "success": False,
                "error": "وضعیت فعال بودن غذا ارسال نشده است."
            },
            status=400
        )

    raw = data.get("is_active")

    if isinstance(raw, bool):
        is_active = raw
    elif isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
        is_active = raw.strip().lower() == "true"
    else:
        return JsonResponse(
            {
                "success": False,
                "error": "مقدار وضعیت غذا معتبر نیست."
            },
            status=400
        )

    if food.is_active != is_active:
        food.is_active = is_active
        food.save(update_fields=["is_active"])

    return JsonResponse(
        {
            "success": True,
            "is_active": food.is_active,
            "food": {
                "id": food.id,
                "name": food.name,
                "description": food.description,
                "price": food.price,
                "stock": food.stock,
                "is_active": food.is_active,
                "category": food.category.name if food.category else "",
                "category_id": food.category_id,
                "category_icon": food.category.icon if food.category else "",
                "image": food.image.url if food.image else ""
            }
        }
    )


# =========================================================
# حذف غذا
# =========================================================

@_staff_api_required
def delete_food(request, id):
    """
    حذف قطعی غذا (فقط کارکنان).

    اطلاعات سفارش‌های قبلی دست‌نخورده می‌ماند چون OrderItem نام و قیمت را
    خودش نگه می‌دارد و هیچ جدولی به Food ارجاع نمی‌دهد. فایل تصویر هم پاک
    می‌شود تا media/foods بدون استفاده بزرگ نشود.
    """
    if request.method != "DELETE":
        return JsonResponse(
            {
                "success": False,
                "error": "DELETE only"
            },
            status=405
        )

    try:
        food = Food.objects.get(id=id)
    except Food.DoesNotExist:
        return JsonResponse(
            {
                "success": False,
                "error": "این غذا دیگر وجود ندارد.",
                "code": "not_found"
            },
            status=404
        )

    name = food.name
    image = food.image

    food.delete()

    if image:
        try:
            image.delete(save=False)
        except Exception:
            # حذف فایل نباید حذف ردیف را شکست دهد
            pass

    return JsonResponse(
        {
            "success": True,
            "id": id,
            "name": name
        }
    )


# =========================================================
# ثبت سفارش
# کاهش موجودی
# =========================================================

# SQLite فقط یک نویسندهٔ هم‌زمان را تحمل می‌کند و «database is locked»
# می‌دهد. در استقرار تک‌فرایندی، نوشتن سفارش را سریال می‌کنیم؛ Unique
# Constraint همان تضمین نهایی است و این قفل فقط تجربهٔ درخواست دوم را
# از خطای قفل به «همان سفارش قبلی» تبدیل می‌کند.
_SQLITE_WRITE_LOCK = threading.Lock()


def _serialize_sqlite_writes(view_func):
    def wrapper(request, *args, **kwargs):
        if connection.vendor == "sqlite":
            with _SQLITE_WRITE_LOCK:
                return view_func(request, *args, **kwargs)
        return view_func(request, *args, **kwargs)

    wrapper.__name__ = view_func.__name__
    wrapper.__doc__ = view_func.__doc__
    return wrapper


# اگر برای هیچ غذایی زمان آماده‌سازی ثبت نشده باشد، سفارش تازه نباید
# بی‌صدا از برد آشپزخانه غیب شود؛ با این پیش‌فرض وارد آماده‌سازی می‌شود.
DEFAULT_COOKING_MINUTES = 5


def _cooking_queue_minutes():
    """جمع زمان آماده‌سازی سفارش‌هایی که همین حالا در حال پخت‌اند."""
    total = 0
    for other in Order.objects.filter(status=order_status.STATUS_COOKING):
        duration = sum(
            int(i.cooking_minutes) * int(i.quantity)
            for i in other.items.all()
        )
        if duration > 0:
            total += duration
    return total


def _start_cooking(order, fallback_minutes=None):
    """
    سفارش را وارد مرحلهٔ «در حال آماده‌سازی» می‌کند و مهلت پایان پخت را
    تنظیم می‌کند (زمان سفارش + صف سفارش‌های در حال پخت).

    مجموع دقیقه‌های آماده‌سازی را برمی‌گرداند، یا اگر زمان آماده‌سازی
    نامعلوم باشد و `fallback_minutes` هم داده نشده باشد None.
    """
    own_minutes = sum(
        int(i.cooking_minutes) * int(i.quantity) for i in order.items.all()
    )
    if own_minutes <= 0:
        if fallback_minutes is None:
            return None
        own_minutes = fallback_minutes

    total_minutes = own_minutes + _cooking_queue_minutes()

    order.status = order_status.STATUS_COOKING
    order.cooking_started_at = timezone.now()
    order.eta_at = order.cooking_started_at + timedelta(minutes=total_minutes)

    order.save(
        update_fields=["status", "cooking_started_at", "eta_at"]
    )

    return total_minutes


@csrf_exempt
@_serialize_sqlite_writes
@transaction.atomic
def create_order(request):

    if request.method != "POST":

        return JsonResponse(
            {
                "success": False,
                "error": "POST only"
            },
            status=405
        )

    try:

        data = json.loads(request.body)

        table = data.get("table")
        foods = data.get("foods", [])

        # نام فقط برای فاکتور — اختیاریه که فرانت‌اند بفرستدش
        customer_name = (data.get("name") or "").strip()
        customer_phone = (data.get("phone") or "").strip()

        # شناسهٔ پایدار مرورگر مشتری (برای رزرو صندلی و انتقال زمان)
        client_id = (data.get("client_id") or request.headers.get("X-Client-Id") or "").strip()

        # صندلی‌های انتخاب‌شده روی همین میز (مثل ["T3-top","T3-right"])
        seats = data.get("seats") or []
        if not isinstance(seats, list):
            seats = []

        # =========================================================
        # 🔁 Idempotency — هر عملیات منطقی یک کلید یکتا دارد
        # =========================================================
        # این کلید جدا از fingerprint است:
        #   idempotency_key  → جلوگیری از اجرای دوبارهٔ همان عملیات
        idempotency_key = (data.get("idempotency_key") or "").strip()

        if not idempotency_key:
            return JsonResponse(
                {
                    "success": False,
                    "code": "idempotency_key_required",
                    "error": "شناسهٔ یکتای درخواست (idempotency_key) الزامی است."
                },
                status=400
            )

        if not IDEMPOTENCY_KEY_RE.match(idempotency_key):
            return JsonResponse(
                {
                    "success": False,
                    "code": "idempotency_key_invalid",
                    "error": "شناسهٔ یکتای درخواست معتبر نیست."
                },
                status=400
            )

        # =========================================================
        # ✅ اعتبارسنجی SERVER-SIDE شماره میز
        # =========================================================

        try:
            table = validate_table_number(table)
        except ValidationError as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(
                f"Table validation failed: {e.message} "
                f"[table={table}, "
                f"ip={request.META.get('REMOTE_ADDR')}]"
            )

            return JsonResponse(
                {
                    "success": False,
                    "error": str(e.message),
                    "code": e.code
                },
                status=400
            )
        # =========================================================
        # 🔁 Idempotency — بررسی تکرار پیش از بررسی اشغال صندلی
        # =========================================================
        # Retry یک عملیات موفق، صندلی‌های همان سفارش را «اشغال‌شده»
        # می‌بیند؛ بنابراین باید قبل از بررسی تداخل صندلی پاسخ داده شود.
        fingerprint = _order_request_fingerprint(table, seats, foods)

        existing = OrderIdempotencyKey.objects.filter(key=idempotency_key).first()
        if existing is not None:
            return _idempotent_replay_response(request, existing, fingerprint)

        if not isinstance(seats, list) or not seats:

            return JsonResponse(
                {
                    "success": False,
                    "error": "حداقل یک صندلی باید انتخاب شود."
                },
                status=400
            )

        # جلوگیری از رزرو دوباره‌ی صندلی‌هایی که همین الان توسط
        # سفارش فعال دیگری اشغال شده‌اند (وضعیت واقعی، نه فرضی)
        # صندلی‌های سفارش‌های قدیمی‌تر از ۱۰ دقیقه دیگر مشغول نیستند.
        busy_cutoff = timezone.now() - timedelta(minutes=10)
        active_orders = Order.objects.exclude(
            status__in=["done", "rejected"]
        ).filter(created_at__gte=busy_cutoff)
        already_taken = set()
        for active in active_orders:
            try:
                t = int(str(active.table).strip())
            except (ValueError, TypeError):
                t = None
                if active.seats:
                    try:
                        t = int(active.seats.split(",")[0].strip().split("-")[0])
                    except (ValueError, TypeError):
                        t = None
            if t is not None:
                for d in SEAT_DIRECTIONS:
                    already_taken.add(f"{t}-{d}")
            elif active.seats:
                for raw in active.seats.split(","):
                    key = _normalize_seat_key(raw) or raw.strip()
                    if key:
                        already_taken.add(key)

        # رزروهای موقت دیگران (به‌جز همین client) هم اشغال محسوب می‌شوند
        already_taken.update(_reservation_occupied_seats(exclude_client_id=client_id))

        conflicting = [s for s in seats if (_normalize_seat_key(s) or str(s).strip()) in already_taken]
        if conflicting:
            return JsonResponse(
                {
                    "success": False,
                    "error": "متأسفانه یکی از صندلی‌های انتخابی همین الان رزرو شد. لطفاً دوباره انتخاب کنید."
                },
                status=409
            )

        # -------------------------
        # اعتبارسنجی شماره تماس
        # -------------------------
        # اگر مشتری شماره تماس وارد کرده است، باید معتبر باشد
        try:
            customer_phone = validate_optional_phone(customer_phone)
            if customer_phone is None:
                customer_phone = ""
        except ValidationError as e:
            return JsonResponse(
                {
                    "success": False,
                    "error": str(e.message)
                },
                status=400
            )

        if not foods:

            return JsonResponse(
                {
                    "success": False,
                    "error": "سبد خرید خالی است."
                },
                status=400
            )

        total = 0

        order_items = []

        # -------------------------
        # بررسی موجودی
        # -------------------------

        for item in foods:

            food_id = item.get("id")

            try:
                quantity = int(item.get("qty", 0))
            except (ValueError, TypeError):
                quantity = 0

            if quantity <= 0:

                return JsonResponse(
                    {
                        "success": False,
                        "error": "تعداد غذا نامعتبر است."
                    },
                    status=400
                )

            try:

                food = Food.objects.select_for_update().get(
                    id=food_id
                )

            except Food.DoesNotExist:

                return JsonResponse(
                    {
                        "success": False,
                        "error":
                            f"غذا با شناسه {food_id} پیدا نشد."
                    },
                    status=404
                )

            # -------------------------
            # بررسی فعال بودن غذا (مدیریتی)
            # -------------------------
            # پنهان کردن غذا در فرانت‌اند کافی نیست؛ اگر غذا بین نمایش منو و
            # ثبت سفارش غیرفعال شده باشد، سرور باید سفارش را رد کند.
            if not food.is_active:

                return JsonResponse(
                    {
                        "success": False,
                        "code": "food_inactive",
                        "error":
                            f"«{food.name}» در حال حاضر در منو ارائه نمی‌شود."
                    },
                    status=400
                )

            # -------------------------
            # بررسی موجودی
            # -------------------------

            if food.stock < quantity:

                return JsonResponse(
                    {
                        "success": False,
                        "error":
                            f"موجودی «{food.name}» کافی نیست. "
                            f"موجودی فعلی: {food.stock}"
                    },
                    status=400
                )

            total += food.price * quantity

            order_items.append(
                {
                    "food": food,
                    "quantity": quantity
                }
            )

        # -------------------------
        # 🔁 Idempotency — ثبت اتمیک کلید
        # -------------------------
        # ثبت کلید با Unique Constraint. اگر دو درخواست هم‌زمان برسند،
        # فقط یکی موفق می‌شود و دومی نتیجهٔ اولی را برمی‌گرداند.
        try:
            with transaction.atomic():
                idempotency_record = OrderIdempotencyKey.objects.create(
                    key=idempotency_key,
                    fingerprint=fingerprint
                )
        except IntegrityError:
            existing = OrderIdempotencyKey.objects.filter(key=idempotency_key).first()
            if existing is None:
                return JsonResponse(
                    {
                        "success": False,
                        "error": "خطا در ثبت شناسهٔ یکتای سفارش."
                    },
                    status=500
                )
            return _idempotent_replay_response(request, existing, fingerprint)

        # -------------------------
        # ایجاد سفارش
        # -------------------------

        order = Order.objects.create(
            table=table,
            total=total,
            status="new",
            customer_name=customer_name,
            customer_phone=customer_phone,
            seats=",".join(seats)
        )

        # -------------------------
        # ایجاد آیتم‌ها
        # + کاهش موجودی
        # -------------------------

        for item in order_items:

            food = item["food"]
            quantity = item["quantity"]

            OrderItem.objects.create(
                order=order,
                name=food.name,
                quantity=quantity,
                price=food.price,
                cooking_minutes=food.cooking_minutes
            )

            food.stock -= quantity

            food.save(
                update_fields=["stock"]
            )

        idempotency_record.order = order
        idempotency_record.save(update_fields=["order"])

        # رزرو صندلی: در صورت ثبت سفارش، مدت رزرو به ۱۰ دقیقه افزایش
        # می‌یابد و کل میز (همهٔ صندلی‌های آن) تا ~۱۰ دقیقه مشغول
        # می‌ماند تا کسی دیگر روی همان میز ننشیند.
        if client_id:
            now = timezone.now()
            SeatReservation.objects.filter(client_id=client_id).delete()
            table_seats = [f"{table}-{d}" for d in SEAT_DIRECTIONS]
            SeatReservation.objects.create(
                client_id=client_id,
                seats=",".join(table_seats),
                expires_at=now + timedelta(minutes=10),
                order=order,
            )

        # -------------------------
        # شروع خودکار آماده‌سازی
        # -------------------------
        # ستون «سفارش‌های جدید» حذف شده است: سفارش تازه بدون تأیید
        # آشپزخانه مستقیم وارد ستون «در حال آماده‌سازی» می‌شود.
        cooking_minutes = _start_cooking(
            order, fallback_minutes=DEFAULT_COOKING_MINUTES
        )

        # -------------------------
        # 🔐 اعتبارنامهٔ پیگیری اختصاصی سفارش
        # -------------------------
        # توکن خام ذخیره نمی‌شود (فقط nonce و hash). همین توکن در Retry
        # با همان idempotency_key دوباره و بدون تغییر برگردانده می‌شود.
        tracking_token = issue_token(order)
        bind_token_to_session(request, order.id, tracking_token)

        # -------------------------
        # پاسخ
        # -------------------------

        broadcast_order_event("new_order", serialize_order(order))

        return JsonResponse(
            {
                "success": True,
                "order_id": order.id,
                "total": total,
                "status": order.status,
                "total_cooking_minutes": cooking_minutes,
                "tracking_token": tracking_token,
                "tracking_header": TOKEN_HEADER,
                "message":
                    "سفارش ثبت شد و مستقیم وارد آماده‌سازی شد."
            }
        )

    except json.JSONDecodeError:

        return JsonResponse(
            {
                "success": False,
                "error": "اطلاعات ارسال‌شده معتبر نیست."
            },
            status=400
        )

    except Exception as e:

        # خطای غیرمنتظره پس از نوشتن در دیتابیس: کل تراکنش باید برگردد تا
        # سفارش ناقص/کلید سرگردان/کاهش موجودی باقی نماند (Retry سالم بماند).
        transaction.set_rollback(True)

        # رقابت هم‌زمان روی SQLite ممکن است «database is locked» بدهد.
        # اگر درخواست دیگری با همین کلید سفارش را کامل ثبت کرده باشد،
        # به‌جای خطا همان نتیجهٔ سفارش قبلی برگردانده می‌شود.
        if "locked" in str(e).lower():
            seen_key = locals().get("idempotency_key")
            seen_fingerprint = locals().get("fingerprint", "")
            if seen_key:
                for _ in range(10):
                    try:
                        record = (
                            OrderIdempotencyKey.objects
                            .filter(key=seen_key, order__isnull=False)
                            .select_related("order")
                            .first()
                        )
                    except Exception:
                        record = None
                    if record is not None:
                        return _idempotent_replay_response(
                            request, record, seen_fingerprint
                        )
                    time.sleep(0.3)

        return JsonResponse(
            {
                "success": False,
                "error": "خطای داخلی سرور"
            },
            status=500
        )


# =========================================================
# تشخیص مشتری قبلی بر اساس شماره تلفن
# (برای پرکردن خودکار اسم در صفحه‌ی ورود مشتری)
# =========================================================

def check_customer_phone(request):

    # محدودیت نرخ برای جلوگیری از حدس‌زدن تعداد lớn شماره‌های تلفن
    # و افشای نام مشتریان ثبت‌شده.
    ip = _client_ip(request)
    if rate_limited("check-customer-phone", ip, limit=30, window=60):
        return _rate_limited_response()

    phone = (request.GET.get("phone") or "").strip()

    if not phone:
        return JsonResponse(
            {
                "found": False
            }
        )

    order = (
        Order.objects
        .filter(customer_phone=phone)
        .exclude(customer_name="")
        .order_by("-created_at")
        .first()
    )

    if not order:
        return JsonResponse(
            {
                "found": False
            }
        )

    return JsonResponse(
        {
            "found": True,
            "name": order.customer_name
        }
    )


# =========================================================
# وضعیت واقعی صندلی‌ها (نه فرضی)
# صندلی‌های اشغال‌شده = صندلی‌های سفارش‌های فعال
# (سفارش‌هایی که هنوز تحویل داده نشده یا رد نشده‌اند)
# =========================================================

def _cleanup_expired_reservations():
    """رزروهای منقضی‌شده را پاک می‌کند (best-effort)."""
    try:
        SeatReservation.objects.filter(expires_at__lte=timezone.now()).delete()
    except Exception:
        pass


def _reservation_occupied_seats(exclude_client_id=None, exclude_order_id=None):
    """صندلی‌های رزروشده و هنوز منقضی‌نشده."""
    _cleanup_expired_reservations()
    qs = SeatReservation.objects.filter(expires_at__gt=timezone.now())
    if exclude_client_id:
        qs = qs.exclude(client_id=exclude_client_id)
    if exclude_order_id:
        qs = qs.exclude(order_id=exclude_order_id)
    occupied = set()
    for reservation in qs:
        for raw in (reservation.seats or "").split(","):
            key = _normalize_seat_key(raw) or raw.strip()
            if key:
                occupied.add(key)
    return occupied


def get_seats_status(request):

    # صندلی‌های سفارش فعال فقط تا ~۱۰ دقیقه پس از ثبت سفارش مشغول
    # می‌مانند (پس از آن میز آزاد می‌شود حتی اگر سفارش هنوز تحویل
    # داده نشده باشد) — هماهنگ با رزرو ۱۰ دقیقه‌ای پس از سفارش.
    busy_cutoff = timezone.now() - timedelta(minutes=10)
    active_orders = Order.objects.exclude(
        status__in=["done", "rejected"]
    ).exclude(seats="").filter(created_at__gte=busy_cutoff)

    occupied = set()
    now = timezone.now()
    table_timers = {}  # {شمارهٔ میز: ثانیهٔ باقی‌مانده} برای شمارش معکوس کارت میز

    def _bump_table_timer(table_no, seconds):
        if table_no is None:
            return
        try:
            seconds = int(seconds)
        except (TypeError, ValueError):
            return
        if seconds <= 0:
            return
        key = str(table_no)
        if seconds > table_timers.get(key, 0):
            table_timers[key] = seconds

    for order in active_orders:
        try:
            t = int(str(order.table).strip())
        except (ValueError, TypeError):
            t = None
            if order.seats:
                try:
                    t = int(order.seats.split(",")[0].strip().split("-")[0])
                except (ValueError, TypeError):
                    t = None
        if t is not None:
            for d in SEAT_DIRECTIONS:
                occupied.add(f"{t}-{d}")
            _bump_table_timer(
                t,
                int((order.created_at + timedelta(minutes=10) - now).total_seconds()),
            )
        else:
            for seat_key in order.seats.split(","):
                seat_key = seat_key.strip()
                if seat_key:
                    occupied.add(seat_key)

    # رزروهای موقت (۵/۱۰ دقیقه) هم صندلی را اشغال می‌کنند
    occupied.update(_reservation_occupied_seats())

    # زمان باقی‌ماندهٔ هر میز تا آزادشدن (برای شمارش معکوس داخل کارت میز)
    for reservation in SeatReservation.objects.filter(expires_at__gt=now):
        remaining = int((reservation.expires_at - now).total_seconds())
        for raw in (reservation.seats or "").split(","):
            key = _normalize_seat_key(raw) or raw.strip()
            if not key:
                continue
            try:
                table_no = int(key.split("-")[0])
            except (TypeError, ValueError):
                table_no = None
            _bump_table_timer(table_no, remaining)

    return JsonResponse(
        {
            "occupied": sorted(occupied),
            "timers": table_timers
        }
    )


@csrf_exempt
@_serialize_sqlite_writes
@transaction.atomic
def reserve_seats(request):
    """رزرو موقت صندلی‌ها برای یک مشتری (بدون سفارش).

    Body:
        client_id: شناسهٔ پایدار مرورگر (الزامی)
        seats: لیست کلیدهای صندلی (الزامی)
        table: شمارهٔ میز (اختیاری، برای اعتبارسنجی)
        minutes: مدت رزرو (پیش‌فرض ۵)
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    try:
        data = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "درخواست نامعتبر است."}, status=400)

    client_id = (data.get("client_id") or request.headers.get("X-Client-Id") or "").strip()
    if not client_id:
        return JsonResponse({"success": False, "error": "client_id الزامی است."}, status=400)

    seats_raw = data.get("seats") or []
    if not isinstance(seats_raw, list) or not seats_raw:
        return JsonResponse({"success": False, "error": "حداقل یک صندلی باید انتخاب شود."}, status=400)

    # اعتبارسنجی table اختیاری
    table = data.get("table")
    if table is not None:
        try:
            table = validate_table_number(table)
        except ValidationError as e:
            return JsonResponse({"success": False, "error": str(e.message), "code": e.code}, status=400)

    cleaned = []
    for raw in seats_raw:
        key = _normalize_seat_key(raw)
        if key is None:
            return JsonResponse({"success": False, "error": "صندلی انتخاب‌شده نامعتبر است.", "code": "seat_invalid"}, status=400)
        if table is not None and int(key.split("-")[0]) != table:
            return JsonResponse({"success": False, "error": "همهٔ صندلی‌ها باید روی میز انتخاب‌شده باشند.", "code": "seat_table_mismatch"}, status=400)
        if key not in cleaned:
            cleaned.append(key)

    minutes = data.get("minutes", 5)
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        minutes = 5
    if minutes not in (5, 10):
        minutes = 5

    _cleanup_expired_reservations()

    # اشغال توسط سفارش‌های فعال دیگر (کل میز تا ~۱۰ دقیقه بعد از سفارش)
    taken = set()
    busy_cutoff = timezone.now() - timedelta(minutes=10)
    others = Order.objects.exclude(
        status__in=[order_status.STATUS_DONE, order_status.STATUS_REJECTED]
    ).filter(created_at__gte=busy_cutoff)
    for other in others:
        try:
            t = int(str(other.table).strip())
        except (ValueError, TypeError):
            t = None
            if other.seats:
                first = other.seats.split(",")[0].strip()
                try:
                    t = int(first.split("-")[0])
                except (ValueError, TypeError):
                    t = None
        if t is not None:
            for d in SEAT_DIRECTIONS:
                taken.add(f"{t}-{d}")
        elif other.seats:
            for raw in other.seats.split(","):
                key = _normalize_seat_key(raw) or raw.strip()
                if key:
                    taken.add(key)
    # اشغال توسط رزروهای دیگر (به‌جز همین client)
    taken.update(_reservation_occupied_seats(exclude_client_id=client_id))

    conflicting = [key for key in cleaned if key in taken]
    if conflicting:
        return JsonResponse(
            {
                "success": False,
                "code": "seat_taken",
                "error": "متأسفانه یکی از صندلی‌های انتخابی همین الان رزرو شده است.",
            },
            status=409,
        )

    now = timezone.now()
    existing = SeatReservation.objects.filter(client_id=client_id).order_by("-expires_at").first()
    # انتقال زمان باقی‌مانده: اگر رزرو قبلی هنوز معتبر است، همان expires_at حفظ می‌شود
    if existing and existing.expires_at > now:
        expires_at = existing.expires_at
    else:
        expires_at = now + timedelta(minutes=minutes)

    # رزرو قبلی همین client حذف و رزرو جدید ساخته می‌شود (انتقال میز)
    # تعیین شمارهٔ میز برای رزرو کل میز
    try:
        res_table = int(str(table).strip()) if table is not None else int(cleaned[0].split("-")[0])
    except (ValueError, TypeError):
        res_table = None
    if res_table is not None:
        reserved_seats = [f"{res_table}-{d}" for d in SEAT_DIRECTIONS]
    else:
        reserved_seats = list(cleaned)
    SeatReservation.objects.filter(client_id=client_id).delete()
    SeatReservation.objects.create(
        client_id=client_id,
        seats=",".join(reserved_seats),
        expires_at=expires_at,
    )

    return _no_store(JsonResponse({
        "success": True,
        "seats": cleaned,
        "expires_at": expires_at.isoformat(),
        "remaining_seconds": max(0, int((expires_at - now).total_seconds())),
    }))


# =========================================================
# دریافت سفارش‌ها برای داشبورد
# =========================================================

@_kitchen_api_required
def get_orders(request):

    # اگر زمان آماده‌سازی/ارسال سفارشی تمام شده باشد، همان لحظه خودکار
    # به وضعیت بعدی می‌رود.
    advance_expired_cooking_orders()
    advance_expired_ready_orders()
    schedule_next_ready_dispatch()

    orders = Order.objects.filter(
        status__in=[
            "new",
            "cooking",
            "awaiting_confirmation",
            "ready",
            "sent",
            "done",
            "rejected"
        ]
    ).order_by("-id")

    result = [serialize_order(order) for order in orders]

    return JsonResponse(
        result,
        safe=False
    )


# =========================================================
# تایید سفارش
# شروع آماده‌سازی
# =========================================================

@_kitchen_api_required
@_serialize_sqlite_writes
@transaction.atomic
def accept_order(request, id):

    blocked = _customer_token_blocked(request)
    if blocked is not None:
        return blocked

    if request.method != "POST":

        return JsonResponse(
            {
                "success": False,
                "error": "POST only"
            },
            status=405
        )

    try:

        order = Order.objects.get(id=id)

    except Order.DoesNotExist:

        return JsonResponse(
            {
                "success": False,
                "error": "سفارش پیدا نشد."
            },
            status=404
        )

    # فقط از وضعیت‌های ابتدایی مجاز است (چرخهٔ واحد وضعیت‌ها)
    if not order_status.can_transition(order.status, order_status.STATUS_COOKING):

        return JsonResponse(
            {
                "success": False,
                "error": "این سفارش قابل تایید نیست."
            },
            status=400
        )

    # -------------------------
    # شروع آماده‌سازی
    # -------------------------

    # زمان کل = جمع (زمان پخت هر غذا × تعداد) + صف سفارش‌های در حال پخت.
    # اگر هیچ زمان پخت مشخصی روی اقلام ثبت نشده باشد، از پیش‌فرض استفاده
    # نمی‌کنیم؛ تأیید نهایی با خطای قابل فهم رد می‌شود.
    total_cooking_minutes = _start_cooking(order)

    if total_cooking_minutes is None:
        return JsonResponse(
            {
                "success": False,
                "error": "زمان آماده‌سازی برای این سفارش مشخص نیست. ابتدا زمان هر غذا را تعیین کنید."
            },
            status=400
        )

    broadcast_order_event("order_updated", serialize_order(order))

    return JsonResponse(
        {
            "success": True,
            "status": "cooking",
            "eta_at": order.eta_at.isoformat(),
            "total_cooking_minutes": total_cooking_minutes,
            "message":
                "سفارش تایید شد و وارد مرحله آماده‌سازی شد."
        }
    )


# =========================================================
# رد سفارش
# =========================================================

@_kitchen_api_required
@_serialize_sqlite_writes
@transaction.atomic
def reject_order(request, id):

    blocked = _customer_token_blocked(request)
    if blocked is not None:
        return blocked

    if request.method != "POST":

        return JsonResponse(
            {
                "success": False,
                "error": "POST only"
            },
            status=405
        )

    try:

        order = Order.objects.get(id=id)

    except Order.DoesNotExist:

        return JsonResponse(
            {
                "success": False,
                "error": "سفارش پیدا نشد."
            },
            status=404
        )

    if not order_status.can_transition(order.status, order_status.STATUS_REJECTED):

        return JsonResponse(
            {
                "success": False,
                "error":
                    "این سفارش دیگر قابل رد کردن نیست."
            },
            status=400
        )

    order.status = "rejected"

    order.save(
        update_fields=["status"]
    )

    broadcast_order_removed(order.id)

    return JsonResponse(
        {
            "success": True,
            "status": "rejected",
            "message":
                "سفارش توسط رستوران رد شد."
        }
    )


# =========================================================
# آماده شدن سفارش
# =========================================================

@_kitchen_api_required
@_serialize_sqlite_writes
@transaction.atomic
def ready_order(request, id):
    """
    تأیید آماده‌بودن سفارش توسط آشپزخانه.

    پس از تأیید موفق، یک مأموریت ربات به‌صورت خودکار و
    Idempotent برای این سفارش ایجاد می‌شود.
    """
    blocked = _customer_token_blocked(request)
    if blocked is not None:
        return blocked

    if request.method != "POST":
        return JsonResponse(
            {"success": False, "error": "POST only"},
            status=405,
        )

    try:
        order = Order.objects.select_for_update().get(id=id)
    except Order.DoesNotExist:
        return JsonResponse(
            {"success": False, "error": "سفارش پیدا نشد."},
            status=404,
        )

    was_ready = order.status == order_status.STATUS_READY

    # اگر سفارش هنوز ready نشده، انتقال باید مجاز باشد.
    if not was_ready and not order_status.can_transition(
        order.status, order_status.STATUS_READY
    ):
        return JsonResponse(
                        {
                "success": False,
                "error": "این سفارش هنوز در حال آماده‌سازی نیست."
            },
            status=400,
        )


    # Destination must be a valid table number (server-authoritative).
    destination = str(order.table)
    try:
        _validate_destination_table(destination)
    except ValidationError as e:
        return JsonResponse(
            {
                "success": False,
                "error": str(e.message),
                "code": "invalid_destination_table",
            },
            status=400,
        )

    if not was_ready:
        order.status = order_status.STATUS_READY
        # قانون صف ارسال: اگر سفارشی در «ارسال‌شده» باشد یا سفارش دیگری
        # تایمر ارسال داشته باشد، منتظر می‌ماند؛ در غیر این صورت پس از
        # ۲ دقیقه خودکار ارسال می‌شود.
        has_sent = Order.objects.filter(status=order_status.STATUS_SENT).exists()
        has_pending = (
            (not has_sent)
            and Order.objects.filter(
                status=order_status.STATUS_READY, auto_send_at__isnull=False
            ).exists()
        )
        if has_sent or has_pending:
            order.auto_send_at = None
        else:
            order.auto_send_at = timezone.now() + timedelta(minutes=2)
        order.save(update_fields=["status", "auto_send_at"])

    # ایجاد Idempotent مأموریت (OneToOne در DB).
    # اگر مأموریتی برای سفارش ready بدون مأموریت وجود داشته باشد، ساخته می‌شود.
    # کارکنان نباید بتوانند مأموریت تکراری برای سفارشی که هنوز در جریان است رو بسازن.
    existing_mission = getattr(order, "mission", None)
    # Calling "ready" twice is idempotent: the existing mission is returned
    # unchanged. Only block when we would actually create a *replacement*
    # mission for an order whose mission is still active.
    if not was_ready and not can_replace_mission_for_order(existing_mission):
        return JsonResponse(
            {
                "success": False,
                "error": "این سفارش نمی‌تواند مأموریت تکراری داشته باشد.",
                "code": "mission_replace_forbidden",
            },
            status=409,
        )

    try:
        with transaction.atomic():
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
        # پخش رویداد ایجاد مأموریت برای증액 بدنهٔ ربات
        broadcast_order_event(
            "mission_updated",
            {
                "mission_code": mission.mission_code,
                "mission_uid": str(mission.mission_uid),
                "status": mission.status,
                "order_id": order.id,
            },
        )

    if not was_ready:
        broadcast_order_event("order_updated", serialize_order(order))

    return JsonResponse(
        {
            "success": True,
            "status": "ready",
            "message": (
                "سفارش آماده شد و مأموریت ربات ایجاد شد."
                if created
                else "سفارش آماده شد."
            ),
            "mission_id": str(mission.mission_uid),
            "mission_status": mission.status,
            "mission_created": created,
        }
    )


# =========================================================
# ارسال سفارش به ربات
# =========================================================

@_kitchen_api_required
@_serialize_sqlite_writes
@transaction.atomic
def send_order(request, id):
    """
    ارسال سفارش به ربات: از وضعیت ready به sent و پیشبرد مأموریت به in_progress.

    یک مأموریت تازه وضعیت pending دارد (یا ممکن است اصلاً ساخته نشده باشد).
    ارسال فرمان، همان لحظهٔ تحویل به ربات است؛ بنابراین مأموریت مستقیماً از
    pending/queued/assigned به in_progress میرود. ارسال دوباره رد میشود تا
    فرمان دوباره صادر نشود و eta_at بازنویسی نگردد.
    """
    blocked = _customer_token_blocked(request)
    if blocked is not None:
        return blocked

    if request.method != "POST":
        return JsonResponse(
            {"success": False, "error": "POST only"},
            status=405
        )

    try:
        order = Order.objects.select_for_update().get(id=id)
    except Order.DoesNotExist:
        return JsonResponse(
            {"success": False, "error": "سفارش پیدا نشد."},
            status=404
        )

    # Only a ready order may be dispatched. This also rejects a second send,
    # so the travel deadline (eta_at) is never rewritten.
    if order.status != order_status.STATUS_READY:
        return JsonResponse(
            {"success": False, "error": "فقط سفارش آماده را می‌توان ارسال کرد."},
            status=400
        )

    mission = getattr(order, "mission", None)

    # A mission is created on ready_order, but hedge against older/partial
    # data: create it here if it is missing so dispatch never crashes.
    if mission is None:
        destination = str(order.table)
        try:
            _validate_destination_table(destination)
            mission = Mission.objects.create(
                order=order,
                destination_table=destination,
                status=Mission.STATUS_PENDING,
            )
        except (ValidationError, IntegrityError):
            return JsonResponse(
                {"success": False, "error": "ایجاد مأموریت ارسال ناموفق بود."},
                status=400
            )

    # The robot has not necessarily "claimed" the mission (assigned) yet;
    # dispatching it is the moment execution starts.
    if mission.status not in (
        Mission.STATUS_PENDING,
        Mission.STATUS_QUEUED,
        Mission.STATUS_ASSIGNED,
    ):
        return JsonResponse(
            {"success": False, "error": "این مأموریت قابل ارسال نیست."},
            status=400
        )

    order.status = order_status.STATUS_SENT
    order.auto_send_at = None

    # زمان تقریبی رسیدن ربات به میز. پس از این زمان سفارش به «در انتظار
    # تأیید تحویل» می‌رود؛ هیچ‌گاه مستقیماً «تحویل‌شده» نمی‌شود.
    travel_seconds = max(int(getattr(settings, "ROBOT_DELIVERY_SECONDS", 60)), 1)
    order.eta_at = timezone.now() + timedelta(seconds=travel_seconds)

    order.save(update_fields=["status", "eta_at", "auto_send_at"])

    broadcast_order_event("order_updated", serialize_order(order))

    # اسلات ارسال خالی نیست (همین سفارش sent شد)؛ زمان‌بندی بعدی بعداً
    # هنگام خالی شدن اسلات انجام می‌شود.
    schedule_next_ready_dispatch()

    # ارسال سفارش → پیشبرد مأموریت به in_progress
    mission.status = Mission.STATUS_IN_PROGRESS
    mission.started_at = timezone.now()
    mission.save(update_fields=["status", "started_at"])
    broadcast_order_event(
        "mission_updated",
        {
            "mission_code": mission.mission_code,
            "mission_uid": str(mission.mission_uid),
            "status": mission.status,
            "started_at": mission.started_at.isoformat(),
            "order_id": order.id,
        },
    )

    return JsonResponse(
        {
            "success": True,
            "status": order.status,
            "eta_at": order.eta_at.isoformat(),
            "message": "سفارش برای ربات ارسال شد.",
            "mission_code": mission.mission_code,
        }
    )


# =========================================================
# ارسال مأموریت به ربات (Mission Dispatch API)
# =========================================================

from .mission_dispatch import DispatchError, dispatch_mission


@_kitchen_api_required
def dispatch_mission_api(request):
    """POST /api/missions/dispatch/ — ارسال استاندارد فرمان حرکت به ربات.

    ورودی (حداقل): {"mission_uid": "<uuid>"} یا {"mission_code": "MSN-000001"}
    اختیاری: {"robot_id": "..."}، {"parameters": {...}}
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "code": "method_not_allowed",
                             "error": "POST only"}, status=405)

    try:
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, TypeError):
        return JsonResponse({"success": False, "code": "invalid_json",
                             "error": "بدنه درخواست نامعتبر است."}, status=400)

    try:
        result = dispatch_mission(
            mission_uid=data.get("mission_uid"),
            mission_code=data.get("mission_code"),
            robot_id=data.get("robot_id"),
            parameters=data.get("parameters"),
        )
    except DispatchError as exc:
        return JsonResponse({"success": False, "code": exc.code, "error": exc.message},
                            status=exc.http_status)

    return JsonResponse(result, status=200)


# =========================================================
# مأموریت‌های ربات (Mission API)
# =========================================================

@_kitchen_api_required
def list_missions(request):
    """فهرست مأموریت‌های ربات با امکان فیلتر و جست‌وجو."""
    if request.method != "GET":
        return JsonResponse({"success": False, "error": "GET only"}, status=405)

    # پارامترهای فیلتر و جست‌وجو
    status_filter = request.GET.get("status", "").strip()
    table_filter = request.GET.get("table", "").strip()
    search = request.GET.get("q", "").strip()
    robot_filter = request.GET.get("robot", "").strip()

    missions = Mission.objects.select_related("order").all()

    if status_filter and status_filter in dict(Mission.STATUS_CHOICES).keys():
        missions = missions.filter(status=status_filter)

    if table_filter:
        missions = missions.filter(destination_table=table_filter)

    if robot_filter:
        missions = missions.filter(robot_id=robot_filter)

    if search:
        missions = missions.filter(
            models.Q(mission_code__icontains=search)
            | models.Q(mission_uid__icontains=search)
            | models.Q(order__id__icontains=search)
            | models.Q(destination_table__icontains=search)
        )

    result = []
    for m in missions:
        result.append({
            "mission_code": m.mission_code,
            "mission_uid": str(m.mission_uid),
            "status": m.status,
            "destination_table": m.destination_table,
            "robot_id": m.robot_id,
            "order_id": m.order_id,
            "order_table": m.order.table,
            "created_at": m.created_at.isoformat(),
            "started_at": m.started_at.isoformat() if m.started_at else None,
            "completed_at": m.completed_at.isoformat() if m.completed_at else None,
        })

    return JsonResponse({
        "success": True,
        "missions": result,
        "count": len(result),
    })


@_kitchen_api_required
def get_mission_detail(request, mission_uid):
    """جزئیات یک مأموریت بر اساس mission_uid."""
    if request.method != "GET":
        return JsonResponse({"success": False, "error": "GET only"}, status=405)

    try:
        mission = Mission.objects.select_related("order").get(mission_uid=mission_uid)
    except Mission.DoesNotExist:
        return JsonResponse(
            {"success": False, "error": "مأموریت پیدا نشد."}, status=404
        )

    return JsonResponse({
        "success": True,
        "mission": {
            "mission_code": mission.mission_code,
            "mission_uid": str(mission.mission_uid),
            "status": mission.status,
            "destination_table": mission.destination_table,
            "robot_id": mission.robot_id,
            "order_id": mission.order_id,
            "order": {
                "id": mission.order.id,
                "table": mission.order.table,
                "customer_name": mission.order.customer_name,
                "total": mission.order.total,
                "status": mission.order.status,
                "created_at": mission.order.created_at.isoformat(),
            },
            "created_at": mission.created_at.isoformat(),
            "started_at": mission.started_at.isoformat() if mission.started_at else None,
            "completed_at": mission.completed_at.isoformat() if mission.completed_at else None,
            "error_message": mission.error_message,
        },
    })


@_kitchen_api_required
def update_mission_status(request, mission_uid):
    """تغییر وضعیت مأموریت (رویداد از زبان ربات).

    بدنه: {"status": "assigned|in_progress|completed|failed|cancelled"}
    optional: {"robot_id": "..."}, {"error_message": "..."}
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    try:
        mission = Mission.objects.select_for_update().get(mission_uid=mission_uid)
    except Mission.DoesNotExist:
        return JsonResponse(
            {"success": False, "error": "مأموریت پیدا نشد."},
            status=404
        )

    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return JsonResponse(
            {"success": False, "error": "بدنه نامعتبر."}, status=400
        )

    new_status = data.get("status", "").strip()
    # Validate the status value first: an unknown status is a bad request
    # (400), not a transition conflict.
    if new_status not in dict(Mission.STATUS_CHOICES):
        return JsonResponse(
            {"success": False, "error": f"وضعیت نامعتبر: {new_status!r}"},
            status=400
        )
    if not mission_status.can_transition(mission.status, new_status):
        return JsonResponse(
            {
                "success": False,
                "error": f"انتقال غیرمجاز: {mission.status!r} → {new_status!r}",
            },
            status=409,
        )

    mission.status = new_status
    if new_status == Mission.STATUS_ASSIGNED and not mission.robot_id:
        mission.robot_id = (data.get("robot_id") or "").strip() or mission.robot_id
    if new_status == Mission.STATUS_IN_PROGRESS and not mission.started_at:
        mission.started_at = timezone.now()
    if new_status == Mission.STATUS_COMPLETED and not mission.completed_at:
        mission.completed_at = timezone.now()
    if new_status in (Mission.STATUS_FAILED, Mission.STATUS_CANCELLED):
        if data.get("error_message"):
            mission.error_message = (data["error_message"] or "").strip()
        if not mission.completed_at:
            mission.completed_at = timezone.now()

    mission.save(update_fields=[
        "status",
        "robot_id",
        "started_at",
        "completed_at",
        "error_message",
    ])

    broadcast_order_event(
        "mission_updated",
        {
            "mission_code": mission.mission_code,
            "mission_uid": str(mission.mission_uid),
            "status": mission.status,
            "robot_id": mission.robot_id,
            "order_id": mission.order_id,
        },
    )

    return JsonResponse({
        "success": True,
        "mission_code": mission.mission_code,
        "status": mission.status,
        "message": "وضعیت مأموریت به‌روزرسانی شد.",
    })


@_kitchen_api_required
@transaction.atomic
def cancel_mission(request, mission_uid):
    """لغو مأموریت (فقط از وضعیت‌های فعال).

    بدنه اختیاری: {"reason": "..."}
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    # Optional JSON body: {"reason": "..."}. Be tolerant of an empty body.
    try:
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            data = {}
    except (json.JSONDecodeError, TypeError):
        data = {}

    from .mission_cancel import CancelError, cancel_mission as cancel_service

    try:
        result = cancel_service(
            mission_uid=mission_uid,
            reason=data.get("reason") or "",
        )
    except CancelError as exc:
        return JsonResponse(
            {"success": False, "code": exc.code, "error": exc.message},
            status=exc.http_status,
        )

    # رویداد لغو — هم برای لغو نهایی و هم برای لغوِ ارسالشده ولی تأییدنشده.
    broadcast_order_event(
        "mission_updated",
        {
            "mission_code": result["mission_code"],
            "mission_uid": result["mission_uid"],
            "status": result["status"],
            "robot_id": result["robot_id"],
            "order_id": result["order_id"],
            "cancelled": result["status"] == Mission.STATUS_CANCELLED,
            "cancel_status": result["cancel_status"],
            "cancel_confirmed": result["confirmed"],
        },
    )

    return JsonResponse(result, status=200)


# =========================================================
# دریافت دسته‌بندی‌ها
# =========================================================

def get_categories(request):
    categories = Category.objects.all()
    result = []
    for cat in categories:
        result.append({
            "id": cat.id,
            "name": cat.name,
            "icon": cat.icon
        })
    return JsonResponse(result, safe=False)


# =========================================================
# ایجاد دسته‌بندی جدید
# =========================================================

CATEGORY_NAME_MAX_LENGTH = 100


@_staff_api_required
def create_category(request):
    """
    ایجاد دسته‌بندی جدید (فقط کارکنان).

    اگر دسته‌ای با همین نام (پس از trim، بدون حساسیت به بزرگی/کوچکی)
    وجود داشته باشد، همان دسته با existing=true برگردانده می‌شود تا
    دو دستهٔ هم‌نام و غذای پراکنده ساخته نشود.
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    name = (request.POST.get("name") or "").strip()
    icon = (request.POST.get("icon") or "🍽").strip() or "🍽"

    if not name:
        return JsonResponse(
            {"success": False, "error": "نام دسته وارد نشده است."},
            status=400
        )

    if len(name) > CATEGORY_NAME_MAX_LENGTH:
        return JsonResponse(
            {
                "success": False,
                "error": f"نام دسته نباید بیشتر از {CATEGORY_NAME_MAX_LENGTH} کاراکتر باشد."
            },
            status=400
        )

    if len(icon) > 50:
        icon = icon[:50]

    existing = Category.objects.filter(name__iexact=name).first()
    if existing is not None:
        return JsonResponse(
            {
                "success": True,
                "existing": True,
                "category": {
                    "id": existing.id,
                    "name": existing.name,
                    "icon": existing.icon
                }
            }
        )

    try:
        category = Category.objects.create(name=name, icon=icon)
    except Exception:
        return JsonResponse(
            {"success": False, "error": "ایجاد دسته‌بندی انجام نشد."},
            status=500
        )

    return JsonResponse(
        {
            "success": True,
            "existing": False,
            "category": {
                "id": category.id,
                "name": category.name,
                "icon": category.icon
            }
        }
    )


# =========================================================
# دریافت اطلاعات یک سفارش
# برای صفحه Tracking مشتری
# =========================================================

# =========================================================
# 🔐 پیگیری امن سفارش — فقط برای مالک سفارش
# =========================================================

# پاسخ یکسان برای «سفارش وجود ندارد» و «توکن نامعتبر است»؛ این‌طور
# شناسهٔ سفارش‌ها قابل شمارش (enumeration) نیست.
TRACKING_NOT_FOUND = {
    "success": False,
    "code": "order_not_found_or_unauthorized",
    "error": "سفارش مورد نظر یافت نشد یا دسترسی به آن مجاز نیست.",
}


def _customer_token_blocked(request):
    """
    توکن پیگیری مشتری هیچ‌گاه مجوز عملیات آشپزخانه/مدیریت نیست.

    اگر درخواستی با توکن پیگیری مشتری به APIهای تغییر وضعیت برسد، رد
    می‌شود تا اعتبارنامهٔ مشتری به ابزار کنترل سفارش/ربات تبدیل نشود.
    """
    if request_carries_customer_token(request):
        return JsonResponse(
            {
                "success": False,
                "code": "customer_token_not_allowed",
                "error": "این عملیات برای اعتبارنامهٔ پیگیری مشتری مجاز نیست."
            },
            status=403
        )
    return None


def _client_ip(request):
    return request.META.get("REMOTE_ADDR") or "unknown"


def _no_store(response):
    response["Cache-Control"] = "no-store, private"
    return response


def _tracking_denied_response():
    return _no_store(JsonResponse(TRACKING_NOT_FOUND, status=404))


def _rate_limited_response():
    return _no_store(
        JsonResponse(
            {
                "success": False,
                "code": "rate_limited",
                "error": "تعداد درخواست‌ها بیش از حد مجاز است. لطفاً کمی بعد دوباره تلاش کنید."
            },
            status=429
        )
    )


def _order_progress(order):
    """درصد پیشرفت و زمان باقی‌مانده — هر دو از منبع واحد وضعیت‌ها."""
    return (
        order_status.progress_for(order),
        order_status.remaining_seconds_for(order),
    )


def _tracking_steps(order):
    """مراحل پیگیری مشتری؛ از همان تعریف مشترک Backend."""
    return order_status.steps_for(order.status)


def _serialize_customer_order(order):
    """
    Serializer مخصوص «پیگیری مشتری» — جدا از serialize_order مدیریتی.

    فقط اطلاعاتی که مشتری برای پیگیری سفارش خودش لازم دارد برمی‌گردد:
    شمارهٔ سفارش، میز، وضعیت، اقلام، مبلغ و زمان‌ها. اطلاعات داخلی
    (نام/تلفن مشتری، صندلی‌ها، توکن‌ها، داده‌های آشپزخانه و ربات) هیچ‌گاه
    در این پاسخ نیست.
    """
    progress, remaining_seconds = _order_progress(order)

    items = [
        {
            "name": item.name,
            "quantity": item.quantity,
            "price": item.price,
        }
        for item in order.items.all()
    ]

    return {
        "success": True,
        "id": order.id,
        "table": order.table,
        "status": order.status,
        "status_label": order_status.status_label(order.status),
        "total": order.total,
        "items": items,
        "item_count": sum(item["quantity"] for item in items),
        "progress": progress,
        "remaining_seconds": remaining_seconds,
        "steps": _tracking_steps(order),
        "eta_at": order.eta_at.isoformat() if order.eta_at else None,
        "customer_confirmed": order.customer_confirmed,
        "created_at": order.created_at.isoformat(),
        "rejected": order.status == order_status.STATUS_REJECTED,
        "cancelled": order_status.is_cancelled(order.status),
        "unknown_status": order_status.is_unknown(order.status),
    }


def get_order(request, id):
    """
    دریافت اطلاعات یک سفارش برای پیگیری مشتری.

    امنیت:
      - شناسهٔ سفارش به‌تنهایی هیچ مجوزی نمی‌دهد.
      - توکن پیگیری فقط از Header (X-Order-Token / Authorization: Bearer)
        یا Session همین مرورگر خوانده می‌شود؛ هرگز از URL.
      - توکن سفارش دیگر و توکن نامعتبر هر دو همان 404 عمومی هستند.
      - هر IP سقف درخواست (و سقف سخت‌تر برای تلاش‌های ناموفق) دارد.
      - این Endpoint فقط خواندن است و هیچ تغییری در سفارش ایجاد نمی‌کند.
    """
    if request.method not in ("GET", "HEAD"):
        return JsonResponse(
            {"success": False, "error": "GET only"},
            status=405
        )

    ip = _client_ip(request)

    if rate_limited("track-order", ip, limit=60, window=60):
        return _rate_limited_response()

    order = (
        Order.objects
        .prefetch_related("items")
        .filter(id=id)
        .first()
    )

    authorized = False
    if order is not None:
        authorized, _token = authorize_order_request(request, order)

    if not authorized:
        # تلاش‌های ناموفق (حدس توکن/شناسه) سقف سخت‌تری دارند
        if rate_limited("track-order-fail", ip, limit=20, window=60):
            return _rate_limited_response()
        return _tracking_denied_response()

    return _no_store(JsonResponse(_serialize_customer_order(order)))


# =========================================================
# تنظیم تایمر آماده‌سازی/تحویل (+۵ / -۵ دقیقه)
# =========================================================

@_kitchen_api_required
@_serialize_sqlite_writes
@transaction.atomic
def adjust_order_timer(request, id):

    blocked = _customer_token_blocked(request)
    if blocked is not None:
        return blocked

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    try:
        order = Order.objects.get(id=id)
    except Order.DoesNotExist:
        return JsonResponse({"success": False, "error": "سفارش پیدا نشد."}, status=404)

    if order.status != order_status.STATUS_COOKING or not order.eta_at:
        return JsonResponse(
            {"success": False, "error": "این سفارش الان قابل تنظیم تایمر نیست."},
            status=400
        )

    try:
        data = json.loads(request.body)
        delta_minutes = int(data.get("delta_minutes", 0))
    except (json.JSONDecodeError, ValueError, TypeError):
        return JsonResponse({"success": False, "error": "مقدار نامعتبر است."}, status=400)

    new_eta = order.eta_at + timedelta(minutes=delta_minutes)

    # یه -۵ نباید تایمر رو فوری صفر/منفی کنه؛ حداقل ۱۰ ثانیه نگه می‌داریم
    min_eta = timezone.now() + timedelta(seconds=10)
    if new_eta < min_eta:
        new_eta = min_eta

    order.eta_at = new_eta
    order.save(update_fields=["eta_at"])

    broadcast_order_event("order_updated", serialize_order(order))

    return JsonResponse({"success": True, "eta_at": order.eta_at.isoformat()})


# =========================================================
# تنظیم زمان پخت هر غذا (minutes) — تایمر ویژهٔ آماده‌سازی
# =========================================================

@_kitchen_api_required
@_serialize_sqlite_writes
@transaction.atomic
def set_item_cooking_minutes(request, id, item_id):

    blocked = _customer_token_blocked(request)
    if blocked is not None:
        return blocked

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    try:
        order = Order.objects.get(id=id)
    except Order.DoesNotExist:
        return JsonResponse({"success": False, "error": "سفارش پیدا نشد."}, status=404)

    try:
        item = order.items.get(id=item_id)
    except OrderItem.DoesNotExist:
        return JsonResponse({"success": False, "error": "غذا پیدا نشد."}, status=404)

    if order.status != order_status.STATUS_COOKING or not order.cooking_started_at:
        return JsonResponse(
            {"success": False, "error": "این سفارش الان قابل تنظیم تایمر نیست."},
            status=400
        )

    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, ValueError, TypeError):
        return JsonResponse({"success": False, "error": "مقدار نامعتبر است."}, status=400)

    if not isinstance(data, dict):
        return JsonResponse({"success": False, "error": "مقدار نامعتبر است."}, status=400)

    # همان سیاست منو: فقط عدد صحیح مثبت؛ صفر/منفی/متنی ذخیره نمی‌شود.
    minutes, minutes_error = _parse_cooking_minutes(data.get("minutes"))
    if minutes_error:
        return JsonResponse({"success": False, "error": minutes_error}, status=400)

    item.cooking_minutes = minutes
    item.save(update_fields=["cooking_minutes"])

    total_minutes = sum(
        int(i.cooking_minutes) * int(i.quantity) for i in order.items.all()
    )
    if total_minutes > 0 and order.cooking_started_at:
        order.eta_at = order.cooking_started_at + timedelta(minutes=total_minutes)
        order.save(update_fields=["eta_at"])

    broadcast_order_event("order_updated", serialize_order(order))

    return JsonResponse(
        {
            "success": True,
            "cooking_minutes": int(item.cooking_minutes),
            "eta_at": order.eta_at.isoformat() if order.eta_at else None,
            "total_cooking_minutes": total_minutes,
        }
    )


# =========================================================
# پاسخ مشتری به «سفارشت رو گرفتی؟» بعد از اتمام تایمر
# =========================================================

@_serialize_sqlite_writes
@transaction.atomic
def customer_confirm_order(request, id):

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    try:
        order = Order.objects.get(id=id)
    except Order.DoesNotExist:
        return JsonResponse({"success": False, "error": "سفارش پیدا نشد."}, status=404)

    # فقط مالک سفارش (با توکن همان سفارش) می‌تواند پاسخ تأیید بدهد
    authorized, _token = authorize_order_request(request, order)
    if not authorized:
        if rate_limited("track-confirm-fail", _client_ip(request), limit=20, window=60):
            return _rate_limited_response()
        return _tracking_denied_response()

    if not order_status.can_transition(order.status, order_status.STATUS_DONE):
        return JsonResponse(
            {"success": False, "error": "این سفارش الان منتظر تأیید نیست."},
            status=400
        )

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = {}

    received = bool(data.get("received"))
    order.customer_confirmed = received

    if received:
        order.status = "done"
        order.save(update_fields=["customer_confirmed", "status"])
        broadcast_order_removed(order.id)
    else:
        # می‌مونه رو awaiting_confirmation ولی با پرچم قرمز روی داشبورد
        # آشپزخانه، تا شف دستی بررسی/رسیدگی کنه.
        order.save(update_fields=["customer_confirmed"])
        broadcast_order_event("order_updated", serialize_order(order))

    return JsonResponse({"success": True, "status": order.status})


# =========================================================
# 🔄 تغییر میز و صندلی سفارش توسط خود مشتری
# =========================================================

# تا وقتی غذا در آشپزخانه است، مشتری می‌تواند میزش را عوض کند.
# به‌محض رسیدن سفارش به ستون «آمادهٔ ارسال» (ready) مقصد قطعی می‌شود؛
# همچنین پس از «ارسال‌شده» (ربات در مسیر) یا تحویل/رد تغییر ممنوع است
# تا غذا به میز اشتباه نرود.
SEAT_CHANGE_BLOCKED_STATUSES = {
    order_status.STATUS_READY,
    order_status.STATUS_SENT,
    order_status.STATUS_AWAITING_CONFIRMATION,
    order_status.STATUS_DONE,
    order_status.STATUS_REJECTED,
}

SEAT_DIRECTIONS = ("top", "right", "bottom", "left")

# کلید صندلی مثل "3-top" یا "T3-top" (هر دو قالب در داده‌ها وجود دارد)
SEAT_KEY_RE = re.compile(r"^[Tt]?(\d+)-(top|right|bottom|left)$")


def _normalize_seat_key(value):
    """کلید صندلی را به قالب یکسان ``<table>-<direction>`` برمی‌گرداند.

    کلیدهای ذخیره‌شده در داده‌های قدیمی با پیشوند ``T`` هستند و کلیدهای
    سمت رابط مشتری بدون آن؛ برای مقایسهٔ درست اشغال صندلی هر دو یکی می‌شوند.
    """
    if not isinstance(value, str):
        return None
    match = SEAT_KEY_RE.match(value.strip())
    if not match:
        return None
    return f"{int(match.group(1))}-{match.group(2)}"


def _parse_change_seats(seats, table):
    """اعتبارسنجی صندلی‌های درخواست تغییر میز؛ همه باید روی ``table`` باشند."""
    if not isinstance(seats, list) or not seats:
        raise ValidationError(
            "حداقل یک صندلی باید انتخاب شود.", code="seat_required"
        )

    cleaned = []
    for raw in seats:
        key = _normalize_seat_key(raw)
        if key is None:
            raise ValidationError("صندلی انتخاب‌شده نامعتبر است.", code="seat_invalid")
        if int(key.split("-")[0]) != table:
            raise ValidationError(
                "همهٔ صندلی‌ها باید روی میز انتخاب‌شده باشند.",
                code="seat_table_mismatch",
            )
        if key not in cleaned:
            cleaned.append(key)

    return cleaned


def _seats_taken_by_other_orders(order_id):
    """صندلی‌های اشغال‌شده توسط سفارش‌های فعال دیگر (به‌جز همین سفارش)."""
    taken = set()
    busy_cutoff = timezone.now() - timedelta(minutes=10)
    others = (
        Order.objects
        .exclude(id=order_id)
        .exclude(status__in=[order_status.STATUS_DONE, order_status.STATUS_REJECTED])
        .filter(created_at__gte=busy_cutoff)
    )
    for other in others:
        if not other.seats:
            continue
        try:
            t = int(str(other.table).strip())
        except (ValueError, TypeError):
            t = None
            try:
                t = int(other.seats.split(",")[0].strip().split("-")[0])
            except (ValueError, TypeError):
                t = None
        if t is not None:
            for d in SEAT_DIRECTIONS:
                taken.add(f"{t}-{d}")
        else:
            for raw in other.seats.split(","):
                key = _normalize_seat_key(raw) or raw.strip()
                if key:
                    taken.add(key)
    return taken


@_serialize_sqlite_writes
@transaction.atomic
def change_order_seat(request, id):
    """
    تغییر میز/صندلی یک سفارش فعال توسط صاحب همان سفارش.

    قواعد:
      - فقط با توکن پیگیری همان سفارش (یا Session همین مرورگر).
      - سفارشی که به «ارسال‌شده»/«تحویل‌شده»/«رد‌شده» رسیده باشد تغییر نمی‌کند.
      - میز جدید باید با میز قبلی متفاوت و شماره‌اش معتبر باشد.
      - صندلی‌های انتخابی باید آزاد باشند.
      - مقصد مأموریت ربات (اگر هنوز فعال است) هم به میز جدید منتقل می‌شود
        تا غذا به همان میزی برود که مشتری دوباره انتخاب کرده است.
    """
    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    if rate_limited("change-seat", _client_ip(request), limit=30, window=60):
        return _rate_limited_response()

    order = Order.objects.select_for_update().filter(id=id).first()

    authorized = False
    if order is not None:
        authorized, _token = authorize_order_request(request, order)

    if not authorized:
        if rate_limited("change-seat-fail", _client_ip(request), limit=20, window=60):
            return _rate_limited_response()
        return _tracking_denied_response()

    if order.status in SEAT_CHANGE_BLOCKED_STATUSES:
        return _no_store(
            JsonResponse(
                {
                    "success": False,
                    "code": "seat_change_blocked",
                    "error": (
                        "سفارش شما به مرحلهٔ آمادهٔ ارسال رسیده و مقصد آن قطعی شده است؛ "
                        "تغییر میز و صندلی امکان‌پذیر نیست."
                    ),
                },
                status=409,
            )
        )

    try:
        data = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse(
            {"success": False, "error": "درخواست نامعتبر است."}, status=400
        )

    try:
        table = validate_table_number(data.get("table"))
    except ValidationError as e:
        return JsonResponse(
            {"success": False, "error": str(e.message), "code": e.code},
            status=400,
        )

    try:
        old_table = int(str(order.table).strip())
    except (ValueError, TypeError):
        old_table = None

    if old_table == table:
        return JsonResponse(
            {
                "success": False,
                "code": "same_table",
                "error": "میز جدید باید با میز فعلی شما فرق کند.",
            },
            status=400,
        )

    try:
        seat_keys = _parse_change_seats(data.get("seats"), table)
    except ValidationError as e:
        return JsonResponse(
            {"success": False, "error": str(e.message), "code": e.code},
            status=400,
        )

    taken = _seats_taken_by_other_orders(order.id)
    taken.update(_reservation_occupied_seats(exclude_order_id=order.id))
    conflicting = [key for key in seat_keys if key in taken]
    if conflicting:
        return JsonResponse(
            {
                "success": False,
                "code": "seat_taken",
                "error": (
                    "متأسفانه یکی از صندلی‌های انتخابی همین الان رزرو شده است. "
                    "لطفاً صندلی دیگری انتخاب کنید."
                ),
            },
            status=409,
        )

    order.table = str(table)
    order.seats = ",".join(seat_keys)
    order.save(update_fields=["table", "seats"])

    # انتقال زمان باقی‌ماندهٔ رزرو به میز جدید (بدون تغییر expires_at)؛
    # کل میز جدید (همهٔ صندلی‌های آن) تا پایان همان مهلت مشغول می‌ماند.
    reservation = SeatReservation.objects.filter(order=order).order_by("-expires_at").first()
    if reservation is not None:
        new_table_seats = [f"{table}-{d}" for d in SEAT_DIRECTIONS]
        reservation.seats = ",".join(new_table_seats)
        reservation.save(update_fields=["seats", "updated_at"])

    # مأموریت ربات هنوز اجرا نشده است (وگرنه سفارش sent بود)؛ مقصدش را
    # هم به میز جدید تغییر می‌دهیم تا فرمان حرکت به میز قدیمی نرود.
    mission = getattr(order, "mission", None)
    if mission is not None and mission_status.is_active(mission.status):
        mission.destination_table = str(table)
        mission.save(update_fields=["destination_table"])
    else:
        mission = None

    broadcast_order_event("order_updated", serialize_order(order))

    return _no_store(
        JsonResponse(
            {
                "success": True,
                "order_id": order.id,
                "table": table,
                "seats": seat_keys,
                "table_label": f"میز {table} ({len(seat_keys)} صندلی)",
                "status": order.status,
                "mission_updated": mission is not None,
                "message": "میز و صندلی سفارش شما با موفقیت تغییر کرد.",
            }
        )
    )


# =========================================================
# رسیدگی شف به سفارشی که مشتری گفته «نرسیده»
# =========================================================

@_kitchen_api_required
@_serialize_sqlite_writes
@transaction.atomic
def resolve_order_issue(request, id):

    blocked = _customer_token_blocked(request)
    if blocked is not None:
        return blocked

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "POST only"}, status=405)

    try:
        order = Order.objects.get(id=id)
    except Order.DoesNotExist:
        return JsonResponse({"success": False, "error": "سفارش پیدا نشد."}, status=404)

    if order.status != "awaiting_confirmation" or order.customer_confirmed is not False:
        return JsonResponse(
            {"success": False, "error": "این سفارش الان مورد بررسی نداره."},
            status=400
        )

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        data = {}

    action = data.get("action")

    if action == "retry":
        order.status = "cooking"
        order.cooking_started_at = timezone.now()
        own_cooking_minutes = sum(
            int(i.cooking_minutes) * int(i.quantity) for i in order.items.all()
        )
        queue_minutes = 0
        for other in Order.objects.filter(status="cooking"):
            other_duration = sum(
                int(i.cooking_minutes) * int(i.quantity)
                for i in other.items.all()
            )
            if other_duration > 0:
                queue_minutes += other_duration
        total_cooking_minutes = own_cooking_minutes + queue_minutes
        if total_cooking_minutes > 0:
            order.eta_at = order.cooking_started_at + timedelta(
                minutes=total_cooking_minutes
            )
        order.customer_confirmed = None
        order.save(update_fields=["status", "cooking_started_at", "eta_at", "customer_confirmed"])
        broadcast_order_event("order_updated", serialize_order(order))
    elif action == "done":
        order.status = "done"
        order.save(update_fields=["status"])
        broadcast_order_removed(order.id)
        schedule_next_ready_dispatch()
    else:
        return JsonResponse({"success": False, "error": "عملیات نامعتبر."}, status=400)

    return JsonResponse({"success": True, "status": order.status})