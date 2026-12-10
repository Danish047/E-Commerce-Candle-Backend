"""End-to-end API tests: storefront contract + admin panel.

    python manage.py test
"""
import hashlib
import hmac
import json
from unittest import mock

from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from catalog.models import Category, Product
from orders.models import Coupon, Order


class StoreFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_store", "--owner", "owner@test.in", "--password", "Owner@1234", verbosity=0)

    def setUp(self):
        self.c = APIClient()

    def test_api_root(self):
        expected = {"service": "GenzinIT API", "status": "ok"}
        for url in ["/", "/api/"]:
            with self.subTest(url=url):
                r = self.c.get(url)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json(), expected)

    def test_admin_shortcut_redirects_to_django_admin(self):
        for url in ["/admin", "/admin/"]:
            with self.subTest(url=url):
                response = self.c.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], "/django-admin/")

    @override_settings(DEBUG=False)
    def test_uploaded_product_photo_is_served_in_production(self):
        image_path = default_storage.save(
            "products/media-serving-test.jpg",
            SimpleUploadedFile("media-serving-test.jpg", b"test image", content_type="image/jpeg"),
        )
        self.addCleanup(default_storage.delete, image_path)

        response = self.c.get(f"/media/{image_path}")
        self.addCleanup(response.close)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")

    def test_openapi_schema_and_documentation(self):
        schema_response = self.c.get("/api/schema/?format=json")
        self.assertEqual(schema_response.status_code, 200)
        schema = json.loads(schema_response.content)
        paths = schema["paths"]
        self.assertIn("jwtAuth", schema["components"]["securitySchemes"])
        for endpoint in ["/api/auth/login/", "/api/products/", "/api/orders/", "/api/admin/dashboard/"]:
            self.assertIn(endpoint, paths)
        self.assertEqual(self.c.get("/api/docs/").status_code, 200)
        self.assertEqual(self.c.get("/api/redoc/").status_code, 200)

    def register(self, email="priya@test.in"):
        r = self.c.post("/api/auth/register/", {"name": "Priya", "email": email, "password": "secret123"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.c.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")
        return r.data

    def address(self):
        return {"name": "Priya", "phone": "9999999999", "line1": "12 MG Road", "line2": "", "city": "Indore",
                "state": "Madhya Pradesh", "pincode": "452001"}

    def test_catalog_contract(self):
        r = self.c.get("/api/products/", {"category": "spicy", "ordering": "-price", "page_size": 2})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.data), {"count", "next", "previous", "results"})
        p = r.data["results"][0]
        for key in ["slug", "notes", "moods", "occasions", "images", "rating", "compare_price", "color"]:
            self.assertIn(key, p)
        self.assertEqual(self.c.get(f"/api/products/{p['slug']}/").status_code, 200)
        self.assertEqual(self.c.get("/api/products/does-not-exist/").status_code, 404)
        self.assertTrue(self.c.get("/api/products/", {"search": "cardamom"}).data["count"] >= 1)
        self.assertEqual(len(self.c.get("/api/categories/").data), 7)  # 6 candle + "3D Models"
        self.assertEqual(len(self.c.get("/api/categories/?section=candles").data), 6)
        self.assertEqual(len(self.c.get("/api/quiz/").data["questions"]), 3)
        rec = self.c.post("/api/quiz/recommend/", {"answers": {"mood": "cosy", "category": "spicy", "occasion": "diwali"}}, format="json")
        self.assertEqual(len(rec.data["products"]), 3)

    def test_coupons(self):
        r = self.c.post("/api/coupons/validate/", {"code": "welcome10", "subtotal": 1798}, format="json")
        self.assertEqual(r.data, {"valid": True, "code": "WELCOME10", "discount": 180, "message": "10% off your first order"})
        r = self.c.post("/api/coupons/validate/", {"code": "FLAT150", "subtotal": 500}, format="json")
        self.assertFalse(r.data["valid"])
        self.assertIn("more", r.data["message"])

    def test_cod_order_and_review(self):
        self.register()
        p = Product.objects.get(slug="monsoon-chai")
        start = p.stock
        r = self.c.post("/api/orders/", {
            "items": [{"product_id": p.id, "quantity": 2}], "shipping_address": self.address(),
            "coupon_code": "WELCOME10", "payment_method": "cod",
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        o = r.data["order"]
        self.assertIsNone(r.data["razorpay"])
        self.assertEqual((o["subtotal"], o["discount"], o["shipping"], o["total"]), (1798, 180, 0, 1618))
        self.assertEqual(o["status"], "processing")
        p.refresh_from_db()
        self.assertEqual(p.stock, start - 2)
        self.assertEqual(Coupon.objects.get(code="WELCOME10").times_used, 1)
        self.assertEqual(len(self.c.get("/api/orders/").data), 1)
        self.assertEqual(self.c.get(f"/api/orders/{o['order_number']}/").status_code, 200)
        rv = self.c.post(f"/api/products/{p.slug}/reviews/", {"rating": 5, "comment": "Lovely"}, format="json")
        self.assertEqual(rv.status_code, 201)
        self.assertTrue(rv.data["verified"])

    def test_stock_limit(self):
        p = Product.objects.get(slug="monsoon-chai")
        r = self.c.post("/api/orders/", {"items": [{"product_id": p.id, "quantity": p.stock + 1}],
                                         "shipping_address": self.address(), "email": "g@x.in", "payment_method": "cod"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("left", r.data["detail"])

    @override_settings(RAZORPAY_KEY_ID="rzp_test_x", RAZORPAY_KEY_SECRET="secret")
    def test_razorpay_flow(self):
        p = Product.objects.get(slug="goa-sunset")
        with mock.patch("razorpay.Client") as client:
            client.return_value.order.create.return_value = {"id": "order_ABC"}
            r = self.c.post("/api/orders/", {"items": [{"product_id": p.id, "quantity": 1}], "shipping_address": self.address(),
                                             "email": "guest@x.in", "payment_method": "razorpay"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["razorpay"]["amount"], (799 + 79) * 100)
        num = r.data["order"]["order_number"]
        bad = self.c.post("/api/payments/verify/", {"order_number": num, "razorpay_order_id": "order_ABC",
                                                    "razorpay_payment_id": "pay_1", "razorpay_signature": "nope"}, format="json")
        self.assertEqual(bad.status_code, 400)
        sig = hmac.new(b"secret", b"order_ABC|pay_1", hashlib.sha256).hexdigest()
        ok = self.c.post("/api/payments/verify/", {"order_number": num, "razorpay_order_id": "order_ABC",
                                                   "razorpay_payment_id": "pay_1", "razorpay_signature": sig}, format="json")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual((ok.data["order"]["payment_status"], ok.data["order"]["status"]), ("paid", "processing"))

    def test_online_payment_without_keys(self):
        p = Product.objects.first()
        r = self.c.post("/api/orders/", {"items": [{"product_id": p.id, "quantity": 1}], "shipping_address": self.address(),
                                         "email": "g@x.in", "payment_method": "razorpay"}, format="json")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(Order.objects.count(), 0)  # rolled back, stock untouched


class AdminPanelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_store", "--owner", "owner@test.in", "--password", "Owner@1234", verbosity=0)

    def setUp(self):
        cache.clear()  # the admin login throttle (10/min) is shared across tests
        self.c = APIClient()
        r = self.c.post("/api/admin/auth/login/", {"email": "owner@test.in", "password": "Owner@1234"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data["user"]["role"], "owner")
        self.c.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access']}")

    def test_customer_cannot_use_admin(self):
        c = APIClient()
        c.post("/api/auth/register/", {"name": "A", "email": "a@x.in", "password": "secret123"}, format="json")
        r = c.post("/api/admin/auth/login/", {"email": "a@x.in", "password": "secret123"}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(APIClient().get("/api/admin/dashboard/").status_code, 401)

    def test_dashboard_and_lists(self):
        for url in ["dashboard/?days=7", "products/", "orders/", "customers/", "coupons/", "reviews/", "messages/",
                    "subscribers/", "leads/", "categories/", "moods/", "occasions/", "quiz/", "settings/", "staff/", "nav-counts/",
                    "search/?q=chai"]:
            r = self.c.get(f"/api/admin/{url}")
            self.assertEqual(r.status_code, 200, f"{url}: {r.content[:200]}")
        self.assertEqual(len(self.c.get("/api/admin/dashboard/?days=7").data["series"]), 7)

    def test_product_crud(self):
        cat = self.c.get("/api/admin/categories/").data[0]["id"]
        r = self.c.post("/api/admin/products/", {"name": "Rose Chai", "price": 699, "category": cat, "stock": 5,
                                                 "color": "#AA5566", "notes": {"top": "Rose, Tea", "middle": [], "base": []}}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["slug"], "rose-chai")
        self.assertEqual(r.data["notes"]["top"], ["Rose", "Tea"])
        pid = r.data["id"]
        self.assertEqual(self.c.post(f"/api/admin/products/{pid}/images/", {"url": "https://example.com/a.jpg"}).status_code, 201)
        self.assertEqual(self.c.patch(f"/api/admin/products/{pid}/", {"compare_price": 600}, format="json").status_code, 400)
        self.assertEqual(self.c.post(f"/api/admin/products/{pid}/duplicate/").status_code, 201)
        self.assertEqual(self.c.delete(f"/api/admin/products/{pid}/").status_code, 204)

    def test_order_status_releases_stock(self):
        p = Product.objects.get(slug="monsoon-chai")
        start = p.stock
        store = APIClient()
        r = store.post("/api/orders/", {"items": [{"product_id": p.id, "quantity": 3}], "email": "g@x.in", "payment_method": "cod",
                                        "shipping_address": {"name": "G", "phone": "9", "line1": "x", "city": "y", "state": "z", "pincode": "452001"}},
                       format="json")
        num = r.data["order"]["order_number"]
        up = self.c.patch(f"/api/admin/orders/{num}/", {"status": "shipped", "tracking_url": "https://track.example/1", "courier": "Delhivery"}, format="json")
        self.assertEqual(up.status_code, 200, up.content)
        self.assertEqual(up.data["status"], "shipped")
        cancel = self.c.patch(f"/api/admin/orders/{num}/", {"status": "cancelled"}, format="json")
        self.assertEqual(cancel.data["status"], "cancelled")
        p.refresh_from_db()
        self.assertEqual(p.stock, start)
        self.assertEqual(self.c.patch(f"/api/admin/orders/{num}/", {"status": "processing"}, format="json").status_code, 400)
        self.assertGreaterEqual(len(cancel.data["events"]), 3)
        self.assertEqual(self.c.get("/api/admin/orders/export/").status_code, 200)

    def _section(self, name="3D Printing"):
        from catalog.models import Section
        return Section.objects.get_or_create(slug=name.lower().replace(" ", "-"), defaults={"name": name})[0]

    def test_staff_can_add_order_manually(self):
        p = Product.objects.get(slug="monsoon-chai")
        start = p.stock
        body = {
            "items": [{"product_id": p.id, "quantity": 2, "price": 500}],
            "shipping_address": {"name": "Walk-in Ravi", "phone": "9876543210"},
            "payment_method": "offline", "status": "delivered", "source": "walkin",
            "discount": 100, "shipping": 0, "admin_note": "Sold at the stall", "advance": {"amount": 900, "method": "upi"},
        }
        r = self.c.post("/api/admin/orders/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.data["subtotal"], r.data["discount"], r.data["total"], r.data["amount_paid"], r.data["balance"]),
                         (1000, 100, 900, 900, 0))
        self.assertEqual((r.data["status"], r.data["payment_status"], r.data["email"], r.data["production_status"]),
                         ("delivered", "paid", "", ""))
        self.assertEqual(r.data["payments"][0]["method"], "upi")
        p.refresh_from_db()
        self.assertEqual(p.stock, start - 2)
        num = r.data["order_number"]
        self.assertEqual(self.c.patch(f"/api/admin/orders/{num}/", {"admin_note": "ok"}, format="json").status_code, 200)
        # wrong inputs are refused
        bad = [
            {**body, "items": [{"product_id": p.id, "quantity": 99999}]},
            {**body, "payment_method": "razorpay"},
            {**body, "advance": {"amount": 5000}},
            {**body, "items": [{"custom": True, "name": "", "price": 10, "quantity": 1}]},
            {**body, "items": [{"custom": True, "name": "X", "quantity": 1}]},
            {**body, "items": []},
            {**body, "shipping_address": {"name": "No phone"}},
        ]
        for b in bad:
            self.assertEqual(self.c.post("/api/admin/orders/", b, format="json").status_code, 400, b)
        self.assertEqual(APIClient().post("/api/admin/orders/", body, format="json").status_code, 401)

    def test_custom_order_with_advance_and_production(self):
        sec = self._section()
        p = Product.objects.get(slug="monsoon-chai")
        start = p.stock
        r = self.c.post("/api/admin/orders/", {
            "items": [
                {"custom": True, "name": "Couple figurine", "details": "6 inch, wedding", "price": 3500, "quantity": 1,
                 "section_id": sec.id, "reference_url": "https://example.com/photo.jpg"},
                {"product_id": p.id, "quantity": 1},
            ],
            "shipping_address": {"name": "Priya", "phone": "9000000000", "line1": "1 MG Road", "city": "Lucknow", "state": "Uttar Pradesh", "pincode": "226001"},
            "email": "priya@x.in", "payment_method": "offline", "source": "instagram", "shipping": 0,
            "due_date": "2026-12-25", "advance": {"amount": 1000, "method": "upi", "note": "GPay"},
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        o = r.data
        total = 3500 + p.price
        self.assertEqual((o["total"], o["amount_paid"], o["balance"], o["payment_status"]), (total, 1000, total - 1000, "partial"))
        self.assertEqual((o["production_status"], o["due_date"], o["source"]), ("designing", "2026-12-25", "instagram"))
        custom = [i for i in o["items"] if i["is_custom"]][0]
        self.assertEqual((custom["product_id"], custom["section_name"], custom["details"]), (None, "3D Printing", "6 inch, wedding"))
        p.refresh_from_db()
        self.assertEqual(p.stock, start - 1)  # only the catalogue line touches stock
        num = o["order_number"]

        # filters
        self.assertEqual(self.c.get("/api/admin/orders/?custom=1").data["count"], 1)
        self.assertEqual(self.c.get(f"/api/admin/orders/?section={sec.id}").data["count"], 1)
        self.assertEqual(self.c.get("/api/admin/orders/?balance=due").data["results"][0]["order_number"], num)

        # payments: too much is refused, the balance closes it
        self.assertEqual(self.c.post(f"/api/admin/orders/{num}/payments/", {"amount": total}, format="json").status_code, 400)
        self.assertEqual(self.c.post(f"/api/admin/orders/{num}/payments/", {"amount": 0}, format="json").status_code, 400)
        r = self.c.post(f"/api/admin/orders/{num}/payments/", {"amount": 500, "method": "cash"}, format="json")
        self.assertEqual((r.status_code, r.data["amount_paid"], r.data["payment_status"]), (201, 1500, "partial"))
        r = self.c.patch(f"/api/admin/orders/{num}/", {"payment_status": "paid"}, format="json")
        self.assertEqual((r.data["amount_paid"], r.data["balance"], r.data["payment_status"], len(r.data["payments"])),
                         (total, 0, "paid", 3))
        self.assertEqual(self.c.patch(f"/api/admin/orders/{num}/", {"payment_status": "partial"}, format="json").status_code, 400)
        self.assertEqual(self.c.patch(f"/api/admin/orders/{num}/", {"payment_status": "pending"}, format="json").status_code, 400)

        # production steps, then shipping marks it ready
        r = self.c.patch(f"/api/admin/orders/{num}/", {"production_status": "printing", "due_date": ""}, format="json")
        self.assertEqual((r.data["production_status"], r.data["due_date"]), ("printing", None))
        self.assertEqual(self.c.patch(f"/api/admin/orders/{num}/", {"production_status": "flying"}, format="json").status_code, 400)
        r = self.c.patch(f"/api/admin/orders/{num}/", {"status": "shipped", "tracking_url": "https://t.example/1"}, format="json")
        self.assertEqual((r.data["status"], r.data["production_status"]), ("shipped", "ready"))
        self.assertEqual(self.c.get("/api/admin/orders/export/").status_code, 200)
        # cancelling puts only real stock back; a refund can then be recorded
        r = self.c.patch(f"/api/admin/orders/{num}/", {"status": "cancelled"}, format="json")
        p.refresh_from_db()
        self.assertEqual((r.data["status"], p.stock), ("cancelled", start))
        self.assertEqual(self.c.post(f"/api/admin/orders/{num}/payments/", {"amount": 1}, format="json").status_code, 400)
        self.assertEqual(self.c.patch(f"/api/admin/orders/{num}/", {"payment_status": "refunded"}, format="json").data["payment_status"], "refunded")

    def test_cod_delivery_records_cash(self):
        p = Product.objects.get(slug="monsoon-chai")
        r = APIClient().post("/api/orders/", {"items": [{"product_id": p.id, "quantity": 1}], "email": "g@x.in", "payment_method": "cod",
                                              "shipping_address": {"name": "G", "phone": "9", "line1": "x", "city": "y", "state": "z", "pincode": "452001"}},
                             format="json")
        num = r.data["order"]["order_number"]
        self.assertEqual(r.data["order"]["balance"], r.data["order"]["total"])
        self.assertEqual(self.c.patch(f"/api/admin/orders/{num}/", {"payment_status": "refunded"}, format="json").status_code, 400)
        r = self.c.patch(f"/api/admin/orders/{num}/", {"status": "delivered", "payment_status": "paid"}, format="json")
        self.assertEqual((r.data["status"], r.data["payment_status"], r.data["balance"]), ("delivered", "paid", 0))
        self.assertEqual(r.data["payments"][0]["method"], "cash")

    def test_leads_pipeline_and_convert(self):
        sec = self._section()
        r = self.c.post("/api/admin/leads/", {"name": "Aman", "phone": "9111111111", "source": "instagram", "section": sec.id,
                                              "requirement": "Couple figurine for anniversary", "budget": 3000}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        lid = r.data["id"]
        self.assertEqual(self.c.post("/api/admin/leads/", {"name": "X", "requirement": " "}, format="json").status_code, 400)
        self.assertEqual(self.c.get("/api/admin/nav-counts/").data["leads"], 1)  # new lead
        r = self.c.patch(f"/api/admin/leads/{lid}/", {"status": "quoted", "quote_amount": 3200, "next_follow_up": "2020-01-01"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertGreaterEqual(len(r.data["events"]), 4)
        self.assertEqual(self.c.patch(f"/api/admin/leads/{lid}/", {"status": "won"}, format="json").status_code, 400)
        lst = self.c.get("/api/admin/leads/?follow_up=due")
        self.assertEqual((lst.data["count"], lst.data["results"][0]["id"]), (1, lid))
        self.assertEqual(self.c.get("/api/admin/leads/?status=open").data["status_counts"]["due"], 1)
        self.assertEqual(self.c.post(f"/api/admin/leads/{lid}/note/", {"message": "Sent design on WhatsApp"}, format="json").status_code, 201)

        body = {"lead_id": lid, "items": [{"custom": True, "name": "Couple figurine", "price": 3200, "quantity": 1, "section_id": sec.id}],
                "shipping_address": {"name": "Aman", "phone": "9111111111"}, "source": "instagram", "shipping": 0,
                "advance": {"amount": 1500, "method": "upi"}}
        r = self.c.post("/api/admin/orders/", body, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.data["lead_id"], r.data["payment_status"], r.data["balance"]), (lid, "partial", 1700))
        lead = self.c.get(f"/api/admin/leads/{lid}/").data
        self.assertEqual((lead["status"], lead["order_number"]), ("won", r.data["order_number"]))
        self.assertEqual(self.c.post("/api/admin/orders/", body, format="json").status_code, 400)  # converted only once
        self.assertEqual(self.c.patch(f"/api/admin/leads/{lid}/", {"status": "new"}, format="json").status_code, 400)
        self.assertEqual(self.c.patch(f"/api/admin/leads/{lid}/", {"next_follow_up": None}, format="json").status_code, 200)
        self.assertEqual(self.c.delete(f"/api/admin/leads/{lid}/").status_code, 400)
        # a lost lead keeps its reason; an unconverted lead can be deleted
        r = self.c.post("/api/admin/leads/", {"name": "B", "requirement": "Keychain"}, format="json")
        r = self.c.patch(f"/api/admin/leads/{r.data['id']}/", {"status": "lost", "lost_reason": "Too costly"}, format="json")
        self.assertEqual((r.data["status"], r.data["lost_reason"]), ("lost", "Too costly"))
        self.assertEqual(self.c.delete(f"/api/admin/leads/{r.data['id']}/").status_code, 204)
        self.assertEqual(self.c.get("/api/admin/dashboard/?days=7").status_code, 200)
        self.assertEqual(self.c.get("/api/admin/customers/").status_code, 200)

    def test_staff_management(self):
        r = self.c.post("/api/admin/staff/", {"name": "Asha", "email": "asha@test.in", "password": "helper123"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        helper = APIClient()
        tok = helper.post("/api/admin/auth/login/", {"email": "asha@test.in", "password": "helper123"}, format="json").data["access"]
        helper.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}")
        self.assertEqual(helper.get("/api/admin/settings/").status_code, 200)
        self.assertEqual(helper.patch("/api/admin/settings/", {"shipping_fee": 1}, format="json").status_code, 403)
        self.assertEqual(helper.get("/api/admin/staff/").status_code, 403)

    def test_announcements_and_banners_schedule(self):
        from datetime import timedelta
        from django.utils import timezone

        now = timezone.now()
        img = "https://example.com/a.jpg"
        self.c.post("/api/admin/announcements/", {"text": "Live"}, format="json")
        self.c.post("/api/admin/announcements/", {"text": "Future", "start_at": (now + timedelta(days=1)).isoformat()}, format="json")
        self.c.post("/api/admin/announcements/", {"text": "Off", "is_active": False}, format="json")
        r = self.c.post("/api/admin/banners/", {"title": "Diwali", "image_desktop": img, "end_at": (now + timedelta(days=2)).isoformat(), "show_countdown": True}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.c.post("/api/admin/banners/", {"title": "Old", "image_desktop": img, "end_at": (now - timedelta(days=1)).isoformat()}, format="json")
        r = self.c.post("/api/admin/banners/", {"title": "Bad", "image_desktop": img, "show_countdown": True}, format="json")
        self.assertEqual(r.status_code, 400)

        r = APIClient().get("/api/storefront/")
        self.assertEqual([a["text"] for a in r.data["announcements"]], ["Live"])
        self.assertEqual([b["title"] for b in r.data["banners"]["home_hero"]], ["Diwali"])

    def test_sections(self):
        from catalog.models import Section

        # Migration put every seeded product under Candles; 3D Printing starts as Coming soon
        self.assertFalse(Product.objects.filter(section__isnull=True).exists())
        printing = Section.objects.get(slug="3d-printing")
        self.assertEqual(printing.status, "coming_soon")

        store = APIClient()
        sections = store.get("/api/storefront/").data["sections"]
        self.assertEqual([x["slug"] for x in sections], ["candles", "3d-printing"])
        self.assertEqual(store.get("/api/products/?section=candles").data["count"], Product.objects.filter(is_active=True).count())

        # Owner adds a 3D product; hidden from the store until the section goes live
        cat = Category.objects.get(slug="3d-models").id
        r = self.c.post("/api/admin/products/", {
            "name": "Name Plate", "price": 499, "category": cat, "section": printing.id, "stock": 10, "color": "#3366AA",
            "specs": [{"label": "Material", "value": "PLA"}, {"label": "Colour", "value": ""}],
        }, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.data["specs"], [{"label": "Material", "value": "PLA"}])
        self.assertEqual(r.data["section_type"], "general")
        self.assertEqual(store.get("/api/products/?section=3d-printing").data["count"], 0)

        self.assertEqual(self.c.patch(f"/api/admin/sections/{printing.id}/", {"status": "live"}, format="json").status_code, 200)
        r = store.get("/api/products/?section=3d-printing")
        self.assertEqual(r.data["count"], 1)
        self.assertEqual(r.data["results"][0]["section"], "3d-printing")
        self.assertEqual([c["slug"] for c in store.get("/api/categories/?section=3d-printing").data], ["3d-models"])

        # New section from the admin panel
        r = self.c.post("/api/admin/sections/", {"name": "Gifts", "icon": "🎁", "spec_fields": "Size, Colour"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.data["slug"], r.data["spec_fields"]), ("gifts", ["Size", "Colour"]))
        self.assertEqual(self.c.delete(f"/api/admin/sections/{printing.id}/").status_code, 400)  # has products
        self.assertEqual(self.c.delete(f"/api/admin/sections/{r.data['id']}/").status_code, 204)

        self.c.patch(f"/api/admin/sections/{printing.id}/", {"status": "hidden"}, format="json")
        self.assertEqual(store.get("/api/products/?section=3d-printing").data["count"], 0)
        self.assertNotIn("3d-printing", [x["slug"] for x in store.get("/api/sections/").data])
        self.assertIn("by_section", self.c.get("/api/admin/dashboard/").data)

    def test_quote_only_products(self):
        cat = Category.objects.get(slug="3d-models").id
        sec = Category.objects.get(slug="3d-models").section_id
        r = self.c.post("/api/admin/products/", {"name": "Couple Figurine", "category": cat, "section": sec, "stock": 50,
                                                 "color": "#3366AA"}, format="json")
        self.assertEqual(r.status_code, 400)  # no price and not on request
        r = self.c.post("/api/admin/products/", {"name": "Couple Figurine", "category": cat, "section": sec, "stock": 50,
                                                 "color": "#3366AA", "quote_only": True}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(r.data["quote_only"])
        order = APIClient().post("/api/orders/", {
            "items": [{"product_id": r.data["id"], "quantity": 1}], "email": "q@x.in", "payment_method": "cod",
            "shipping_address": {"name": "A", "phone": "9999999999", "line1": "x", "city": "y", "state": "UP", "pincode": "226001"},
        }, format="json")
        self.assertEqual(order.status_code, 400)
        self.assertIn("quote", str(order.data).lower())
