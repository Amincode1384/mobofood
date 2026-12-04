"""
WSGI config for RestaurantRobot project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import logging
import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'RestaurantRobot.settings')

application = get_wsgi_application()

# هر بار بالا آمدن سرور، سفارش‌ها و رزروهای قبلی پاک می‌شوند تا همهٔ
# میزها و صندلی‌ها خالی شروع کنند (فقط شروع سرور، نه ریفرش صفحه).
from restaurant.startup_reset import reset_operational_state  # noqa: E402

reset_operational_state()

logging.getLogger(__name__).debug('WSGI startup reset finished')
