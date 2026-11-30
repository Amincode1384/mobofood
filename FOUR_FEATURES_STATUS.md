# وضعیت چهار قابلیت ناقص EnjiNex — بررسی پایه

تاریخ بررسی: 2026-11-30
HEAD اولیه: `321a8eb` (branch `master`) — بروزتر از `9e12a86` ذکرشده در پرامپت.

## خلاصه وضعیت قبل از تغییر

| آیتم | قابلیت | وضعیت واقعی قبل از کار | شکاف اصلی |
|---|---|---|---|
| 44 | صف مأموریتها | مدل `Mission` دارای `queued_at` و وضعیت `queued` است؛ `dispatch_mission` هنگام ارسال وضعیت را `queued` میکند. | هیچ Worker/صفهای واقعی وجود ندارد: کسی مأموریت بعدی را انتخاب نمیکند، اولویتهایی وجود ندارد، تلاشها و Crash قابل شناسایی نیستند. `run_timer_watcher` فقط timers سفارش را پردازش میکند. |
| 47 | لغو مأموریت | API `/api/missions/<uuid>/cancel/` و وضعیت `cancelled` موجود است؛ فقط وضعیت را تغییر میدهد. | فرمان لغو به لایه ارتباطی ربات ارسال نمیشود، نتیجه/تأییدیه ثبت نمیشود، علت لغو بهطور ساختاریافته ذخیره نمیشود، لغو در حال اجرا نامشخص میماند. |
| 53 | Timeout و Retry | `ROBOT_ACK_TIMEOUT_SECONDS` در تنظیمات هست؛ `InMemoryRobotTransport` timeout شبیهسازی میکند و `dispatch_mission` آن را `failed` + `robot_timeout` ثبت میکند. | timeout در مسیر `ChannelRobotTransport` اعمال نمیشود (پاسخ فوراً `sent` برگردانده میشود)، هیچ Retry controllable/Backoff/ثبت تلاش وجود ندارد. |
| 60 | Backup دیتابیس | دستور `backup_db` با `dumpdata` به JSON، فایل موقت + `os.replace` اتمی، `.gitignore` و 7 تست موجود است. | زمانبندی خودکار، سیاست نگهداری، قفل جلوگیری از اجرای همزمان، فرمان Restore و ثبت خطا وجود ندارد؛ مستندات هنوز میگویند «بکاپ لازم نیست». |

## فایلهای مرتبط

- مدل و وضعیت: `restaurant/models.py`, `restaurant/mission_statuses.py`, `restaurant/migrations/0009..0014`
- صف/دیسپچ: `restaurant/mission_dispatch.py`, `restaurant/timer_watcher.py`, `restaurant/management/commands/run_timer_watcher.py`
- ارتباط ربات: `restaurant/movement_command.py`, `restaurant/robot_transport.py`, `restaurant/robot_consumer.py`, `restaurant/events.py`, `restaurant/routing.py`
- API: `restaurant/views.py`, `restaurant/urls.py`
- Backup: `restaurant/management/commands/backup_db.py`, `restaurant/tests_backup_db.py`
- تنظیمات: `RestaurantRobot/settings.py`, `RestaurantRobot/asgi.py`, `pytest.ini`, `requirements.txt`

## وابستگیها

Celery نصب نشده و Redis فقط بهعنوان channel layer (اختیاری) پیکربندی شده است. SQLite تنها دیتابیس است.
برای حفظ معماری فعلی، صف مأموریتها بهصورت یک Worker مبتنی بر Django ORM + قفل اتمی CONDITIONAL UPDATE پیادهسازی میشود؛
celery وابستگی جدیدی اضافه نمیکند و محدودیتهای همزمانی SQLite مستند میشوند.

## محدودیتهای مهم

- الگوی `pytest.ini` فقط `test_*.py` را جمعآوری میکند؛ فایلهای `tests_*.py` توسط pytest دیده نمیشوند (Django runner آنها را میبیند).
- `restaurant/tests/test_customer_validation.py` قدیمی است و مدلهای حذفشده `Customer`/`FoodCategory` را import میکند.
- `InMemoryOutcomeStore` و `ChannelRobotTransport` حافظهایاند: چند پردازش مستقل نیاز به store مشترک (Redis) دارند.
- QR Code و `table_signature` طبق قانون پروژه بازگردانده نمیشوند؛ جدول ۱..۶۴ تغییر نمیکند.

## ترتیب کار

CHECKPOINT-00 (وضعیت فعلی) → صف → لغو → Timeout/Retry → Backup/Restore → تست نهایی و یکپارچهسازی.
