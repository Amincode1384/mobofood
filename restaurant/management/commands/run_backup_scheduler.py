# -*- coding: utf-8 -*-
"""
زمانبند بکاپ خودکار (آیتم ۶۰).

هیچ cron/سرویس خارجی لازم نیست؛ همان الگوی ``run_mission_queue`` یک Worker
خود-نگهدار است:

    python manage.py run_backup_scheduler            # حلقهٔ دائم
    python manage.py run_backup_scheduler --once     # یک بار (برای cron)
    python manage.py run_backup_scheduler --force    # --once بدون بررسی زمان

اگر آخرین بکاپ از ``BACKUP_AUTO_INTERVAL_SECONDS`` قدیمیتر نباشد، اجرای
``--once`` چیزی نمینویسد (کد 0) تا زمانبند سیستمعامل بتواند هر دقیقه صدا
بزند. خطاها در backups/backup.log ثبت و حلقه ادامه پیدا میکند.
"""

from __future__ import annotations

import time
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand

from .backup_db import backup_dir, prune_backups, write_log


def last_backup_mtime(directory: Path):
    """قدیمیترین/جدیدترین زمانِ آخرین بکاپ موجود؛ None اگر بکاپی نباشد."""
    stamps = []
    for path in directory.glob("backup_*.json"):
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(stamps) if stamps else None


class Command(BaseCommand):
    help = "بکاپ خودکار دیتابیس در فاصلهٔ BACKUP_AUTO_INTERVAL_SECONDS."

    def add_arguments(self, parser):
        parser.add_argument(
            "--interval", type=float, default=None,
            help="فاصله بر حسب ثانیه؛ پیشفرض BACKUP_AUTO_INTERVAL_SECONDS.",
        )
        parser.add_argument(
            "--once", action="store_true",
            help="یک بار اجرا (و خروج)؛ برای cron/Task Scheduler.",
        )
        parser.add_argument(
            "--force", action="store_true",
            help="با --once، زمان آخرین بکاپ را نادیده بگیر.",
        )
        parser.add_argument(
            "--retention-days", type=int, default=None,
            help="مدت نگهداری؛ پیشفرض BACKUP_RETENTION_DAYS.",
        )
        parser.add_argument(
            "--anonymize", action="store_true",
            help="بکاپ ناشناسشده بسازد.",
        )

    def handle(self, *args, **options):
        interval = options.get("interval")
        if interval is None:
            interval = float(getattr(settings, "BACKUP_AUTO_INTERVAL_SECONDS", 86400))
        interval = max(5.0, float(interval))

        directory = backup_dir()
        directory.mkdir(parents=True, exist_ok=True)

        if options.get("once"):
            ok = self._run_once(options, directory, force=bool(options.get("force")))
            self.stdout.write(
                self.style.SUCCESS("بکاپ اجرا شد.") if ok
                else self.style.WARNING("بکاپ لازم نبود (آخرین بکاپ تازه است).")
            )
            return

        write_log("INFO", f"scheduler started (interval={interval}s)")
        self.stdout.write(f"زمانبند بکاپ شروع شد؛ فاصله {interval:.0f} ثانیه.")
        try:
            while True:
                try:
                    self._run_once(options, directory, force=False)
                except CommandError as exc:
                    write_log("ERROR", f"scheduler run failed: {exc}")
                except Exception as exc:  # حلقه نباید بمیرد
                    write_log(
                        "ERROR",
                        f"scheduler crash: {type(exc).__name__}: {exc}",
                    )
                time.sleep(interval)
        except KeyboardInterrupt:
            write_log("INFO", "scheduler stopped by user")
            self.stdout.write("زمانبند بکاپ متوقف شد.")

    def _run_once(self, options, directory: Path, *, force: bool) -> bool:
        retention = options.get("retention_days")
        if retention is None:
            retention = int(getattr(settings, "BACKUP_RETENTION_DAYS", 30))

        if not force:
            last = last_backup_mtime(directory)
            if last is not None:
                age = time.time() - last
                if age < float(getattr(settings, "BACKUP_AUTO_INTERVAL_SECONDS", 86400)):
                    return False

        kwargs = {"verbosity": 0, "retention_days": retention}
        if options.get("anonymize"):
            kwargs["anonymize"] = True
        call_command("backup_db", **kwargs)

        removed = prune_backups(directory, retention)
        write_log(
            "INFO",
            f"scheduler: backup created; pruned={len(removed)}",
        )
        return True
