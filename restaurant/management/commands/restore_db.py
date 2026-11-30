# -*- coding: utf-8 -*-
"""
بازیابی (Restore) دیتابیس از فایل بکاپ JSON (آیتم ۶۰).

ایمنی:
  * فقط با ``--confirm`` صریح اجرا میشود؛ هرگز خودکار/در مسیر استقرار نیست.
  * فایل ورودی قبل از هر نوشتنی اعتبارسنجی میشود (JSON لیست، مدلها موجود).
  * قبل از پاکسازی، نسخهٔ فعلی دیتابیس هدف بهصورت خودکار بکاپ گرفته میشود
    (``--no-safety-backup`` برای رد کردن آن).
  * flush با ``inhibit_post_migrate`` اجرا میشود تا ساختِ دوبارهٔ
    contenttypes/permissions با ردیفهای fixture تداخل UNIQUE پیدا نکند؛
    پس از loaddata دادههای فرعی دوباره همگام میشوند.
  * اگر loaddata شکست بخورد، نسخهٔ امنیتی جایگزین و خطا گزارش میشود.
  * تستها هرگز دیتابیس واقعی را بازنویسی نمیکنند: با ``--database`` روی
    دیتابیس موقت اجرا میشوند.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from .backup_db import (
    EXCLUDED_APPS, backup_lock, backup_dir, record_failure, write_log,
)


class Command(BaseCommand):
    help = "بازیابی دیتابیس از فایل بکاپ JSON (نیازمند --confirm)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--input", required=True, metavar="PATH",
            help="فایل بکاپ JSON ساختهشده توسط backup_db.",
        )
        parser.add_argument(
            "--confirm", action="store_true",
            help="تأیید صریح بازنویسی دیتابیس هدف (بدون این پرچم اجرا نمیشود).",
        )
        parser.add_argument(
            "--database", dest="database", default="default",
            help="alias دیتابیس هدف (پیشفرض default).",
        )
        parser.add_argument(
            "--no-safety-backup", dest="no_safety_backup", action="store_true",
            help="قبل از بازنویسی، بکاپ امنیتی گرفته نشود.",
        )

    def handle(self, *args, **options):
        if not options.get("confirm"):
            raise CommandError(
                "بازیابی دیتابیس بازنویسیِ داده است. برای اجرا --confirm لازم است."
            )

        alias = str(options.get("database") or "default")
        if alias not in getattr(settings, "DATABASES", {}):
            raise CommandError(f"alias دیتابیس نامعتبر است: {alias!r}")

        source = Path(str(options.get("input"))).expanduser()
        if not source.is_absolute():
            source = Path(settings.BASE_DIR) / source
        if not source.is_file():
            raise CommandError(f"فایل بکاپ پیدا نشد: {source}")

        rows = self._validate_backup_file(source)

        safety_path = None
        if not options.get("no_safety_backup"):
            safety_path = backup_dir() / (
                "prerestore_" + datetime.now().strftime("%Y-%m-%d_%H%M%S_%f") + ".json"
            )
            self._dump_database(alias, safety_path)
            write_log("INFO", f"restore: safety backup {safety_path} (db={alias})")

        with backup_lock(backup_dir()):
            try:
                # inhibit_post_migrate: flush پس از پاکسازی، سیگنال post_migrate
                # میفرستد و contenttypes/permissions را دوباره میسازد؛ در این
                # صورت loaddata روی ردیفهای همان fixture با UNIQUE constraint
                # شکست میخورد. بنابراین ساخت دادههای فرعی را خودمان پس از
                # بازیابی انجام میدهیم.
                call_command(
                    "flush", interactive=False, verbosity=0, database=alias,
                    inhibit_post_migrate=True,
                )
                call_command("loaddata", str(source), verbosity=0, database=alias)
                self._sync_derived_rows(alias)
            except Exception as exc:
                # تلاش برای بازگرداندن وضعیت قبلی.
                restored = False
                if safety_path is not None and safety_path.is_file():
                    try:
                        call_command(
                            "flush", interactive=False, verbosity=0,
                            database=alias, inhibit_post_migrate=True,
                        )
                        call_command(
                            "loaddata", str(safety_path), verbosity=0,
                            database=alias,
                        )
                        self._sync_derived_rows(alias)
                        restored = True
                    except Exception as rollback_exc:
                        record_failure(
                            "restore_rollback_failed",
                            f"{type(rollback_exc).__name__}: {rollback_exc}",
                        )
                detail = f"{type(exc).__name__}: {exc}"
                record_failure(
                    "restore_failed",
                    detail + (" (safety restored)" if restored
                              else " (safety restore NOT possible)"),
                )
                hint = (
                    "نسخه امنیتی جایگزین شد."
                    if restored else
                    f"نسخه امنیتی موجود است: {safety_path}"
                    if safety_path else "بدون نسخه امنیتی."
                )
                raise CommandError(
                    "بازیابی ناموفق بود: " + detail + " — " + hint
                ) from exc

        write_log(
            "INFO",
            f"restore completed: {source.name} -> db={alias}, rows={len(rows)}",
        )
        self.stdout.write(self.style.SUCCESS(
            f"بازیابی کامل شد: {len(rows)} ردیف از {source} روی دیتابیس {alias}."
        ))
        if safety_path is not None:
            self.stdout.write(self.style.WARNING(
                f"نسخه امنیتی قبل از بازنویسی: {safety_path}"
            ))

    # ------------------------------------------------------------------
    @staticmethod
    def _validate_backup_file(path: Path):
        """اعتبارسنجی سخت‌گیرانهٔ فایل بکاپ پیش از هر نوشتنی."""
        try:
            with path.open("r", encoding="utf-8") as fh:
                rows = json.load(fh)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            raise CommandError(
                f"فایل بکاپ JSON معتبر نیست و هیچ تغییری اعمال نشد: {exc}"
            )
        if not isinstance(rows, list) or not rows:
            raise CommandError(
                "فایل بکاپ باید یک لیست غیرخالی از ردیفها باشد؛ "
                "هیچ تغییری اعمال نشد."
            )
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or "model" not in row:
                raise CommandError(
                    f"ردیف {index} ساختار معتبر ندارد؛ هیچ تغییری اعمال نشد."
                )
            label = str(row.get("model") or "")
            app_label, _, model_name = label.partition(".")
            try:
                apps.get_model(app_label, model_name)
            except (LookupError, ValueError) as exc:
                raise CommandError(
                    f"مدل ناشناخته در بکاپ: {label!r}؛ هیچ تغییری اعمال نشد."
                ) from exc
        return rows

    @staticmethod
    def _sync_derived_rows(alias: str) -> None:
        """بازسازی دادههای فرعی (contenttypes/permissions) پس از بازیابی.

        این دادهها را خودِ Django میسازد؛ اگر در fixture موجود باشند همانها
        حفظ میشوند (create_* از get_or_create استفاده میکند). خطا هرگز
        بازیابی اصلی را شکست نمیدهد.
        """
        try:
            from django.core.management.sql import emit_post_migrate_signal

            emit_post_migrate_signal(0, False, alias)
        except Exception as exc:  # noqa: BLE001 - fail-open
            record_failure(
                "restore_sync_failed", f"{type(exc).__name__}: {exc}",
            )

    @staticmethod
    def _dump_database(alias: str, target: Path):
        """دیتابیس هدف را بهعنوان نسخهٔ امنیتی dump میکند."""
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                call_command(
                    "dumpdata",
                    stdout=fh,
                    format="json",
                    exclude=list(EXCLUDED_APPS),
                    indent=2,
                    database=alias,
                )
            tmp.replace(target)
        except Exception as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise CommandError(
                f"نسخه امنیتی ساخته نشد: {type(exc).__name__}: {exc}"
            ) from exc
