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

- `InMemoryOutcomeStore` و `ChannelRobotTransport` حافظهایاند: چند پردازش مستقل نیاز به store مشترک (Redis) دارند.
- QR Code و `table_signature` طبق قانون پروژه بازگردانده نمیشوند؛ جدول ۱..۶۴ تغییر نمیکند.
- ارسال در Channel هرگز مسدود نمیشود؛ `ROBOT_ACK_TIMEOUT_SECONDS` به‌صورت *مهلت* (`next_attempt_at`) اعمال میشود و صف پس از سررسید آن timeout را ثبت میکند.
- `restore_db` فقط روی دیتابیس هدف (`--database`) اجرا میشود و همیشه `--confirm` میخواهد؛ تستها هرگز دیتابیس واقعی را بازنویسی نمیکنند.

## وضعیت بعد از تغییر (2026-12-01)

| آیتم | پیادهسازی | تستهای مرتبط |
|---|---|---|
| 44 صف مأموریت | `restaurant/mission_queue.py` (enqueue/claim با UPDATE شرطی + قفل thread، `recover_stale_claims`)، `management/commands/run_mission_queue.py`، `migrations/0015` | `tests_mission_queue.py` (۱۳) + تست همزمانی |
| 47 لغو مأموریت | `restaurant/mission_cancel.py` (الگوی `_DeferredError`)، فیلدهای `cancel_status`/`cancel_reason`/`cancel_requested_at` + `migrations/0016`، `build_cancel_command` و `COMMAND_TYPE_CANCEL` در `movement_command.py`، `send_cancel_command`/`record_cancel_outcome` در `robot_transport.py`، هندل `cancel_ack` در `robot_consumer.py`، گیت لغو در `mission_dispatch.py` و `mission_queue.py`، view `cancel_mission` با رویداد و پاسخ 200/409 | `tests_mission_cancel.py` (۱۸) + `tests_mission_apis.py` |
| 53 Timeout/Retry | `ROBOT_ACK_TIMEOUT_SECONDS` به‌صورت مهلت در Channel اعمال میشود (`ack_deadline_seconds`، `next_attempt_at`، `ack_status`)؛ ارسال تکراریِ همان فرمان تا سررسید مهلت مسدود است و پس از آن Retry با همان `command_id` دوباره پخش میشود؛ `run_once` مأموریتِ تأییدنشده را بر اساس `ROBOT_RETRY_ENABLED`/`ROBOT_RETRY_MAX_ATTEMPTS` retry یا با `error_type=timeout` شکست میدهد؛ `ack_status=timeout` باعث میشود گزارش دیرهنگام ربات پذیرفته شود | `tests_mission_timeout.py` (۶) + `tests_mission_qa_extra.py` + `tests_mission_e2e_smoke.py` |
| 60 Backup/Restore | `backup_db` (قفل فایلی + قفل کنه، snapshot داخل تراکنش، نام یکتا بدون overwrite، اعتبارسنجی JSON، لاگ + `SystemErrorLog`، retention/prune، `--anonymize`/`--no-prune`)، `restore_db` (`--confirm` اجباری، اعتبارسنجی فایل پیش از هر نوشتنی، بکاپ امنیتی + rollback، flush بدون `post_migrate` و همگامسازی دادههای فرعی)، `run_backup_scheduler` (`--once`/`--force`/`--interval`) | `tests_backup_db.py` (۱۶) |

### اصلاح Test Discovery

- `pytest.ini`: `python_files = test_*.py tests_*.py` و `testpaths = restaurant`.
- `restaurant/tests/__init__.py` اضافه شد تا `restaurant/tests/` یک package واقعی باشد.
- `restaurant/tests.py` (که با پوشهٔ `tests/` تداخل داشت و باعث `ImportError` در `manage.py test` میشد) به `restaurant/tests/test_order_api.py` منتقل شد (import نسبی به `..models` اصلاح شد)؛ هیچ تستی حذف نشد.
- `restaurant/tests/test_customer_validation.py` بازنویسی شد (مدلهای حذفشده `Customer`/`FoodCategory` جایگزین شدند؛ الزام نام مشتری سمت سرور اختیاری است).
- `restaurant/tests/test_security_settings.py` دیگر `ALLOWED_HOSTS` فرآیند تست را بازنویسی نمیکند (شیء `settings._wrapped` زنده نگه داشته میشود) → رفع `DisallowedHost: testserver`.

### نتیجه تست

- `pytest` (کشف یکپارچه): **۵۰۶ تست، بدون شکست**.
- `python manage.py test` (Django runner): **بدون شکست**؛ فایلهای `tests_*.py` و `tests/` هر دو دیده میشوند.

## ترتیب کار

CHECKPOINT-00 (وضعیت فعلی) → صف → لغو → Timeout/Retry → Backup/Restore → تست نهایی و یکپارچهسازی.
