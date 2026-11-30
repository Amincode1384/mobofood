# -*- coding: utf-8 -*-
"""
بکاپ دیتابیس SQLite پروژه EnjiNex (آیتم ۶۰).

قرارداد:
  * خروجی JSON است و با ``loaddata`` قابل بازیابی است (بدون وابستگی جدید).
  * نام پیشفرض هرگز تکراری نیست (میکروثانیه + پسوند شماره) و فایلِ موجود
    هرگز بازنویسی نمیشود.
  * snapshot داخل تراکنش گرفته میشود تا خروجی ناهمگن (خواندن حین نوشتن)
    تولید نشود.
  * قفل فایلی جلوی اجرای همزمان دو بکاپ را میگیرد (قفل کهنه پس از
    ``BACKUP_LOCK_STALE_SECONDS`` بازپس گرفته میشود).
  * سیاست نگهداری: فایلهای ``backup_*.json`` قدیمیتر از ``BACKUP_RETENTION_DAYS``
    حذف میشوند (قابل غیرفعال‌سازی با ``--no-prune``).
  * خطاها در ``backups/backup.log`` و ``SystemErrorLog`` ثبت میشوند.

زمانبندی خودکار در فرمان جداگانهٔ ``run_backup_scheduler`` است؛ این فرمان
خودبهخود اجرا نمیشود.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from restaurant.error_logs import record_system_error, sanitize_error_text

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_DIRNAME = "backups"
LOG_FILENAME = "backup.log"
LOCK_FILENAME = "backup.lock"
LOCK_STALE_SECONDS = 2 * 3600

# session keys و خلاصهٔ لاگ ادمین، راز/PII بالقوهاند و برای بکاپ لازم نیستند.
EXCLUDED_APPS = ("sessions", "admin")

# فیلدهایی که در حالت --anonymize پاک میشوند (تلفن جداگانه ماسک میشود).
BLANK_FIELDS = {
    "restaurant.order": ("customer_name", "tracking_nonce", "tracking_token_hash"),
    "restaurant.systemerrorlog": (
        "message", "order_uid", "mission_uid", "robot_id", "path",
    ),
}
PHONE_KEEP_DIGITS = 4


def mask_phone(value):
    """نمایش فقط ۴ رقم آخر تلفن؛ بقیه با ستاره پوشانده میشود."""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not digits:
        return ""
    if len(digits) <= PHONE_KEEP_DIGITS:
        return "*" * len(digits)
    return "*" * (len(digits) - PHONE_KEEP_DIGITS) + digits[-PHONE_KEEP_DIGITS:]


def backup_dir() -> Path:
    path = Path(getattr(settings, "BACKUP_DIR", DEFAULT_OUTPUT_DIRNAME))
    if not path.is_absolute():
        path = Path(settings.BASE_DIR) / path
    return path


def log_file() -> Path:
    return backup_dir() / LOG_FILENAME


def write_log(level: str, message: str) -> None:
    """ثبت خطای بکاپ در فایل لاگ (fail-open) و لاگر پروژه."""
    text = sanitize_error_text(str(message), 500)
    logger.log(
        getattr(logging, str(level).upper(), logging.INFO),
        "backup: %s", text,
    )
    try:
        directory = backup_dir()
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().isoformat(timespec="seconds")
        with open(log_file(), "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} [{level.upper()}] {text}\n")
    except OSError:
        pass


def record_failure(code: str, message: str) -> None:
    write_log("ERROR", f"{code}: {message}")
    try:
        record_system_error(
            level="ERROR",
            source="other",
            code=code,
            message=str(message),
            path="restaurant.management.commands.backup_db",
        )
    except Exception:  # ثبت خطا هرگز مسیر اصلی را نمیشکند
        pass


def unique_backup_path(directory: Path, *, prefix="backup_", suffix=".json") -> Path:
    """نام یکتا؛ فایل موجود هرگز بازنویسی/حذف نمیشود."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
    candidate = directory / f"{prefix}{stamp}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = directory / f"{prefix}{stamp}_{counter}{suffix}"
        counter += 1
    return candidate


@contextmanager
def backup_lock(directory: Path, *, stale_seconds=LOCK_STALE_SECONDS):
    """قفل فایلی ساده و cross-platform جلوی اجرای همزمان بکاپ."""
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / LOCK_FILENAME
    fd = None
    for attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = 0.0
            if age > stale_seconds and attempt == 0:
                # قفلِ کنه از یک پردازش مرده مانده است.
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                continue
            raise CommandError(
                "یک بکاپ دیگر در حال اجراست (قفل وجود دارد). "
                f"در صورت مطمئن بودن از نبود پردازش، فایل را حذف کنید: {lock_path}"
            )
    try:
        if fd is not None:
            os.write(fd, f"{os.getpid()} {datetime.now().isoformat()}".encode())
            os.close(fd)
            fd = None
        yield lock_path
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink()
        except OSError:
            pass


def prune_backups(directory: Path, retention_days: int):
    """حذف فایلهای بکاپ قدیمیتر از سیاست نگهداری. نامهای حذفشده برمیگردند.

    هم ``backup_*.json`` (بکاپهای عادی) و هم ``prerestore_*.json``
    (نسخههای امنیتیِ قبل از Restore) مشمول سیاست نگهداری میشوند تا
    حجم پوشه بیحد رشد نکند.
    """
    if retention_days <= 0:
        return []
    cutoff = time.time() - (retention_days * 86400)
    removed = []
    candidates = sorted(directory.glob("backup_*.json")) + sorted(
        directory.glob("prerestore_*.json")
    )
    for path in candidates:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path.name)
        except OSError as exc:
            write_log("WARNING", f"prune failed for {path.name}: {exc}")
    if removed:
        write_log("INFO", f"prune: {len(removed)} backup file(s) older than "
                          f"{retention_days} day(s) removed")
    return removed


