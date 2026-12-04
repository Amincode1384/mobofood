# -*- coding: utf-8 -*-
"""
تست‌های «مدت‌زمان آماده‌سازی (دقیقه)» هر غذا.

زنجیرهٔ کامل بررسی می‌شود:
  منوی سفارشات (افزودن/ویرایش) → اعتبارسنجی سرورساید → ذخیره در پایگاه داده
  → عکس‌برداری (Snapshot) در OrderItem هنگام ثبت سفارش
  → محاسبهٔ Σ (زمان هر غذا × تعداد) و زمان‌سنج ستون «در حال آماده‌سازی».
"""

import json
import uuid

from django.contrib.auth.models import User
from django.test import TestCase

from .models import Category, Food, Order, OrderItem

PAGE_URL = "/manage/menu/"
CREATE_URL = "/api/foods/create/"
FOODS_URL = "/api/foods/"
CREATE_ORDER_URL = "/api/create_order/"


class CookingTestBase(TestCase):
    def setUp(self):
        self.staff, _ = User.objects.get_or_create(
            username="cooking_staff", defaults={"is_staff": True}
        )
        self.client.force_login(self.staff)
        self.category = Category.objects.create(name="غذای ایرانی", icon="🍲")

    def payload(self, **overrides):
        data = {
            "name": "املت",
            "category_id": str(self.category.id),
            "price": "120000",
            "stock": "20",
            "cooking_minutes": "5",
        }
        data.update(overrides)
        return data

    def post_food(self, **overrides):
        return self.client.post(CREATE_URL, self.payload(**overrides))


class AddFoodCookingMinutesTests(CookingTestBase):
    def test_add_food_stores_prep_time(self):
        response = self.post_food(name="املت", cooking_minutes="5")

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["food"]["cooking_minutes"], 5)

        food = Food.objects.get(id=body["food"]["id"])
        self.assertEqual(food.cooking_minutes, 5)
        self.assertEqual(food.name, "املت")

    def test_prep_time_is_required_and_nothing_is_created_without_it(self):
        response = self.post_food(cooking_minutes="")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])
        self.assertEqual(Food.objects.count(), 0)

        body = self.client.post(
            CREATE_URL,
            {k: v for k, v in self.payload().items() if k != "cooking_minutes"},
        )
        self.assertEqual(body.status_code, 400)
        self.assertEqual(Food.objects.count(), 0)

    def test_invalid_prep_time_is_rejected(self):
        for bad in ["0", "-3", "abc", "7.5", "  ", "241"]:
            with self.subTest(cooking_minutes=bad):
                response = self.post_food(cooking_minutes=bad)

                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["success"])
                self.assertEqual(Food.objects.count(), 0)

    def test_upper_bound_is_accepted_at_the_limit_only(self):
        self.assertEqual(self.post_food(cooking_minutes="240").status_code, 200)
        self.assertEqual(Food.objects.get().cooking_minutes, 240)

        self.assertEqual(self.post_food(cooking_minutes="241").status_code, 400)
        self.assertEqual(Food.objects.count(), 1)


class EditFoodCookingMinutesTests(CookingTestBase):
    def setUp(self):
        super().setUp()
        self.food = Food.objects.create(
            category=self.category,
            name="کباب کوبیده",
            description="دو سیخ",
            price=250000,
            stock=7,
            cooking_minutes=12,
        )

    def put(self, payload):
        return self.client.put(
            f"{FOODS_URL}{self.food.id}/update/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_edit_form_page_shows_current_prep_time(self):
        page = self.client.get(PAGE_URL)

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="mmCookingMinutes"')
        self.assertContains(page, "مدت‌زمان آماده‌سازی (دقیقه)")
        self.assertContains(page, 'data-cooking-minutes="12"')

    def test_updating_prep_time_persists_and_keeps_other_fields(self):
        response = self.put({"cooking_minutes": 15})

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["cooking_minutes"], 15)
        self.assertEqual(response.json()["food"]["cooking_minutes"], 15)

        self.food.refresh_from_db()
        self.assertEqual(self.food.cooking_minutes, 15)
        self.assertEqual(self.food.name, "کباب کوبیده")
        self.assertEqual(self.food.price, 250000)
        self.assertEqual(self.food.stock, 7)
        self.assertEqual(self.food.description, "دو سیخ")

    def test_editing_other_fields_does_not_wipe_prep_time(self):
        response = self.put({"name": "کباب ویژه", "price": 265000})

        self.assertEqual(response.status_code, 200)
        self.food.refresh_from_db()
        self.assertEqual(self.food.cooking_minutes, 12)
        self.assertEqual(self.food.name, "کباب ویژه")
        self.assertEqual(self.food.price, 265000)

    def test_quick_stock_toggle_does_not_wipe_prep_time(self):
        response = self.put({"stock": 0})

        self.assertEqual(response.status_code, 200)
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock, 0)
        self.assertEqual(self.food.cooking_minutes, 12)

    def test_invalid_prep_time_is_not_saved(self):
        for bad in ["", "0", "-2", "abc", "7.5", "241", None, True]:
            with self.subTest(cooking_minutes=bad):
                response = self.put({"cooking_minutes": bad})

                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["success"])

        self.food.refresh_from_db()
        self.assertEqual(self.food.cooking_minutes, 12)

    def test_page_reflects_the_new_value_after_save(self):
        self.put({"cooking_minutes": 18})

        page = self.client.get(PAGE_URL)

        self.assertContains(page, 'data-cooking-minutes="18"')
        self.assertContains(page, "18 دقیقه آماده‌سازی")


