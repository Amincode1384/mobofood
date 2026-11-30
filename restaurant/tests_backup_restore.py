# -*- coding: utf-8 -*-
"""
تستهای سخت‌سازی بکاپ/بازیابی دیتابیس (آیتم ۶۰).

پوشش:
  * نامهای یکتا (هرگز بازنویسی فایل موجود) و پاکسازی فایل موقت در خطا.
  * قفل فایلی: اجرای همزمان رد میشود؛ قفلِ کنه بازپس گرفته میشود.
  * سیاست نگهداری (prune): بکاپها و نسخههای امنیتی قدیمی حذف میشوند؛
    ``--no-prune`` جلوی حذف را میگیرد.
  * زمانبند ``run_backup_scheduler --once``: رد کردنِ بکاپِ تازه، اجرا با
    ``--force``، و اجرا وقتی بکاپ قدیمی است.
  * ``restore_db``: نیاز به ``--confirm``، اعتبارسنجی فایل خراب/مدل ناشناخته
    بدون هیچ تغییری در دیتابیس، و بازیابی کامل با نسخهٔ امنیتی.

همهٔ مسیرها روی دایرکتوری موقت اجرا میشوند؛ دیتابیس واقعی و پوشهٔ
``backups/\"‌ پروژه دست نمیخورند.
"""

import io
import json
import os
import tempfile
import time
from pathlib import Path

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from restaurant.models import Category, Food, Order

OLD_SECONDS = 40 * 86400  # قدیمیتر از هر سیاست نگهداری پیشفرض (۳۰ روز)


class _BackupDirMixin:
    """دایرکتوری موقت + override کردن BACKUP_DIR برای تمام تستها."""

    def _setup_backup_dir(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.backup_dir = Path(self.tmp_dir.name) / "backups"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        override = override_settings(BACKUP_DIR=str(self.backup_dir))
        override.enable()
        self.addCleanup(override.disable)

    def _age(self, path: Path, seconds: int):
        stamp = time.time() - seconds
        os.utime(path, (stamp, stamp))


class BackupHardeningTests(_BackupDirMixin, TestCase):
    def setUp(self):
        self._setup_backup_dir()

    # 1) نام پیشفرض هرگز تکراری نیست؛ فایل موجود بازنویسی نمیشود.
    def test_default_output_names_are_unique(self):
        call_command("backup_db", verbosity=0)
        call_command("backup_db", verbosity=0)
        files = sorted(self.backup_dir.glob("backup_*.json"))
        self.assertEqual(len(files), 2, [f.name for f in files])
        self.assertEqual(len({f.name for f in files}), 2)

    def test_existing_output_is_not_overwritten(self):
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        output = self.backup_dir / "mine.json"
        output.write_text('["first"]', encoding="utf-8")

        with self.assertRaises(CommandError) as ctx:
            call_command("backup_db", output=str(output), verbosity=0)
        self.assertIn("بازنویسی نمیشود", str(ctx.exception))
        # فایل قبلی دستنخورده و هیچ فایل موقتی باقی نمانده است.
        self.assertEqual(output.read_text(encoding="utf-8"), '["first"]')
        self.assertEqual(list(self.backup_dir.glob("*.tmp")), [])

    # 2) قفل فایلی: اجرای همزمان بکاپ رد میشود.
    def test_lock_rejects_concurrent_backup(self):
        lock = self.backup_dir / "backup.lock"
        lock.write_text("99999 2026-01-01T00:00:00", encoding="utf-8")

        with self.assertRaises(CommandError) as ctx:
            call_command("backup_db", verbosity=0)
        self.assertIn("قفل", str(ctx.exception))
        self.assertEqual(list(self.backup_dir.glob("backup_*.json")), [])

    # 3) قفل کنه (پردازد مرده) بازپس گرفته میشود.
    def test_stale_lock_is_reclaimed(self):
        lock = self.backup_dir / "backup.lock"
        lock.write_text("99999 2026-01-01T00:00:00", encoding="utf-8")
        self._age(lock, 3 * 3600)  # قدیمیتر از LOCK_STALE_SECONDS (۲ ساعت)

        call_command("backup_db", verbosity=0)
        self.assertEqual(len(list(self.backup_dir.glob("backup_*.json"))), 1)
        self.assertFalse(lock.exists(), "قفل باید بعد از اجرا حذف شود")

    def test_lock_removed_after_success(self):
        call_command("backup_db", verbosity=0)
        self.assertFalse((self.backup_dir / "backup.lock").exists())

    # 4) سیاست نگهداری: قدیمیها حذف، تازهها نگه داشته میشوند.
    def test_retention_prunes_old_backups(self):
        old = self.backup_dir / "backup_2020-01-01_000000_000000.json"
        old.write_text("[]", encoding="utf-8")
        self._age(old, OLD_SECONDS)
        safety_old = self.backup_dir / "prerestore_2020-01-01_000000_000000.json"
        safety_old.write_text("[]", encoding="utf-8")
        self._age(safety_old, OLD_SECONDS)

        call_command("backup_db", retention_days=30, verbosity=0)

        self.assertFalse(old.exists(), "بکاپ قدیمی باید حذف میشد")
        self.assertFalse(safety_old.exists(),
                         "نسخه امنیتی قدیمی هم مشمول نگهداری است")
        self.assertEqual(len(list(self.backup_dir.glob("backup_*.json"))), 1)

    def test_no_prune_keeps_old_backups(self):
        old = self.backup_dir / "backup_2020-01-01_000000_000000.json"
        old.write_text("[]", encoding="utf-8")
        self._age(old, OLD_SECONDS)

        call_command("backup_db", retention_days=30, no_prune=True, verbosity=0)

        self.assertTrue(old.exists(), "--no-prune نباید حذف کند")
        self.assertEqual(len(list(self.backup_dir.glob("backup_*.json"))), 2)

    # 5) خروجیِ خراب هرگز جایگزین نمیشود (اعتبارسنجی قبل از rename).
    def test_invalid_dump_is_not_published(self):
        with override_settings(DATABASES={
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": str(Path(self.tmp_dir.name) / "missing.sqlite3"),
            }
        }):
            with self.assertRaises(CommandError):
                call_command("backup_db", verbosity=0)
        self.assertEqual(list(self.backup_dir.glob("backup_*.json")), [])
        self.assertEqual(list(self.backup_dir.glob("*.tmp")), [])


