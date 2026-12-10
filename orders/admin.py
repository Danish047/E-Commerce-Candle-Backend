from django.contrib import admin

from .models import Coupon, Lead, LeadEvent, Order, OrderEvent, OrderItem, OrderPayment


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ["product", "name", "size", "price", "quantity"]
    exclude = ["slug", "color"]


class OrderEventInline(admin.TabularInline):
    model = OrderEvent
    extra = 0
    readonly_fields = ["message", "actor", "created_at"]


class OrderPaymentInline(admin.TabularInline):
    model = OrderPayment
    extra = 0
    readonly_fields = ["amount", "method", "note", "actor", "created_at"]


class LeadEventInline(admin.TabularInline):
    model = LeadEvent
    extra = 0
    readonly_fields = ["message", "actor", "created_at"]


@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ["name", "phone", "source", "status", "quote_amount", "next_follow_up", "created_at"]
    list_filter = ["status", "source", "section"]
    search_fields = ["name", "phone", "email", "requirement"]
    readonly_fields = ["order"]
    inlines = [LeadEventInline]


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ["order_number", "email", "total", "payment_method", "payment_status", "status", "created_at"]
    list_filter = ["status", "payment_status", "payment_method"]
    search_fields = ["order_number", "email", "razorpay_payment_id"]
    readonly_fields = ["order_number", "subtotal", "discount", "shipping", "total", "amount_paid", "razorpay_order_id",
                       "razorpay_payment_id"]
    inlines = [OrderItemInline, OrderPaymentInline, OrderEventInline]


@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    list_display = ["code", "type", "value", "min_order", "is_active", "times_used", "usage_limit", "expires_at"]
    list_editable = ["is_active"]
