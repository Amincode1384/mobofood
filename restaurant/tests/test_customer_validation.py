# -*- coding: utf-8 -*-
"""
Integration tests for customer information validation
Tests the auth gate form and customer data handling

بازنویسیشده بر اساس قرارداد فعلی API (مدل/رفتار قدیمی حذف شده است):

  * مدل ``Customer`` دیگر وجود ندارد؛ اطلاعات مشتری روی خودِ ``Order``
    ذخیره میشود (``customer_name`` / ``customer_phone``) و بازشناسی
    مشتریِ بازگشتی از روی شماره تلفنِ سفارش‌ها انجام میشود.
  * ``create_order`` به ``idempotency_key`` (الگوی ``[A-Za-z0-9_-]{16,64}``)
    و حداقل یک صندلی نیاز دارد و میز باید در بازهٔ مجاز باشد.
  * ``Food`` فیلدهای ``is_active`` و ``stock`` دارد (نه ``available``)؛
    سفارش وقتی موجودی کافی نداشته باشد رد میشود.
  * نام مشتری سمت سرور «اختیاری» است (فقط برای فاکتور) و الزام آن در فرم
    ورودِ HTML با ویژگی ``required`` اعمال میشود؛ تلفن هم اختیاری است ولی
    در صورت وارد شدن باید معتبر باشد.
"""

import json
import uuid

from django.test import Client, TestCase

from restaurant.models import Category, Food, Order


def _idempotency_key():
    """کلید یکتای معتبر برای هر درخواست (الگوی views.IDEMPOTENCY_KEY_RE)."""
    return "custval-" + uuid.uuid4().hex


