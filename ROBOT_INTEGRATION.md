# اتصال سایت به ربات گارسون — معماری، قرارداد، شبیه‌ساز و راه‌اندازی

این سند وضعیت واقعی کد را توصیف می‌کند. هر جا چیزی تأیید نشده است، صریح نوشته شده.

---

## ۱. وضعیت واقعی (مهم)

| موضوع | وضعیت |
|---|---|
| Backend → ربات (نرم‌افزار) | پیاده‌سازی شده و تست دارد (WebSocket + فرمان JSON 1.0) |
| شبیه‌ساز ربات | `scripts/robot_simulator.py` — تست‌شده روی همین کد |
| حرکت فیزیکی ربات | **آزمایش نشده** — سخت‌افزار در این مخزن نیست |
| پروتکل Firmware | **تأییدنشده** — `README.md` قدیمی از MQTT و CAN Bus نام می‌برد، ولی کد Firmware موجود نیست |
| مسیر فیزیکی هر میز | **تأییدنشده** — Backend فقط شناسهٔ مقصد (`TABLE_NN`) می‌فرستد |

پس: «تست شبیه‌سازی موفق» با «حرکت واقعی ربات» یکی نیست. تا وقتی ESP32 واقعی وصل نشود،
هیچ ادعایی دربارهٔ حرکت فیزیکی درست نیست.

---

## ۲. معماری

```
مشتری (customer.html)
   │  انتخاب میز + سبد
   ▼
create_order (views.py) ──► Order(table="4", status="cooking")
   │  پایان تایمر پخت
   ▼
mark_order_ready (order_ready.py) ──► Order(ready) + Mission(pending, destination_table="4")
   │  دکمه/تایمر ارسال
   ▼
dispatch_order (order_ready.py)
   ├─ mission_queue.enqueue        pending → queued
   ├─ mission_queue.claim_mission  queued  → assigned (+ attempts, robot_id)
   ├─ mission_dispatch.dispatch_mission
   │     ├─ build_move_command (movement_command.py)  → destination_id = TABLE_04
   │     └─ robot_transport.send_move_command (memory | channels)
   └─ Order(status="sent") فقط اگر فرمان واقعاً تحویل شده باشد
   ▼
RobotConsumer (ws/robots/<robot_id>/) ──► فرمان به ربات
   ▲
   │  ack: accepted → in_progress → completed | rejected | failed
   ▼
Mission(status) + ack_status + started_at/completed_at  →  داشبورد آشپزخانه
```

نکته‌های ثابت‌شده:

- شماره میز فقط از `order.table` خوانده می‌شود؛ هیچ مقصدی هاردکد نیست.
- نگاشت مقصد فقط در `restaurant/movement_command.py` است: `4 → TABLE_04`.
- `Mission.status = in_progress` فقط با گزارش `in_progress` ربات ثبت می‌شود.
- قطع ارتباط یا Timeout هرگز `completed` نمی‌سازد؛ `failed` با `error_type` ثبت می‌شود.

---

## ۳. قرارداد فرمان (JSON 1.0)

```json
{
  "protocol_version": "1.0",
  "command_id": "9b1c7f0e-6a0d-4a53-8f0e-1d2c3b4a5f60",
  "robot_id": "RBOT-01",
  "command_type": "MOVE_TO_TABLE",
  "mission_id": "3f7c1b9e-1f3a-4c1e-9f7a-2b8d5c6e7f80",
  "destination_id": "TABLE_04",
  "created_at": "2026-12-12T10:20:30+00:00",
  "parameters": {}
}
```

لغو:

```json
{ "command_type": "CANCEL", "destination_id": "", "parameters": {} }
```

فرمان از سرور به ربات در این پاکت می‌آید:

```json
{ "event": "command", "command": { ... } }
```

پاسخ ربات:

```json
{
  "event": "ack",
  "command_id": "9b1c7f0e-...",
  "mission_id": "3f7c1b9e-...",
  "status": "accepted | in_progress | completed | rejected | failed",
  "error_code": "optional",
  "error_message": "optional"
}
```

قواعد اجباری سمت ربات:

1. `command_id` را نگه دار؛ فرمان تکراری با همان `command_id` **دوباره اجرا نشود**.
2. `destination_id` خارج از `TABLE_01..TABLE_N` اجرا نشود.
3. پس از `accepted`، حرکت را شروع کن و `in_progress` بفرست.
4. `completed` را فقط پس از رسیدن واقعی به میز بفرست.
5. اگر مسیر بسته است یا فرمان نامعتبر، `rejected` بفرست — سکوت نکن.

---

## ۴. اتصال ESP32

Firmware در این مخزن نیست، پس دو راه پیش روی شماست.

### راه الف — WebSocket (همان چیزی که Backend امروز پشتیبانی می‌کند)

آدرس: `ws://<server>/ws/robots/RBOT-01/?token=<ROBOT_API_TOKEN>`

- احراز هویت: توکن مشترک؛ بدون توکن اتصال بسته می‌شود (کد ۴۴۰۱).
- کتابخانهٔ پیشنهادی ESP32: `arduinoWebSockets` یا `ESPAsyncWebServer`.
- ربات فقط فرمان‌های `robot_id` خودش را می‌گیرد (گروه `robot_<robot_id>`).

### راه ب — MQTT (اگر Firmware فعلی شما MQTT است)

`README.md` قدیمی می‌گوید سخت‌افزار از MQTT استفاده می‌کند، ولی **کد آن در دسترس نیست**.
برای این حالت باید یک Adapter نوشته شود:

