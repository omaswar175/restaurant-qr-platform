from django.contrib import admin
from .models import (
    BillRecord,
    DiningTable,
    MenuItem,
    Order,
    OrderItem,
    ServiceAlert,
    WaitlistEntry,
)


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    fields = ("menu_item", "quantity", "spice_level", "portion", "selected_customizations", "notes", "station_done")


@admin.register(DiningTable)
class DiningTableAdmin(admin.ModelAdmin):
    list_display = ("number", "slug", "capacity", "status")
    list_editable = ("status",)


@admin.register(MenuItem)
class MenuItemAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "station", "price", "is_veg", "prep_time_mins", "is_featured", "is_available")
    list_filter = ("category", "station", "is_veg", "is_featured", "is_available")
    list_editable = ("price", "is_featured", "is_available")
    search_fields = ("name", "description", "allergens")
    fields = (
        "name",
        "description",
        "price",
        "category",
        "station",
        "is_veg",
        "prep_time_mins",
        "allergens",
        "image_url",
        "customizations",
        "is_featured",
        "is_available",
    )


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("id", "table", "status", "total_amount", "payment_method", "created_at")
    list_filter = ("status", "payment_method")
    inlines = [OrderItemInline]


@admin.register(ServiceAlert)
class ServiceAlertAdmin(admin.ModelAdmin):
    list_display = ("table", "alert_type", "is_resolved", "created_at")
    list_filter = ("is_resolved", "alert_type")
    list_editable = ("is_resolved",)


@admin.register(WaitlistEntry)
class WaitlistEntryAdmin(admin.ModelAdmin):
    list_display = ("guest_name", "party_size", "phone", "status", "assigned_table", "created_at")
    list_filter = ("status",)
    list_editable = ("status",)


@admin.register(BillRecord)
class BillRecordAdmin(admin.ModelAdmin):
    list_display = ("order_id", "table_no", "total_bill", "payment_method", "bill_date", "bill_time")
    list_filter = ("bill_date", "payment_method", "table_no")
    search_fields = ("order_id", "table_no", "items_summary")
    readonly_fields = ("created_at",)