def resolve_database_file():
    """مسیر فایل دیتابیس SQLite؛ در صورت نبود، CommandError میدهد."""
    db_conf = settings.DATABASES.get("default", {})
    engine = str(db_conf.get("ENGINE", ""))
    if "sqlite3" not in engine:
        raise CommandError(
            "این فرمان فقط SQLite را پشتیبانی میکند "
            f"(ENGINE فعلی: {engine or 'نامشخص'})."
        )

    db_name = str(db_conf.get("NAME") or "")
    db_path = Path(db_name)
    if not db_path.is_absolute():
        db_path = Path(settings.BASE_DIR) / db_path
    in_memory = db_name == ":memory:" or db_name.startswith("file:")
    if not in_memory and not db_path.is_file():
        raise CommandError(
            f"فایل دیتابیس پیدا نشد: {db_path}. مسیر DB_NAME / NAME در "
            "تنظیمات را بررسی و دستور `python manage.py migrate --noinput` "
            "را اجرا کنید."
        )
    return db_path, in_memory


class Command(BaseCommand):
    help = "بکاپ دیتابیس SQLite به JSON (با قفل، سیاست نگهداری و لاگ خطا)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            dest="output",
            metavar="PATH",
            help="مسیر کامل فایل .json؛ پیشفرض backups/backup_<تاریخ>_<زمان>_<میکرو>.json",
        )
        parser.add_argument(
            "--anonymize",
            action="store_true",
            help="ماسک تلفن و پاک کردن نام/توکنها (برای اشتراک؛ Restore کامل نیست).",
        )
        parser.add_argument(
            "--retention-days",
            dest="retention_days",
            type=int,
            default=None,
            help="مدت نگهداری بکاپها؛ پیشفرض BACKUP_RETENTION_DAYS (0 = بدون حذف).",
        )
        parser.add_argument(
            "--no-prune",
            dest="no_prune",
            action="store_true",
            help="حذف فایلهای قدیمی انجام نشود.",
        )

    def handle(self, *args, **options):
        db_path, in_memory = resolve_database_file()

        output = options.get("output")
        if output:
            final_path = Path(output).expanduser()
            if not final_path.is_absolute():
                final_path = Path(settings.BASE_DIR) / final_path
        else:
            final_path = unique_backup_path(backup_dir())
        final_path.parent.mkdir(parents=True, exist_ok=True)

        retention_days = options.get("retention_days")
        if retention_days is None:
            retention_days = int(getattr(settings, "BACKUP_RETENTION_DAYS", 30))

        tmp_path = None
        try:
            with backup_lock(final_path.parent):
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", suffix=".tmp",
                    dir=str(final_path.parent), delete=False,
                ) as tmp:
                    tmp_path = Path(tmp.name)
                    # snapshot سازگار: dumpdata داخل تراکنش تا حین نوشتنِ
                    # پردازش دیگر خروجی ناهمگن نسازد.
                    from django.db import transaction

                    with transaction.atomic():
                        call_command(
                            "dumpdata",
                            stdout=tmp,
                            format="json",
                            exclude=list(EXCLUDED_APPS),
                            indent=2,
                        )

                if options.get("anonymize"):
                    self._anonymize(tmp_path)

                # قبل از rename خروجی را اعتبارسنجی میکنیم تا فایل ناقص جایگزین نشود.
                with tmp_path.open("r", encoding="utf-8") as fh:
                    rows = json.load(fh)
                if not isinstance(rows, list):
                    raise ValueError("خروجی dumpdata یک لیست JSON معتبر نیست.")

                # best-effort: محدود کردن مجوز فایل (روی Windows فقط بیت writable است).
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass

                if final_path.exists():
                    raise CommandError(
                        f"فایل خروجی از قبل وجود دارد و بازنویسی نمیشود: {final_path}"
                    )
                os.replace(tmp_path, final_path)  # اتمی: همان پوشه، همان فایل سیستم
                tmp_path = None

                if not options.get("no_prune"):
                    prune_backups(final_path.parent, retention_days)
        except CommandError:
            # فایل موقت نباید حتی در مسیر خطای CommandError (قفل/فایل موجود)
            # در پوشه باقی بماند.
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
        except Exception as exc:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            detail = sanitize_error_text(f"{type(exc).__name__}: {exc}", 300)
            record_failure("backup_failed", detail)
            raise CommandError(
                "بکاپ ساخته نشد و هیچ فایل ناقصی باقی نماند: " + detail
            ) from exc

        write_log("INFO", f"backup created: {final_path}")
        label = "ناشناسشده" if options.get("anonymize") else "کامل (خصوصی)"
        self.stdout.write(self.style.SUCCESS(f"بکاپ {label} ذخیره شد: {final_path}"))
        self.stdout.write(self.style.WARNING(
            "یادآوری: ردیفهای سفارش شامل نام/تلفن مشتریاند. این فایل را خصوصی "
            "نگه دارید و آن را commit نکنید (پوشهٔ backups/ در .gitignore است)."
            )
        )

    @staticmethod
    def _anonymize(path: Path) -> None:
        """ماسک PII داخل فایل موقت؛ سپس همان فایل بازنویسی میشود."""
        with path.open("r", encoding="utf-8") as fh:
            rows = json.load(fh)
        for row in rows:
            model = row.get("model")
            fields = row.get("fields", {})
            if model == "restaurant.order":
                fields["customer_phone"] = mask_phone(fields.get("customer_phone"))
            for field in BLANK_FIELDS.get(model, ()):
                fields[field] = ""
        with path.open("w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=2)