class CustomerValidationTests(TestCase):
    """Test customer information validation and auth gate"""

    def setUp(self):
        """Set up test client and test data"""
        self.client = Client()

        # Create test food category and food items
        self.category = Category.objects.create(
            name="تست",
            icon="🍔"
        )
        self.food = Food.objects.create(
            name="همبرگر تست",
            price=50000,
            description="برای تست",
            category=self.category,
            stock=100,
            is_active=True,
        )

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _payload(self, **overrides):
        """بدنهٔ استاندارد ثبت سفارش؛ هر فراخوانی کلید idempotency یکتا دارد."""
        data = {
            "table": 1,
            "seats": ["T01-top"],
            "name": "علی",
            "idempotency_key": _idempotency_key(),
            "foods": [
                {
                    "id": self.food.id,
                    "name": self.food.name,
                    "price": self.food.price,
                    "qty": 1,
                }
            ],
        }
        data.update(overrides)
        return data

    def _post(self, data):
        return self.client.post(
            "/api/create_order/",
            data=json.dumps(data),
            content_type="application/json",
        )

    @staticmethod
    def _body(response):
        return json.loads(response.content.decode("utf-8"))

    # 1) نام مشتری
    def test_customer_name_required(self):
        """نام در فرم ورود الزامی است؛ سرور نامِ غایب/خالی را میپذیرد.

        نام فقط برای فاکتور است، بنابراین سرور آن را الزامی نمیکند و
        الزام واقعی سمت کلاینت (فرم auth) با ویژگی ``required`` اعمال
        میشود. هر دو لایه همینجا سنجیده میشود.
        """
        # --- لایهٔ سرور: نام غایب نباید ثبت سفارش را شکست دهد ---
        payload = self._payload()
        del payload["name"]

        response = self._post(payload)

        self.assertEqual(response.status_code, 200, response.content)
        data = self._body(response)
        self.assertTrue(data["success"])

        order = Order.objects.get(id=data["order_id"])
        self.assertEqual(order.customer_name, "")

        # --- لایهٔ کلاینت: فرم ورود فیلد نام را الزامی کرده است ---
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        content = page.content.decode("utf-8")
        self.assertIn('id="authName"', content)
        self.assertIn("required", content)

    def test_customer_name_validation(self):
        """نام خالی/فقط فاصله نرمال میشود و نام دارای فاصلهٔ زائد trim میشود."""
        # Empty name
        response = self._post(self._payload(name=""))
        self.assertEqual(response.status_code, 200, response.content)
        order = Order.objects.get(id=self._body(response)["order_id"])
        self.assertEqual(order.customer_name, "")

        # روی هر میز فقط یک سفارش فعال مجاز است؛ سفارش قبلی پاک می‌شود.
        Order.objects.all().delete()

        # Whitespace only → به جای "   " باید رشتهٔ خالی ذخیره شود
        response = self._post(
            self._payload(name="   ", seats=["T01-right"])
        )
        self.assertEqual(response.status_code, 200, response.content)
        order = Order.objects.get(id=self._body(response)["order_id"])
        self.assertEqual(order.customer_name, "")

        Order.objects.all().delete()

        # نام با فاصلهٔ اضافی دورش باید trim شود
        response = self._post(
            self._payload(name="  علی  ", seats=["T01-bottom"])
        )
        self.assertEqual(response.status_code, 200, response.content)
        order = Order.objects.get(id=self._body(response)["order_id"])
        self.assertEqual(order.customer_name, "علی")

    def test_customer_phone_optional(self):
        """Test that phone number is optional"""
        response = self._post(self._payload(name="علی"))

        self.assertEqual(response.status_code, 200, response.content)
        data = self._body(response)
        self.assertTrue(data["success"])

        order = Order.objects.get(id=data["order_id"])
        self.assertEqual(order.customer_phone, "")

    def test_customer_phone_validation(self):
        """Test phone number validation"""
        # Valid Iranian phone number
        response = self._post(
            self._payload(name="علی", phone="09121234567")
        )
        self.assertEqual(response.status_code, 200, response.content)
        order = Order.objects.get(id=self._body(response)["order_id"])
        self.assertEqual(order.customer_phone, "09121234567")

        # Invalid phone format → باید قبل از ساخت سفارش رد شود
        Order.objects.all().delete()
        response = self._post(
            self._payload(
                name="علی", phone="123", seats=["T01-right"],
            )
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("error", self._body(response))
        self.assertEqual(
            Order.objects.filter(customer_phone="123").count(), 0
        )

    # 2) بازشناسی مشتری با شماره تلفن
    def test_customer_check_by_phone(self):
        """Test customer lookup by phone number"""
        # اطلاعات مشتری روی سفارش ثبت میشود (مدل Customer حذف شده).
        Order.objects.create(
            table="3",
            total=0,
            status="new",
            customer_name="محمد",
            customer_phone="09121234567",
        )

        response = self.client.get("/api/customer/check/?phone=09121234567")

        self.assertEqual(response.status_code, 200)
        data = self._body(response)
        self.assertTrue(data["found"])
        self.assertEqual(data["name"], "محمد")

    def test_customer_check_not_found(self):
        """Test customer lookup returns not found for new phone"""
        response = self.client.get("/api/customer/check/?phone=09999999999")

        self.assertEqual(response.status_code, 200)
        data = self._body(response)
        self.assertFalse(data["found"])

        # شمارهٔ خالی هم نباید خطا بدهد
        response = self.client.get("/api/customer/check/?phone=")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self._body(response)["found"])

    def test_returning_customer_creates_single_record(self):
        """مشتریِ بازگشتی سفارش دوم را با همان شماره ثبت میکند (بدون تکرار).

        قبلاً یک ردیف جداگانه در جدول ``Customer`` ساخته میشد؛ اکنون
        اطلاعات مشتری روی هر سفارش مینشیند و بازشناسی از روی شماره است.
        """
        first = self._post(
            self._payload(name="رضا", phone="09123456789",
                          seats=["T01-top"])
        )
        self.assertEqual(first.status_code, 200, first.content)

        # Second order with same phone (صندلی/میز متفاوت تا تداخل رزرو نباشد)
        second = self._post(
            self._payload(name="رضا", phone="09123456789",
                          table=2, seats=["T02-top"])
        )
        self.assertEqual(second.status_code, 200, second.content)

        # دو سفارش با یک شماره — نه دو موجودیت مشتریِ جداگانه
        orders = Order.objects.filter(customer_phone="09123456789")
        self.assertEqual(orders.count(), 2)
        for order in orders:
            self.assertEqual(order.customer_name, "رضا")

        # و بازشناسی تلفنی هر دو سفارش را با همان نام میبیند
        response = self.client.get("/api/customer/check/?phone=09123456789")
        data = self._body(response)
        self.assertTrue(data["found"])
        self.assertEqual(data["name"], "رضا")

    def test_order_creation_with_valid_customer(self):
        """Test complete order creation with valid customer info"""
        response = self._post(
            self._payload(
                name="احمد",
                phone="09121234567",
                seats=["T01-top", "T01-right"],
                foods=[
                    {
                        "id": self.food.id,
                        "name": self.food.name,
                        "price": self.food.price,
                        "qty": 2,
                    }
                ],
            )
        )

        self.assertEqual(response.status_code, 200, response.content)
        data = self._body(response)
        self.assertTrue(data["success"])
        self.assertIn("order_id", data)

        # Verify customer info was stored on the order
        order = Order.objects.get(id=data["order_id"])
        self.assertEqual(order.customer_name, "احمد")
        self.assertEqual(order.customer_phone, "09121234567")
        self.assertEqual(str(order.table), "1")
        self.assertEqual(order.total, 100000)  # 50000 * 2

        # موجودی غذا باید به‌طور واقعی کم شده باشد
        self.food.refresh_from_db()
        self.assertEqual(self.food.stock, 98)
        self.assertEqual(data["total"], 100000)


class CustomerUIValidationTests(TestCase):
    """Test client-side validation behavior"""

    def test_auth_form_html_validation(self):
        """Test that auth form has proper HTML5 validation"""
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")

        # Check for required attribute on name field
        self.assertIn('id="authName"', content)
        self.assertIn("required", content)

        # Check for optional phone field
        self.assertIn('id="authPhone"', content)

        # Check for proper input types
        self.assertIn('type="text"', content)
        self.assertIn('type="tel"', content)

    def test_auth_form_has_validation_hints(self):
        """Test that form has helpful validation hints"""
        response = self.client.get("/")

        content = response.content.decode("utf-8")

        # Check for hint texts
        self.assertIn("auth-field-hint", content)
        self.assertIn("فقط برای ثبت داخل فاکتور", content)
        self.assertIn("اختیاری", content)


class LocalStorageSimulationTests(TestCase):
    """Test localStorage behavior through session simulation"""

    def test_session_persistence(self):
        """Test that customer data persists across requests"""
        # Simulate first visit - create order with customer info
        Order.objects.create(
            table="1",
            total=10000,
            status="new",
            customer_name="حسین",
            customer_phone="09121111111",
            seats="T01-top",
        )

        # Simulate returning visit - check customer
        response = self.client.get("/api/customer/check/?phone=09121111111")

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content.decode("utf-8"))
        self.assertTrue(data["found"])
        self.assertEqual(data["name"], "حسین")
