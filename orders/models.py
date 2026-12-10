from django.conf import settings
from django.db import models
from django.utils import timezone


class Coupon(models.Model):
    PERCENT, FLAT = "percent", "flat"

    code = models.CharField(max_length=30, unique=True)
    type = models.CharField(max_length=10, choices=[(PERCENT, "Percent off"), (FLAT, "Flat ₹ off")], default=PERCENT)
    value = models.PositiveIntegerField(help_text="Percent (e.g. 10) or rupees (e.g. 150)")
    max_discount = models.PositiveIntegerField(null=True, blank=True, help_text="Cap for percent coupons")
    min_order = models.PositiveIntegerField(default=0)
    description = models.CharField(max_length=160, blank=True)
    is_active = models.BooleanField(default=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    usage_limit = models.PositiveIntegerField(null=True, blank=True, help_text="Total uses allowed; blank = unlimited")
    times_used = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-is_active", "code"]

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def evaluate(self, subtotal):
        """Returns the contract response for /coupons/validate/."""
        now = timezone.now()
        invalid = {"valid": False, "discount": 0}
        if not self.is_active or (self.starts_at and now < self.starts_at):
            return {**invalid, "message": "Invalid coupon code"}
        if self.expires_at and now > self.expires_at:
            return {**invalid, "message": f"{self.code} has expired"}
        if self.usage_limit is not None and self.times_used >= self.usage_limit:
            return {**invalid, "message": f"{self.code} has been fully redeemed"}
        if subtotal < self.min_order:
            return {**invalid, "message": f"Add ₹{self.min_order - subtotal:,} more to use {self.code}"}
        if self.type == self.PERCENT:
            discount = round(subtotal * self.value / 100)
            if self.max_discount:
                discount = min(discount, self.max_discount)
        else:
            discount = self.value
        discount = min(discount, subtotal)
        return {"valid": True, "code": self.code, "discount": discount, "message": self.description or f"{self.code} applied"}


def check_coupon(code, subtotal):
    code = str(code or "").strip().upper()
    coupon = Coupon.objects.filter(code=code).first() if code else None
    if not coupon:
        return None, {"valid": False, "discount": 0, "message": "Invalid coupon code"}
    return coupon, coupon.evaluate(subtotal)


class Order(models.Model):
    STATUS = [
        ("pending", "Pending payment"),
        ("processing", "Processing"),
        ("shipped", "Shipped"),
        ("delivered", "Delivered"),
        ("cancelled", "Cancelled"),
    ]
    PAYMENT_STATUS = [
        ("pending", "Pending"), ("partial", "Partially paid"), ("paid", "Paid"), ("failed", "Failed"), ("refunded", "Refunded"),
    ]
    PAYMENT_METHODS = [("razorpay", "Online (Razorpay)"), ("cod", "Cash on delivery"), ("offline", "Offline (cash / UPI / bank)")]
    SOURCES = [
        ("website", "Website"), ("instagram", "Instagram"), ("whatsapp", "WhatsApp"), ("phone", "Phone call"),
        ("walkin", "Walk-in"), ("referral", "Referral"), ("other", "Other"),
    ]
    # Only used for made-to-order (custom) work, e.g. 3D figurines
    PRODUCTION = [
        ("designing", "Designing"), ("approval", "Waiting for customer approval"), ("printing", "Printing"),
        ("finishing", "Painting & finishing"), ("ready", "Ready"),
    ]

    order_number = models.CharField(max_length=20, unique=True, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    email = models.EmailField(blank=True, help_text="Can be empty for orders added by staff")

    subtotal = models.PositiveIntegerField()
    discount = models.PositiveIntegerField(default=0)
    coupon = models.ForeignKey(Coupon, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    coupon_code = models.CharField(max_length=30, blank=True, null=True)
    shipping = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField()

    shipping_address = models.JSONField()
    gift_note = models.TextField(blank=True)

    payment_method = models.CharField(max_length=10, choices=PAYMENT_METHODS)
    payment_status = models.CharField(max_length=10, choices=PAYMENT_STATUS, default="pending")
    razorpay_order_id = models.CharField(max_length=60, blank=True, db_index=True)
    razorpay_payment_id = models.CharField(max_length=60, blank=True)

    amount_paid = models.PositiveIntegerField(default=0, help_text="Total received so far (advance + later payments)")
    source = models.CharField(max_length=12, choices=SOURCES, default="website")
    lead = models.ForeignKey("orders.Lead", on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    due_date = models.DateField(null=True, blank=True, help_text="When the customer needs it")

    status = models.CharField(max_length=12, choices=STATUS, default="pending")
    production_status = models.CharField(max_length=12, choices=PRODUCTION, blank=True, default="")
    tracking_url = models.URLField(blank=True, null=True, max_length=500)
    courier = models.CharField(max_length=60, blank=True)
    admin_note = models.TextField(blank=True, help_text="Only visible to staff")
    stock_released = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.order_number

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if not self.order_number:
            self.order_number = f"{settings.ORDER_PREFIX}{10240 + self.pk}"
            Order.objects.filter(pk=self.pk).update(order_number=self.order_number)

    @property
    def balance(self):
        return max(self.total - self.amount_paid, 0)

    @property
    def customer_name(self):
        return (self.shipping_address or {}).get("name") or (self.user.name if self.user else "")


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey("catalog.Product", on_delete=models.SET_NULL, null=True, related_name="order_items")
    # Snapshot, so edits to the product never change past orders
    slug = models.CharField(max_length=120)
    name = models.CharField(max_length=120)
    color = models.CharField(max_length=9, blank=True)
    size = models.CharField(max_length=40, blank=True)
    price = models.PositiveIntegerField()
    quantity = models.PositiveIntegerField()
    # Made-to-order line typed in by staff (no catalogue product, no stock)
    is_custom = models.BooleanField(default=False)
    details = models.TextField(blank=True)
    reference_url = models.URLField(max_length=500, blank=True)
    section = models.ForeignKey("catalog.Section", on_delete=models.SET_NULL, null=True, blank=True, related_name="order_items")

    @property
    def line_total(self):
        return self.price * self.quantity


class OrderEvent(models.Model):
    """Timeline shown on the admin order page."""

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="events")
    message = models.CharField(max_length=255)
    actor = models.CharField(max_length=120, blank=True, help_text="Staff name, 'Customer' or 'System'")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class OrderPayment(models.Model):
    """Every amount received for an order: advance, balance, COD cash, Razorpay."""

    METHODS = [("cash", "Cash"), ("upi", "UPI"), ("bank", "Bank transfer"), ("razorpay", "Razorpay"), ("other", "Other")]

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="payments")
    amount = models.PositiveIntegerField()
    method = models.CharField(max_length=10, choices=METHODS, default="cash")
    note = models.CharField(max_length=160, blank=True)
    actor = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]


class Lead(models.Model):
    """An enquiry that is not an order yet (e.g. "how much for a couple figurine?")."""

    STATUS = [("new", "New"), ("contacted", "Contacted"), ("quoted", "Quote sent"), ("won", "Won"), ("lost", "Lost")]
    OPEN = ("new", "contacted", "quoted")

    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    source = models.CharField(max_length=12, choices=Order.SOURCES, default="instagram")
    section = models.ForeignKey("catalog.Section", on_delete=models.SET_NULL, null=True, blank=True, related_name="leads")
    requirement = models.TextField(help_text="What the customer wants")
    reference_url = models.URLField(max_length=500, blank=True)
    budget = models.PositiveIntegerField(null=True, blank=True)
    quote_amount = models.PositiveIntegerField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True, help_text="When the customer needs it")
    next_follow_up = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default="new")
    lost_reason = models.CharField(max_length=160, blank=True)
    order = models.OneToOneField(Order, on_delete=models.SET_NULL, null=True, blank=True, related_name="won_lead")
    created_by = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name}: {self.requirement[:40]}"


class LeadEvent(models.Model):
    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="events")
    message = models.CharField(max_length=255)
    actor = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
