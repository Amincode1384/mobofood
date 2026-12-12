Smart Food Delivery System

A modular food delivery solution featuring a feeding station and a dual-wagon mobile robot. Built on ESP32, the
system uses MQTT for real-time messaging, CAN Bus for reliable motor control, and a tablet-based web UI for
order management. Designed for performance, scalability, and seamless hardware-software integration. 

## INSTALL ##
git clone https://github.com/FSO-cmd/Robotic-Restaurant.git

cd Robotic-Restaurant

## سایت رستوران (Django) و اتصال به ربات ##

وب‌سایت سفارش (Django + Channels) در همین مخزن است. مسیر سفارش تا ربات:

```
سفارش مشتری (انتخاب میز) → Mission با مقصد همان میز → صف مأموریت
→ فرمان JSON 1.0 (MOVE_TO_TABLE, destination_id=TABLE_04) → ربات
aفت→ گزارش ربات (accepted → in_progress → completed) → وضعیت داشبورد
```

راه‌اندازی:

```bash
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver 127.0.0.1:8000
```

آزمون بدون سخت‌افزار (شبیه‌ساز ربات):

```bash
ROBOT_TRANSPORT_BACKEND=channels ROBOT_API_TOKEN=my-secret python manage.py runserver
python scripts/robot_simulator.py --robot-id RBOT-01 --token my-secret
```

مستندات کامل (قرارداد JSON، اتصال ESP32، مقصد میزها، محدودیت‌ها):
**[ROBOT_INTEGRATION.md](ROBOT_INTEGRATION.md)** و **[MISSION_API_DOCS.md](MISSION_API_DOCS.md)**.

> توجه: کد Firmware ربات در این مخزن نیست. بنابراین اتصال نرم‌افزاری و شبیه‌ساز
> آزموده شده‌اند، ولی «حرکت واقعی ربات» تأیید نشده است.
