# -*- coding: utf-8 -*-
"""CANCEL: ساختاریافته کردن لغو مأموریت + وضعیت تأیید فرمان حرکت (آیتم ۴۷ و ۵۳)."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("restaurant", "0015_mission_queue_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="mission",
            name="cancel_reason",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="mission",
            name="cancel_requested_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mission",
            name="cancel_confirmed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mission",
            name="cancel_command_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="mission",
            name="cancel_status",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="mission",
            name="ack_status",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
    ]
