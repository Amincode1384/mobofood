# -*- coding: utf-8 -*-
"""QUEUE: priority, attempts و زمان آخرین تلاش برای صف واقعی مأموریتها."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("restaurant", "0014_systemerrorlog"),
    ]

    operations = [
        migrations.AddField(
            model_name="mission",
            name="priority",
            field=models.PositiveSmallIntegerField(db_index=True, default=0),
        ),
        migrations.AddField(
            model_name="mission",
            name="attempts",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="mission",
            name="last_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mission",
            name="last_command_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="mission",
            name="next_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
