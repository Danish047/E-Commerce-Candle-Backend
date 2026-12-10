from django.db import migrations


def forwards(apps, schema_editor):
    Order = apps.get_model("orders", "Order")
    OrderItem = apps.get_model("orders", "OrderItem")
    OrderPayment = apps.get_model("orders", "OrderPayment")
    OrderEvent = apps.get_model("orders", "OrderEvent")

    # Orders that were already paid: remember the full amount as received
    for o in Order.objects.filter(payment_status__in=["paid", "refunded"], amount_paid=0):
        o.amount_paid = o.total
        o.save(update_fields=["amount_paid"])
        OrderPayment.objects.create(
            order=o, amount=o.total, method="razorpay" if o.payment_method == "razorpay" else "cash",
            note="Recorded before payment tracking", actor="System",
        )
    # Every line remembers which business it belongs to (Candles, 3D Printing, ...)
    for item in OrderItem.objects.filter(section__isnull=True, product__isnull=False).select_related("product"):
        if item.product.section_id:
            item.section_id = item.product.section_id
            item.save(update_fields=["section"])
    # Orders typed in by staff before this change
    manual = OrderEvent.objects.filter(message__startswith="Order added manually").values_list("order_id", flat=True)
    Order.objects.filter(pk__in=list(manual), source="website").update(source="other")


class Migration(migrations.Migration):
    dependencies = [("orders", "0003_custom_orders_payments_leads")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
