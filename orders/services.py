"""Order rules live here so the storefront API, admin panel and webhooks share them."""
import hashlib
import hmac
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import F
from rest_framework.exceptions import APIException, ValidationError

from catalog.models import Product
from core import emails
from core.models import StoreSettings

from .models import Coupon, Lead, LeadEvent, Order, OrderEvent, OrderItem, OrderPayment, check_coupon

log = logging.getLogger(__name__)
REQUIRED_ADDRESS = ["name", "phone", "line1", "city", "state", "pincode"]


class PaymentsNotConfigured(APIException):
    status_code = 503
    default_detail = "Online payments are not set up yet. Please choose cash on delivery."


def razorpay_client():
    if not (settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET):
        raise PaymentsNotConfigured()
    import razorpay

    return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))


def log_event(order, message, actor="System"):
    OrderEvent.objects.create(order=order, message=message, actor=actor)


@transaction.atomic
def place_order(*, user, data):
    items = data.get("items") or []
    addr = data.get("shipping_address") or {}
    method = data.get("payment_method")
    email = (user.email if user else str(data.get("email") or "").strip().lower())
    store = StoreSettings.load()

    if not items:
        raise ValidationError({"detail": "Your cart is empty."})
    if any(not str(addr.get(k, "")).strip() for k in REQUIRED_ADDRESS):
        raise ValidationError({"detail": "Please fill in the full shipping address."})
    if not email:
        raise ValidationError({"detail": "Email is required."})
    if method not in ("razorpay", "cod"):
        raise ValidationError({"detail": "Choose a payment method."})
    pin = store.pincode_info(str(addr["pincode"]))
    if not pin["serviceable"]:
        raise ValidationError({"detail": f"Sorry, we don't deliver to {addr['pincode']} yet."})

    # Lock the product rows so two shoppers can't buy the last candle twice
    wanted = {}
    for line in items:
        pid, qty = int(line.get("product_id", 0)), int(line.get("quantity", 0))
        if qty > 0:
            wanted[pid] = wanted.get(pid, 0) + qty
    products = {p.id: p for p in Product.objects.select_for_update().filter(id__in=wanted, is_active=True)}

    lines, subtotal = [], 0
    for pid, qty in wanted.items():
        p = products.get(pid)
        if not p:
            raise ValidationError({"detail": "A product in your cart is no longer available."})
        if p.quote_only:
            raise ValidationError({"detail": f"{p.name} is made to order. Please request a quote for it."})
        if qty > p.stock:
            raise ValidationError({"detail": f"Only {p.stock} left of {p.name}." if p.stock else f"{p.name} is sold out."})
        lines.append((p, qty))
        subtotal += p.price * qty

    coupon, result = (None, {"valid": False, "discount": 0})
    if data.get("coupon_code"):
        coupon, result = check_coupon(data["coupon_code"], subtotal)
    discount = result["discount"] if result["valid"] else 0
    shipping = store.shipping_for(subtotal)
    total = subtotal - discount + shipping

    if method == "cod" and (not pin["cod_available"] or total > store.cod_max_order):
        raise ValidationError({"detail": "Cash on delivery isn't available for this order. Please pay online."})

    order = Order.objects.create(
        user=user, email=email, subtotal=subtotal, discount=discount,
        coupon=coupon if result["valid"] else None, coupon_code=result.get("code") if result["valid"] else None,
        shipping=shipping, total=total,
        shipping_address={k: str(addr.get(k, "")).strip() for k in REQUIRED_ADDRESS + ["line2"]},
        gift_note=str(data.get("gift_note") or "")[:500], payment_method=method,
        status="processing" if method == "cod" else "pending",
    )
    OrderItem.objects.bulk_create([
        OrderItem(order=order, product=p, slug=p.slug, name=p.name, color=p.color, size=p.size, price=p.price, quantity=q)
        for p, q in lines
    ])
    for p, q in lines:
        Product.objects.filter(pk=p.pk).update(stock=F("stock") - q)

    log_event(order, f"Order placed ({order.get_payment_method_display()})", "Customer")

    razorpay = None
    if method == "razorpay":
        rz = razorpay_client().order.create({
            "amount": total * 100, "currency": "INR", "receipt": order.order_number,
            "notes": {"order_number": order.order_number},
        })
        order.razorpay_order_id = rz["id"]
        order.save(update_fields=["razorpay_order_id"])
        razorpay = {"order_id": rz["id"], "amount": total * 100, "currency": "INR", "key": settings.RAZORPAY_KEY_ID}
    else:
        _use_coupon(order)
        transaction.on_commit(lambda: emails.order_placed(order))

    return order, razorpay


