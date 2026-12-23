from decimal import Decimal
from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone


class Restaurant(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True, help_text="URL slug, e.g., brew-house, roast-pune")
    upi_id = models.CharField(max_length=100, default="cafe@upi")
    gst_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("5.00"))
    enforce_geofence = models.BooleanField(default=False)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    geofence_radius_meters = models.PositiveIntegerField(default=120)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} (/{self.slug}/)"


class RestaurantStaff(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="restaurant_roles")
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="staff_members")
    is_manager = models.BooleanField(default=False, help_text="Can access Manager Dashboard, billing & menu editor")

    class Meta:
        unique_together = ("user", "restaurant")
        verbose_name_plural = "Cafe Staff"

    def __str__(self):
        role = "Manager" if self.is_manager else "Barista / Staff"
        return f"{self.user.username} -> {self.restaurant.name} ({role})"


class DiningTable(models.Model):
    STATUS_CHOICES = [
        ("AVAILABLE", "Free"),
        ("ORDERING", "Ordering"),
        ("PREPARING", "Preparing Order"),
        ("EATING", "Dining / Sipping"),
        ("BILL", "Bill Requested"),
        ("HELP", "Needs Assistance"),
    ]

    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name="tables", null=True, blank=True
    )
    number = models.PositiveIntegerField()
    slug = models.SlugField(help_text="e.g., t1, t5")
    capacity = models.PositiveIntegerField(default=2)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="AVAILABLE")
    wifi_ssid = models.CharField(max_length=60, default="Cafe_WiFi_5G")
    wifi_password = models.CharField(max_length=60, default="welcome2026")

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "number"], name="unique_table_number_per_restro"),
            models.UniqueConstraint(fields=["restaurant", "slug"], name="unique_table_slug_per_restro"),
        ]

    def __str__(self):
        prefix = self.restaurant.slug if self.restaurant else "unassigned"
        return f"[{prefix}] Table {self.number} ({self.get_status_display()})"


class MenuItem(models.Model):
    STATION_CHOICES = [
        ("BARISTA", "Espresso & Hot Bar"),
        ("COLD_BAR", "Cold Bar & Shakes"),
        ("OVEN", "Bakery & Oven"),
    ]
    CATEGORY_CHOICES = [
        ("ESPRESSO", "Espresso & Coffee"),
        ("COLD_BREW", "Cold Brew & Iced"),
        ("TEA_MATCHA", "Tea & Matcha"),
        ("BAKERY", "Bakery & Savories"),
        ("PASTRIES", "Pastries & Desserts"),
        ("COMBOS", "Cafe Combos"),
    ]

    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name="menu_items", null=True, blank=True
    )
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=8, decimal_places=2)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="ESPRESSO")
    station = models.CharField(max_length=15, choices=STATION_CHOICES, default="BARISTA")
    is_veg = models.BooleanField(default=True)
    prep_time_mins = models.PositiveIntegerField(default=8)
    allergens = models.CharField(max_length=120, blank=True, help_text="e.g., Dairy, Nuts, Gluten, Soy")
    image_url = models.URLField(blank=True)
    customizations = models.JSONField(
        default=list,
        blank=True,
        help_text='Optional add-ons/swaps, e.g. [{"name": "Oat Milk", "price": 50}, {"name": "Extra Shot", "price": 40}]',
    )
    upsell_items = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        help_text="Suggested add-on/pairing items shown in cart",
    )
    is_available = models.BooleanField(default=True)
    is_featured = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=["restaurant", "is_available", "category"]),
        ]

    def __str__(self):
        prefix = self.restaurant.slug if self.restaurant else "unassigned"
        return f"[{prefix}] {self.name} (₹{self.price})"


class PromoCombo(models.Model):
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="promo_combos")
    title = models.CharField(max_length=120)
    description = models.CharField(max_length=240, blank=True)
    items = models.ManyToManyField(MenuItem, related_name="promo_combos")
    combo_price = models.DecimalField(max_digits=8, decimal_places=2)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-id"]

    def regular_total(self):
        return sum((it.price for it in self.items.all()), Decimal("0.00"))

    def savings_amount(self):
        diff = self.regular_total() - (self.combo_price or Decimal("0.00"))
        return diff if diff > Decimal("0.00") else Decimal("0.00")

    def __str__(self):
        return f"[{self.restaurant.slug}] {self.title} — ₹{self.combo_price}"


class LoyaltyMember(models.Model):
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="loyalty_members")
    phone = models.CharField(max_length=20)
    guest_name = models.CharField(max_length=100, blank=True)
    points_balance = models.PositiveIntegerField(default=0)
    total_points_earned = models.PositiveIntegerField(default=0)
    visit_count = models.PositiveIntegerField(default=0)
    total_spent = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "phone"], name="unique_loyalty_member_per_restro"),
        ]
        ordering = ["-points_balance", "-visit_count"]

    def __str__(self):
        return f"[{self.restaurant.slug}] {self.phone} ({self.points_balance} pts)"