class OrderPrepTimeTests(CookingTestBase):
    """زمان منو → Snapshot در سفارش → مجموع و زمان‌سنج داشبورد."""

    def make_food(self, name, minutes, price=100000, stock=50):
        return Food.objects.create(
            category=self.category,
            name=name,
            price=price,
            stock=stock,
            cooking_minutes=minutes,
        )

    def place_order(self, items, table=5, seat="T05-top"):
        """items: لیستی از (Food, quantity). میز/صندلی باید آزاد باشد."""
        payload = {
            "table": table,
            "foods": [{"id": food.id, "qty": quantity} for food, quantity in items],
            "seats": [seat],
            "idempotency_key": uuid.uuid4().hex,
        }
        return self.client.post(
            CREATE_ORDER_URL, data=json.dumps(payload), content_type="application/json"
        )

    def accept(self, order_id):
        return self.client.post(
            f"/api/orders/{order_id}/accept/",
            data=json.dumps({}),
            content_type="application/json",
        )

    def test_order_snapshots_menu_prep_time(self):
        kabab = self.make_food("کباب", 12)

        response = self.place_order([(kabab, 1)])
        self.assertEqual(response.status_code, 200, response.content)
        order_id = response.json()["order_id"]

        item = OrderItem.objects.get(order_id=order_id)
        self.assertEqual(item.cooking_minutes, 12)

        # تغییر منو نباید سفارش قبلی را عوض کند.
        kabab.cooking_minutes = 15
        kabab.save(update_fields=["cooking_minutes"])

        item.refresh_from_db()
        self.assertEqual(item.cooking_minutes, 12)

        # سفارش جدید (روی میز دیگر، چون صندلی میز قبل اشغال است) از مقدار
        # فعلی منو استفاده می‌کند.
        second_response = self.place_order([(kabab, 1)], table=6, seat="T06-top")
        self.assertEqual(second_response.status_code, 200, second_response.content)
        second = second_response.json()["order_id"]
        self.assertEqual(OrderItem.objects.get(order_id=second).cooking_minutes, 15)

    def test_total_prep_time_sums_food_time_times_quantity(self):
        omelet = self.make_food("املت", 5)
        kabab = self.make_food("کباب", 12)

        response = self.place_order([(omelet, 2), (kabab, 1)])
        self.assertEqual(response.status_code, 200, response.content)

        # سفارش تازه بدون تأیید آشپزخانه وارد آماده‌سازی می‌شود.
        self.assertEqual(response.json()["status"], "cooking")
        self.assertEqual(response.json()["total_cooking_minutes"], 22)

        order = Order.objects.get(id=response.json()["order_id"])
        self.assertEqual(order.status, "cooking")
        self.assertAlmostEqual(
            (order.eta_at - order.cooking_started_at).total_seconds(), 22 * 60, delta=2
        )

    def test_single_food_order_uses_its_own_time(self):
        steak = self.make_food("استیک", 20)

        response = self.place_order([(steak, 1)])

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total_cooking_minutes"], 20)

    def test_food_without_prep_time_blocks_accept_with_clear_error(self):
        # سفارش تازه خودکار وارد آماده‌سازی می‌شود؛ برای تست اعتبارسنجی
        # accept یک سفارش در وضعیت «جدید» (مثل دادهٔ قدیمی) می‌سازیم.
        order = Order.objects.create(table="8", total=1000, status="new")
        OrderItem.objects.create(
            order=order, name="پاستا", quantity=1, price=1000, cooking_minutes=0
        )

        response = self.accept(order.id)

        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertFalse(body["success"])
        self.assertIn("زمان آماده‌سازی", body["error"])

        order.refresh_from_db()
        self.assertEqual(order.status, "new")
        self.assertIsNone(order.eta_at)
        self.assertIsNone(order.cooking_started_at)

    def test_board_payload_carries_server_clock_and_prep_time(self):
        food = self.make_food("جوجه", 15)

        # سفارش خودکار در حال آماده‌سازی است؛ نیازی به accept نیست.
        order_id = self.place_order([(food, 1)]).json()["order_id"]

        orders = self.client.get("/api/orders/").json()
        card = next(order for order in orders if order["id"] == order_id)

        self.assertEqual(card["items"][0]["cooking_minutes"], 15)
        self.assertIsNotNone(card["server_now"])
        self.assertIsNotNone(card["cooking_started_at"])
        self.assertIsNotNone(card["eta_at"])

    def test_operator_override_recomputes_total_and_rejects_zero(self):
        omelet = self.make_food("املت", 5)
        order_id = self.place_order([(omelet, 2)]).json()["order_id"]

        item = OrderItem.objects.get(order_id=order_id)
        url = f"/api/orders/{order_id}/items/{item.id}/cooking_minutes/"

        response = self.client.post(
            url, data=json.dumps({"minutes": 20}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_cooking_minutes"], 40)

        rejected = self.client.post(
            url, data=json.dumps({"minutes": 0}), content_type="application/json"
        )
        self.assertEqual(rejected.status_code, 400)

        item.refresh_from_db()
        self.assertEqual(item.cooking_minutes, 20)
