from decimal import Decimal
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone


class DiningTable(models.Model):
    STATUS_CHOICES = [
        ("AVAILABLE", "Free"),
        ("ORDERING", "Ordering"),
        ("PREPARING", "Preparing Food"),
        ("EATING", "Eating"),
        ("BILL", "Bill Requested"),
        ("HELP", "Needs Assistance"),
    ]

    number = models.PositiveIntegerField(unique=True)
    slug = models.SlugField(unique=True, help_text="e.g., t1, t5")
    capacity = models.PositiveIntegerField(default=4)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="AVAILABLE")
    wifi_ssid = models.CharField(max_length=60, default="Zaika_Guest_5G")
    wifi_password = models.CharField(max_length=60, default="spice2026")

    class Meta:
        ordering = ["number"]

    def __str__(self):
        return f"Table {self.number} ({self.get_status_display()})"


class MenuItem(models.Model):
    STATION_CHOICES = [
        ("TANDOOR", "Tandoor"),
        ("CURRY", "Curry Kitchen"),
        ("DRINKS", "Bar & Drinks"),
    ]
    CATEGORY_CHOICES = [
        ("STARTERS", "Starters"),
        ("MAINS", "Main Course"),
        ("BREADS", "Breads & Rice"),
        ("BEVERAGES", "Beverages"),
        ("DESSERTS", "Desserts"),
    ]

    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=8, decimal_places=2)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="MAINS")
    station = models.CharField(max_length=15, choices=STATION_CHOICES, default="CURRY")
    is_veg = models.BooleanField(default=True)
    prep_time_mins = models.PositiveIntegerField(default=15)
    allergens = models.CharField(max_length=120, blank=True, help_text="e.g., Dairy, Nuts, Gluten")
    image_url = models.URLField(blank=True)
    customizations = models.JSONField(
        default=list,
        blank=True,
        help_text='Optional add-ons/portions, e.g. [{"name": "Extra Cheese", "price": 40}]',
    )
    is_available = models.BooleanField(default=True)
    is_featured = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.name} (₹{self.price})"


class Order(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Received"),
        ("PREPARING", "Preparing"),
        ("READY", "Ready to Serve"),
        ("SERVED", "Served"),
        ("PAYMENT_PENDING", "Awaiting Payment Verification"),
        ("PAID", "Paid"),
    ]

    table = models.ForeignKey(DiningTable, on_delete=models.CASCADE, related_name="orders")
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="PENDING")
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tip_amount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    split_count = models.PositiveIntegerField(default=1)
    payment_method = models.CharField(max_length=20, blank=True, help_text="UPI, CARD, CASH")
    bill_approved = models.BooleanField(
        default=False,
        help_text="Manager must open/approve the bill before customer payment unlocks",
    )
    created_at = models.DateTimeField(default=timezone.now)
    estimated_mins = models.PositiveIntegerField(null=True, blank=True)
    prep_started_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Order #{self.id} - Table {self.table.number}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    menu_item = models.ForeignKey(MenuItem, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField(default=1)
    spice_level = models.CharField(max_length=20, default="Medium")
    portion = models.CharField(max_length=20, default="Regular")
    selected_customizations = models.JSONField(default=list, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    extra_charge = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0,
        help_text="Optional price set by Manager for custom guest request",
    )
    station_done = models.BooleanField(default=False)

    def subtotal(self):
        addon_total = sum(
            Decimal(str(opt.get("price", 0)))
            for opt in (self.selected_customizations or [])
            if isinstance(opt, dict)
        )
        return (self.menu_item.price + addon_total + (self.extra_charge or Decimal("0.00"))) * self.quantity

    def __str__(self):
        return f"{self.quantity}x {self.menu_item.name}"


class ServiceAlert(models.Model):
    ALERT_TYPES = [
        ("WATER", "Water Refill"),
        ("NAPKINS", "Napkins / Cutlery"),
        ("WAITER", "Call Waiter"),
        ("BILL", "Request Bill"),
    ]

    table = models.ForeignKey(DiningTable, on_delete=models.CASCADE, related_name="alerts")
    alert_type = models.CharField(max_length=15, choices=ALERT_TYPES)
    is_resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Table {self.table.number}: {self.get_alert_type_display()}"


class WaitlistEntry(models.Model):
    STATUS_CHOICES = [
        ("WAITING", "Waiting"),
        ("SEATED", "Seated"),
        ("CANCELLED", "Cancelled"),
    ]

    guest_name = models.CharField(max_length=100)
    phone = models.CharField(max_length=20, blank=True)
    party_size = models.PositiveIntegerField(default=4)
    is_priority = models.BooleanField(default=False)
    notes = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="WAITING")
    assigned_table = models.ForeignKey(
        DiningTable, on_delete=models.SET_NULL, null=True, blank=True, related_name="waitlist_entries"
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.guest_name} ({self.party_size} pax)"


class BillRecord(models.Model):
    order_id = models.PositiveIntegerField(unique=True)
    table_no = models.CharField(max_length=20, db_index=True)
    items_summary = models.TextField()
    subtotal_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tip_amount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    total_bill = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    payment_method = models.CharField(max_length=30, default="UPI")
    split_count = models.PositiveIntegerField(default=1)
    bill_date = models.DateField(db_index=True)
    bill_time = models.TimeField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "bill_records"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Bill #{self.order_id} • Table {self.table_no} • ₹{self.total_bill} ({self.bill_date})"


@receiver(post_save, sender=Order)
def archive_paid_bill_record(sender, instance, **kwargs):
    if instance.status != "PAID":
        return

    items_list = []
    for item in instance.items.select_related("menu_item").all():
        label = f"{item.quantity}x {item.menu_item.name}"
        if item.notes:
            label += f" ({item.notes})"
        items_list.append(label)

    items_summary = ", ".join(items_list) if items_list else f"Order #{instance.id}"
    subtotal = instance.total_amount or Decimal("0.00")
    tip = instance.tip_amount or Decimal("0.00")
    total_bill = subtotal + tip
    now_local = timezone.localtime(timezone.now())

    BillRecord.objects.get_or_create(
        order_id=instance.id,
        defaults={
            "table_no": str(instance.table.number),
            "items_summary": items_summary,
            "subtotal_amount": subtotal,
            "tip_amount": tip,
            "total_bill": total_bill,
            "payment_method": instance.payment_method or "UPI",
            "split_count": instance.split_count or 1,
            "bill_date": now_local.date(),
            "bill_time": now_local.time().replace(microsecond=0),
        },
    )