def _use_coupon(order):
    if order.coupon_id:
        Coupon.objects.filter(pk=order.coupon_id).update(times_used=F("times_used") + 1)


def verify_signature(razorpay_order_id, payment_id, signature):
    if not settings.RAZORPAY_KEY_SECRET:
        raise PaymentsNotConfigured()
    msg = f"{razorpay_order_id}|{payment_id}".encode()
    expected = hmac.new(settings.RAZORPAY_KEY_SECRET.encode(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


@transaction.atomic
def mark_paid(order, payment_id, actor="Customer"):
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.payment_status == "paid":
        return order
    if order.balance:
        OrderPayment.objects.create(order=order, amount=order.balance, method="razorpay", note=payment_id or "", actor=actor)
    order.amount_paid = order.total
    order.payment_status = "paid"
    order.razorpay_payment_id = payment_id or order.razorpay_payment_id
    if order.status == "pending":
        order.status = "processing"
    order.save(update_fields=["amount_paid", "payment_status", "razorpay_payment_id", "status", "updated_at"])
    _use_coupon(order)
    log_event(order, f"Payment received ({payment_id})", actor)
    transaction.on_commit(lambda: emails.order_placed(order))
    return order


@transaction.atomic
def release_stock(order):
    """Put stock back when an order is cancelled. Safe to call twice."""
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.stock_released:
        return order
    for item in order.items.exclude(product=None):
        Product.objects.filter(pk=item.product_id).update(stock=F("stock") + item.quantity)
    order.stock_released = True
    order.save(update_fields=["stock_released"])
    return order


def change_status(order, new_status, actor):
    old = order.status
    if new_status == old:
        return order
    if old == "cancelled":
        raise ValidationError({"detail": "A cancelled order can't be reopened. Ask the customer to order again."})
    order.status = new_status
    fields = ["status", "updated_at"]
    if new_status in ("shipped", "delivered") and order.production_status and order.production_status != "ready":
        order.production_status = "ready"
        fields.append("production_status")
    order.save(update_fields=fields)
    if new_status == "cancelled":
        release_stock(order)
        if order.payment_status == "pending":
            Order.objects.filter(pk=order.pk).update(payment_status="failed")
            order.payment_status = "failed"
    log_event(order, f"Status changed from {old} to {new_status}", actor)
    transaction.on_commit(lambda: emails.order_status_changed(order))
    return order



def payment_label(order):
    """Plain words for emails: how this order is paid."""
    if order.payment_status == "paid":
        return "Paid online" if order.payment_method == "razorpay" else "Paid"
    if order.payment_status == "partial":
        return f"₹{order.amount_paid:,} paid, ₹{order.balance:,} due"
    return {"cod": "Cash on delivery", "razorpay": "Online payment pending"}.get(order.payment_method, "Pay later")


def _sync_payment_status(order):
    if order.amount_paid >= order.total and order.total > 0:
        order.payment_status = "paid"
    elif order.amount_paid > 0:
        order.payment_status = "partial"
    elif order.payment_status in ("paid", "partial"):
        order.payment_status = "pending"


@transaction.atomic
def record_payment(order, *, amount, method, note="", actor="System", event=None):
    """Money received for an order (advance, balance, COD cash). Keeps amount_paid and payment_status right."""
    order = Order.objects.select_for_update().get(pk=order.pk)
    amount = _whole(amount, "amount", 0)
    if amount <= 0:
        raise ValidationError({"amount": ["Enter the amount received."]})
    if order.status == "cancelled":
        raise ValidationError({"detail": "This order is cancelled. Payments can't be added to it."})
    if order.payment_status == "refunded":
        raise ValidationError({"detail": "This order was refunded."})
    if amount > order.balance:
        raise ValidationError({"amount": [f"Only ₹{order.balance:,} is due on this order." if order.balance else "This order is already fully paid."]})
    if method not in dict(OrderPayment.METHODS):
        raise ValidationError({"method": ["Choose how the money was received."]})
    was = order.payment_status
    OrderPayment.objects.create(order=order, amount=amount, method=method, note=str(note or "")[:160], actor=actor)
    order.amount_paid += amount
    _sync_payment_status(order)
    if order.payment_method == "razorpay" and order.status == "pending" and order.payment_status == "paid":
        order.status = "processing"
    order.save(update_fields=["amount_paid", "payment_status", "status", "updated_at"])
    if was == "pending" and order.payment_method == "razorpay" and order.payment_status == "paid":
        _use_coupon(order)
    label = dict(OrderPayment.METHODS)[method]
    log_event(order, event or (f"₹{amount:,} received ({label})" + (f": {note}" if note else "")
                               + (f". ₹{order.balance:,} still due" if order.balance else ". Fully paid")), actor)
    return order


def log_lead(lead, message, actor="System"):
    LeadEvent.objects.create(lead=lead, message=message[:255], actor=actor)


MANUAL_STATUSES = ("processing", "shipped", "delivered")
MANUAL_METHODS = ("offline", "cod")


def _whole(value, field, default=None):
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValidationError({field: ["Enter a whole number."]})
    if n < 0:
        raise ValidationError({field: ["Can't be negative."]})
    return n


def _date(value, field):
    if value in (None, ""):
        return None
    from datetime import date

    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise ValidationError({field: ["Enter a valid date."]})


@transaction.atomic
def create_manual_order(*, data, actor):
    """An order the shop staff types in themselves (phone, WhatsApp, Instagram, walk-in, a won lead).

    Only reachable from the admin panel. Lines can be catalogue products (stock goes down) or
    custom made-to-order items (no stock). Staff set prices, discount, shipping and any advance received.
    """
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.core.validators import URLValidator, validate_email

    from accounts.models import User
    from catalog.models import Section

    items = data.get("items") or []
    addr = data.get("shipping_address") or {}
    email = str(data.get("email") or "").strip().lower()
    method = data.get("payment_method") or "offline"
    status = data.get("status") or "processing"
    source = data.get("source") or "other"
    production = data.get("production_status") or ""
    due_date = _date(data.get("due_date"), "due_date")
    advance = data.get("advance") or {}

    if not str(addr.get("name", "")).strip() or not str(addr.get("phone", "")).strip():
        raise ValidationError({"detail": "Customer name and phone are required."})
    if method not in MANUAL_METHODS:
        raise ValidationError({"payment_method": ["Choose cash on delivery or offline payment."]})
    if status not in MANUAL_STATUSES:
        raise ValidationError({"status": ["Choose to ship, shipped or delivered."]})
    if source not in dict(Order.SOURCES):
        raise ValidationError({"source": ["Choose where the order came from."]})
    if production and production not in dict(Order.PRODUCTION):
        raise ValidationError({"production_status": ["Unknown production step."]})
    if email:
        try:
            validate_email(email)
        except DjangoValidationError:
            raise ValidationError({"email": ["Enter a valid email or leave it empty."]})

    lead = None
    if data.get("lead_id"):
        lead = Lead.objects.select_for_update().filter(pk=_whole(data["lead_id"], "lead_id", 0)).first()
        if not lead:
            raise ValidationError({"detail": "That lead no longer exists."})
        if lead.order_id:
            raise ValidationError({"detail": f"This lead is already converted to order {lead.order.order_number}."})

    # Split catalogue lines and custom lines
    wanted, custom = {}, []
    sections = {}
    for line in items:
        qty = _whole(line.get("quantity"), "items", 0)
        if qty <= 0:
            continue
        price = _whole(line.get("price"), "items")
        if line.get("custom"):
            name = str(line.get("name") or "").strip()[:120]
            if not name:
                raise ValidationError({"items": ["Give the custom item a name."]})
            if price is None:
                raise ValidationError({"items": [f"Enter a price for {name}."]})
            ref = str(line.get("reference_url") or "").strip()
            if ref:
                try:
                    URLValidator()(ref)
                except DjangoValidationError:
                    raise ValidationError({"items": [f"The photo link for {name} isn't a valid link."]})
            sid = _whole(line.get("section_id"), "items")
            if sid and sid not in sections:
                sections[sid] = Section.objects.filter(pk=sid).first()
            custom.append({"name": name, "details": str(line.get("details") or "").strip()[:2000], "reference_url": ref[:500],
                           "section": sections.get(sid) if sid else None, "price": price, "qty": qty})
        else:
            pid = _whole(line.get("product_id"), "items", 0)
            entry = wanted.setdefault(pid, {"qty": 0, "price": None})
            entry["qty"] += qty
            if price is not None:
                entry["price"] = price
    if not wanted and not custom:
        raise ValidationError({"detail": "Add at least one product or custom item."})

    products = {p.id: p for p in Product.objects.select_for_update().filter(id__in=wanted)}
    lines, subtotal = [], 0
    for pid, w in wanted.items():
        p = products.get(pid)
        if not p:
            raise ValidationError({"detail": "One of the products no longer exists."})
        if w["qty"] > p.stock:
            raise ValidationError({"detail": f"Only {p.stock} left of {p.name}." if p.stock else f"{p.name} is out of stock."})
        price = p.price if w["price"] is None else w["price"]
        lines.append((p, w["qty"], price))
        subtotal += price * w["qty"]
    subtotal += sum(c["price"] * c["qty"] for c in custom)

    store = StoreSettings.load()
    discount = min(_whole(data.get("discount"), "discount", 0), subtotal)
    shipping = _whole(data.get("shipping"), "shipping")
    if shipping is None:
        shipping = store.shipping_for(subtotal)
    total = subtotal - discount + shipping

    advance_amount = _whole(advance.get("amount"), "advance", 0)
    if advance_amount > total:
        raise ValidationError({"advance": [f"Advance can't be more than the order total (₹{total:,})."]})
    if custom and not production:
        production = "designing"
    if not custom:
        production = ""

    order = Order.objects.create(
        user=User.objects.filter(email__iexact=email).first() if email else None,
        email=email, subtotal=subtotal, discount=discount, shipping=shipping, total=total,
        shipping_address={k: str(addr.get(k, "")).strip() for k in REQUIRED_ADDRESS + ["line2"]},
        gift_note=str(data.get("gift_note") or "")[:500],
        admin_note=str(data.get("admin_note") or ""),
        payment_method=method, payment_status="pending", status=status, source=source,
        production_status=production, due_date=due_date, lead=lead,
    )
    OrderItem.objects.bulk_create([
        OrderItem(order=order, product=p, slug=p.slug, name=p.name, color=p.color, size=p.size, price=price, quantity=q,
                  section_id=p.section_id)
        for p, q, price in lines
    ] + [
        OrderItem(order=order, product=None, slug="", name=c["name"], size="Custom", price=c["price"], quantity=c["qty"],
                  is_custom=True, details=c["details"], reference_url=c["reference_url"], section=c["section"])
        for c in custom
    ])
    for p, q, _ in lines:
        Product.objects.filter(pk=p.pk).update(stock=F("stock") - q)

    log_event(order, f"Order added manually ({dict(Order.SOURCES)[source]})" + (f" from lead #{lead.pk}" if lead else ""), actor)
    if advance_amount:
        order = record_payment(order, amount=advance_amount, method=advance.get("method") or "cash",
                               note=advance.get("note") or "", actor=actor,
                               event=f"Advance ₹{advance_amount:,} received ({dict(OrderPayment.METHODS).get(advance.get('method') or 'cash', 'Other')})")

    if lead:
        lead.status, lead.order = "won", order
        lead.save(update_fields=["status", "order", "updated_at"])
        log_lead(lead, f"Converted to order {order.order_number} (₹{total:,})", actor)

    if data.get("notify_customer") and email:
        transaction.on_commit(lambda: emails.order_placed(order))
    return order