```
mission_dispatch → RobotTransport (کلاس تازهٔ MqttRobotTransport)
    publish  robot/<robot_id>/command   ← همان JSON ۱.۰
    subscribe robot/<robot_id>/status   → همان قالب ack بالا
```

جای افزودن: `restaurant/robot_transport.py` (کلاس جدید + یک مقدار تازه در
`ROBOT_TRANSPORT_BACKEND`). ما این Adapter را نساختیم، چون تا پروتکل واقعی
Firmware دیده نشود، انتخاب موضوع (topic)، QoS و رمزنگاری حدس خواهد بود.

تنظیمات فعلی ربات (`.env`):

| متغیر | معنا |
|---|---|
| `ROBOT_TRANSPORT_BACKEND` | `memory` (پیش‌فرض/تست) یا `channels` (WebSocket واقعی) |
| `ROBOT_API_TOKEN` | توکن مشترک ربات؛ بدون آن اتصال رد می‌شود |
| `ROBOT_ACK_TIMEOUT_SECONDS` | مهلت تأیید فرمان (پیش‌فرض ۵) |
| `MISSION_DEFAULT_ROBOT_ID` | ربات پیش‌فرض (`RBOT-01`) |
| `ROBOT_DELIVERY_SECONDS` | زمان تقریبی سفر برای شمارندهٔ مشتری |
| `ROBOT_RETRY_ENABLED` | تلاش مجدد خودکار؛ پیش‌فرض `0` (خاموش) |

---

## ۵. تعریف مقصد میزها

- تعداد میزها یک منبع دارد: `FLOOR_TOTAL_TABLES` در `RestaurantRobot/settings.py`
  (قابل تغییر با متغیر محیطی `FLOOR_TOTAL_TABLES`؛ پیش‌فرض `4`).
- نگاشت: `1 → TABLE_01` … `N → TABLE_NN`.
- اعتبارسنجی در سه نقطه: مدل `Mission`، `movement_command.normalize_table_number`،
  و انتخاب میز در صفحهٔ مشتری.
- اگر نقشهٔ فیزیکی سالن با این شماره‌ها نمی‌خواند، فقط همان تنظیم را عوض کنید؛
  کد دیگری عدد هاردکد ندارد.

---

## ۶. شبیه‌ساز ربات

```bash
# ۱. سرور با توکن ربات
ROBOT_TRANSPORT_BACKEND=channels ROBOT_API_TOKEN=my-secret python manage.py runserver

# ۲. شبیه‌ساز (ترمینال دوم)
python scripts/robot_simulator.py --robot-id RBOT-01 --token my-secret --travel-seconds 4
```

حالت‌های خطا:

```bash
python scripts/robot_simulator.py --token T --fail-mode reject          # رد فرمان
python scripts/robot_simulator.py --token T --fail-mode timeout         # سکوت → Timeout
python scripts/robot_simulator.py --token T --fail-mode disconnect      # قطع اتصال
python scripts/robot_simulator.py --token T --reject-destination TABLE_02
```

شبیه‌ساز `command_id` تکراری را دوباره اجرا نمی‌کند و برای فرمان خارج از
`1..N` پاسخ `rejected` می‌دهد.

---

## ۷. اجرای تست‌ها

```bash
python manage.py test restaurant            # همهٔ تست‌ها
python -m pytest restaurant/tests_robot_flow.py -q   # سفارش → فرمان → ack → completed
```

`restaurant/tests_robot_flow.py` این‌ها را می‌سنجد: مقصد درست هر میز، سفارش چند میز
هم‌زمان، میز نامعتبر، ربات آفلاین، ack تکراری، ack برای مأموریت ناموجود، و
چرخهٔ کامل روی WebSocket واقعی.

---

## ۸. راه‌اندازی محیط توسعه

```bash
python -m venv .venv
source .venv/bin/activate          # ویندوز: .venv\Scripts\activate
pip install -r requirements.txt
python manage.py migrate
python manage.py collectstatic --noinput
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

برای اتصال ربات واقعی در همان شبکه: `ROBOT_TRANSPORT_BACKEND=channels` و
`ROBOT_API_TOKEN` را در `.env` بگذارید و سرور را با daphne اجرا کنید
(`daphne -b 0.0.0.0 -p 8000 RestaurantRobot.asgi:application`).

کارگر صف (برای مهلت تأیید و Timeout) در فرآیند جدا:

```bash
python manage.py run_mission_queue
```

---

## ۹. محدودیت‌های شناخته‌شده

1. **تشخیص تکرار بین چند فرآیند**: مخزن نتیجهٔ فرمان (`outcome_store`) درون‌حافظه‌ای
   است. اگر Web و worker در دو فرآیند جدا باشند، تکرار فرمان فقط با `command_id`
   در سمت Firmware جلوگیری می‌شود. برای تضمین کامل، `CHANNEL_LAYER_BACKEND=redis`
   و مخزن مشترک لازم است.
2. **پاک شدن سفارش‌ها هنگام بالا آمدن سرور**: `startup_reset` همهٔ سفارش‌ها را پاک
   می‌کند. برای آزمون «ادامهٔ مأموریت پس از ری‌استارت» مقدار
   `STARTUP_RESET_ORDERS=0` را بگذارید.
3. **مسیر فیزیکی**: Backend فقط `destination_id` می‌فرستد. اگر ربات نیاز به
   waypoint دارد، Firmware باید آن را از `destination_id` بسازد؛ یا قرارداد تازه‌ای
   اضافه شود (تصمیم سخت‌افزاری، نه حدس ما).
4. **توقف اضطراری**: دکمهٔ سخت‌افزاری باید مستقل از شبکه کار کند. Backend فقط
   فرمان `CANCEL` دارد و نمی‌تواند جای E-Stop را بگیرد.
