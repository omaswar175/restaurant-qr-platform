from django.contrib import admin
from .models import DiningTable, MenuItem, Order, OrderItem, ServiceAlert


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0


@admin.register(DiningTable)
class DiningTableAdmin(admin.ModelAdmin):
    list_display = ("number", "slug", "capacity", "status")
    list_editable = ("status",)


@admin.register(MenuItem)
class MenuItemAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "station", "price", "is_veg", "prep_time_mins", "is_available")
    list_filter = ("category", "station", "is_veg", "is_available")
    list_editable = ("price", "is_available")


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