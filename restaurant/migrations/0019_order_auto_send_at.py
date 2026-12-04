# -*- coding: utf-8 -*-

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('restaurant', '0018_food_cooking_minutes'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='auto_send_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