class Order(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Received"),
        ("PREPARING", "Brewing / Preparing"),
        ("READY", "Ready for Pickup / Serve"),
        ("SERVED", "Served"),
        ("PAYMENT_PENDING", "Awaiting Payment Verification"),
        ("PAID", "Paid"),
    ]

    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name="orders", null=True, blank=True
    )
    table = models.ForeignKey(DiningTable, on_delete=models.CASCADE, related_name="orders")
    token_number = models.PositiveIntegerField(
        default=1,
        help_text="Daily per-cafe sequential order/token number (#1, #2, #3...)",
    )
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="PENDING")
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
    loyalty_phone = models.CharField(max_length=20, blank=True)
    loyalty_points_redeemed = models.PositiveIntegerField(default=0)
    tip_amount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    split_count = models.PositiveIntegerField(default=1)
    payment_method = models.CharField(max_length=20, blank=True, help_text="UPI, CARD, CASH, RAZORPAY")
    bill_approved = models.BooleanField(
        default=False,
        help_text="Manager must open/approve the bill before customer payment unlocks",
    )
    created_at = models.DateTimeField(default=timezone.now)
    settled_at = models.DateTimeField(null=True, blank=True)
    estimated_mins = models.PositiveIntegerField(null=True, blank=True)
    prep_started_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["restaurant", "status", "-created_at"]),
            models.Index(fields=["restaurant", "table", "status"]),
            models.Index(fields=["restaurant", "created_at", "-token_number"]),
        ]

    def save(self, *args, **kwargs):
        if not self.pk:
            restro = self.restaurant or (self.table.restaurant if self.table_id else None)
            if restro:
                with transaction.atomic():
                    Restaurant.objects.select_for_update().filter(pk=restro.pk).exists()
                    self.restaurant = restro
                    today_local = timezone.localdate(self.created_at or timezone.now())
                    last_token = (
                        Order.objects.filter(restaurant=restro, created_at__date=today_local)
                        .order_by("-token_number")
                        .values_list("token_number", flat=True)
                        .first()
                    ) or 0
                    self.token_number = last_token + 1
                    super().save(*args, **kwargs)
                return
        super().save(*args, **kwargs)

    def __str__(self):
        prefix = self.restaurant.slug if self.restaurant else "unassigned"
        return f"[{prefix}] Order #{self.token_number} - Table {self.table.number}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    menu_item = models.ForeignKey(MenuItem, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField(default=1)
    spice_level = models.CharField(max_length=20, default="Regular")
    portion = models.CharField(max_length=20, default="Regular")
    selected_customizations = models.JSONField(default=list, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    is_upsell = models.BooleanField(default=False)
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


class CustomerFeedback(models.Model):
    ISSUE_CHOICES = [
        ("NONE", "No Issues — Great Experience"),
        ("SERVICE_SPEED", "Slow Service"),
        ("FOOD_TASTE", "Coffee / Food Quality"),
        ("SPICE_LEVEL", "Sweetness / Temp"),
        ("PORTION_SIZE", "Portion Size"),
    ]

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="feedback_entries")
    table = models.ForeignKey(DiningTable, on_delete=models.SET_NULL, null=True, blank=True)
    rating = models.PositiveSmallIntegerField(default=5)
    issue_tag = models.CharField(max_length=20, choices=ISSUE_CHOICES, default="NONE")
    comment = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"[{self.restaurant.slug}] {self.rating}★ ({self.get_issue_tag_display()})"


class ServiceAlert(models.Model):
    ALERT_TYPES = [
        ("WATER", "Water Refill"),
        ("NAPKINS", "Napkins / Stirrers"),
        ("WAITER", "Call Barista / Staff"),
        ("BILL", "Request Bill"),
    ]

    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name="alerts", null=True, blank=True
    )
    table = models.ForeignKey(DiningTable, on_delete=models.CASCADE, related_name="alerts")
    alert_type = models.CharField(max_length=15, choices=ALERT_TYPES)
    is_resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["restaurant", "is_resolved", "-created_at"]),
        ]

    def __str__(self):
        prefix = self.restaurant.slug if self.restaurant else "unassigned"
        return f"[{prefix}] Table {self.table.number}: {self.get_alert_type_display()}"


class WaitlistEntry(models.Model):
    STATUS_CHOICES = [
        ("WAITING", "Waiting"),
        ("SEATED", "Seated"),
        ("CANCELLED", "Cancelled"),
    ]

    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name="waitlist_entries", null=True, blank=True
    )
    guest_name = models.CharField(max_length=100)
    phone = models.CharField(max_length=20, blank=True)
    party_size = models.PositiveIntegerField(default=2)
    is_priority = models.BooleanField(default=False)
    notes = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="WAITING")
    assigned_table = models.ForeignKey(
        DiningTable, on_delete=models.SET_NULL, null=True, blank=True, related_name="waitlist_entries"
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["restaurant", "status", "created_at"]),
        ]

    def __str__(self):
        prefix = self.restaurant.slug if self.restaurant else "unassigned"
        return f"[{prefix}] {self.guest_name} ({self.party_size} pax)"


class BillRecord(models.Model):
    restaurant = models.ForeignKey(
        Restaurant, on_delete=models.CASCADE, related_name="bill_records", null=True, blank=True
    )
    order_id = models.PositiveIntegerField(unique=True)
    token_number = models.PositiveIntegerField(default=1)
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
        indexes = [
            models.Index(fields=["restaurant", "bill_date"]),
        ]

    def __str__(self):
        prefix = self.restaurant.slug if self.restaurant else "unassigned"
        return f"[{prefix}] Bill #{self.token_number} • Table {self.table_no} • ₹{self.total_bill}"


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

    items_summary = ", ".join(items_list) if items_list else f"Order #{instance.token_number}"
    subtotal = max(Decimal("0.00"), (instance.total_amount or Decimal("0.00")) - (instance.discount_amount or Decimal("0.00")))
    tip = instance.tip_amount or Decimal("0.00")
    total_bill = subtotal + tip
    now_local = timezone.localtime(timezone.now())

    BillRecord.objects.get_or_create(
        order_id=instance.id,
        defaults={
            "restaurant": instance.restaurant or instance.table.restaurant,
            "token_number": instance.token_number,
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