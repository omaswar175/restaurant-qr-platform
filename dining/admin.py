from django.contrib import admin
from .models import (
    BillRecord,
    DiningTable,
    MenuItem,
    Order,
    OrderItem,
    Restaurant,
    RestaurantStaff,
    ServiceAlert,
    WaitlistEntry,
)


class RestaurantStaffInline(admin.TabularInline):
    model = RestaurantStaff
    extra = 1


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    fields = ("menu_item", "quantity", "spice_level", "portion", "selected_customizations", "notes", "extra_charge", "station_done")


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "upi_id", "gst_percent", "enforce_geofence", "is_active", "created_at")
    list_editable = ("is_active",)
    prepopulated_fields = {"slug": ("name",)}
    search_fields = ("name", "slug", "upi_id")
    inlines = [RestaurantStaffInline]


@admin.register(RestaurantStaff)
class RestaurantStaffAdmin(admin.ModelAdmin):
    list_display = ("user", "restaurant", "is_manager")
    list_filter = ("restaurant", "is_manager")
    list_editable = ("is_manager",)
    search_fields = ("user__username", "restaurant__name")


@admin.register(DiningTable)
class DiningTableAdmin(admin.ModelAdmin):
    list_display = ("restaurant", "number", "slug", "capacity", "status")
    list_filter = ("restaurant", "status")
    list_editable = ("status",)
    search_fields = ("restaurant__name", "slug")


@admin.register(MenuItem)
class MenuItemAdmin(admin.ModelAdmin):
    list_display = ("restaurant", "name", "category", "station", "price", "is_veg", "prep_time_mins", "is_featured", "is_available")
    list_filter = ("restaurant", "category", "station", "is_veg", "is_featured", "is_available")
    list_editable = ("price", "is_featured", "is_available")
    search_fields = ("restaurant__name", "name", "description", "allergens")
    fields = (
        "restaurant",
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
    list_display = ("id", "restaurant", "table", "status", "total_amount", "payment_method", "bill_approved", "created_at")
    list_filter = ("restaurant", "status", "payment_method", "bill_approved")
    inlines = [OrderItemInline]


@admin.register(ServiceAlert)
class ServiceAlertAdmin(admin.ModelAdmin):
    list_display = ("restaurant", "table", "alert_type", "is_resolved", "created_at")
    list_filter = ("restaurant", "is_resolved", "alert_type")
    list_editable = ("is_resolved",)


@admin.register(WaitlistEntry)
class WaitlistEntryAdmin(admin.ModelAdmin):
    list_display = ("restaurant", "guest_name", "party_size", "phone", "status", "assigned_table", "created_at")
    list_filter = ("restaurant", "status")
    list_editable = ("status",)


@admin.register(BillRecord)
class BillRecordAdmin(admin.ModelAdmin):
    list_display = ("order_id", "restaurant", "table_no", "total_bill", "payment_method", "bill_date", "bill_time")
    list_filter = ("restaurant", "bill_date", "payment_method", "table_no")
    search_fields = ("restaurant__name", "order_id", "table_no", "items_summary")
    readonly_fields = ("created_at",)