class BackupSchedulerTests(_BackupDirMixin, TestCase):
    def setUp(self):
        self._setup_backup_dir()

    # 6) بکاپ تازه → --once کاری نمیکند (کد 0، پیام «لازم نبود»).
    def test_once_skips_when_backup_is_fresh(self):
        call_command("backup_db", verbosity=0)
        out = io.StringIO()
        call_command("run_backup_scheduler", "--once", stdout=out)
        self.assertIn("لازم نبود", out.getvalue())
        self.assertEqual(len(list(self.backup_dir.glob("backup_*.json"))), 1)

    # 7) --force همیشه بکاپ میسازد.
    def test_force_creates_backup_even_when_fresh(self):
        call_command("backup_db", verbosity=0)
        out = io.StringIO()
        call_command(
            "run_backup_scheduler", "--once", "--force", stdout=out,
        )
        self.assertIn("اجرا شد", out.getvalue())
        self.assertEqual(len(list(self.backup_dir.glob("backup_*.json"))), 2)

    # 8) بکاپ قدیمیتر از فاصلهٔ زمانبند → اجرا میشود.
    def test_once_creates_backup_when_stale(self):
        stale = self.backup_dir / "backup_2020-01-01_000000_000001.json"
        stale.write_text("[]", encoding="utf-8")
        self._age(stale, 2 * 86400)  # قدیمیتر از BACKUP_AUTO_INTERVAL_SECONDS

        out = io.StringIO()
        call_command("run_backup_scheduler", "--once", stdout=out)

        self.assertIn("اجرا شد", out.getvalue())
        fresh = [
            p for p in self.backup_dir.glob("backup_*.json") if p != stale
        ]
        self.assertEqual(len(fresh), 1)
        # بکاپ ۲ روز پیش مشمول نگهداری ۳۰ روزه نیست.
        self.assertTrue(stale.exists())


class RestoreDbTests(_BackupDirMixin, TestCase):
    def setUp(self):
        self._setup_backup_dir()
        self.source = Path(self.tmp_dir.name) / "restore_src.json"

    @staticmethod
    def _make_data():
        category = Category.objects.create(name="نوشیدنی")
        Food.objects.create(
            category=category, name="چای", price=50000, stock=5,
        )
        Order.objects.create(
            customer_name="علی", customer_phone="09121234567",
            table="TABLE_05", status="new",
        )

    # 9) بدون --confirm هرگز اجرا نمیشود.
    def test_restore_requires_explicit_confirm(self):
        self._make_data()
        call_command("backup_db", output=str(self.source), verbosity=0)
        Order.objects.all().delete()

        with self.assertRaises(CommandError) as ctx:
            call_command("restore_db", input=str(self.source), verbosity=0)
        self.assertIn("--confirm", str(ctx.exception))
        # هیچ تغییری اعمال نشده است.
        self.assertEqual(Order.objects.count(), 0)

    # 10) فایل خراب → خطا، بدون هیچ تغییری در دیتابیس.
    def test_restore_rejects_invalid_json(self):
        self._make_data()
        self.source.write_text("{ this is not json", encoding="utf-8")

        with self.assertRaises(CommandError) as ctx:
            call_command(
                "restore_db", input=str(self.source), confirm=True,
                verbosity=0,
            )
        self.assertIn("هیچ تغییری اعمال نشد", str(ctx.exception))
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Food.objects.count(), 1)

    # 11) مدل ناشناخته → خطا، بدون flush.
    def test_restore_rejects_unknown_model(self):
        self._make_data()
        self.source.write_text(
            json.dumps([{"model": "restaurant.ghost", "fields": {}}]),
            encoding="utf-8",
        )

        with self.assertRaises(CommandError) as ctx:
            call_command(
                "restore_db", input=str(self.source), confirm=True,
                verbosity=0,
            )
        self.assertIn("ناشناخته", str(ctx.exception))
        self.assertEqual(Order.objects.count(), 1)

    # 12) بازیابی کامل: داده برمیگردد و نسخهٔ امنیتی ساخته میشود.
    def test_restore_roundtrip_creates_safety_backup(self):
        self._make_data()
        call_command("backup_db", output=str(self.source), verbosity=0)
        Order.objects.all().delete()
        Food.objects.all().delete()
        Category.objects.all().delete()
        self.assertEqual(Order.objects.count(), 0)

        out = io.StringIO()
        call_command(
            "restore_db", input=str(self.source), confirm=True, stdout=out,
        )

        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Order.objects.first().customer_name, "علی")
        self.assertEqual(Food.objects.count(), 1)
        safety = list(self.backup_dir.glob("prerestore_*.json"))
        self.assertEqual(len(safety), 1,
                         "قبل از بازنویسی باید نسخه امنیتی گرفته شود")
        self.assertIn("نسخه امنیتی", out.getvalue())
