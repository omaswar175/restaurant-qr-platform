from django.contrib import admin
from django.urls import path
from dining import views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("kds/", views.kitchen_display, name="kds"),
    path("staff/floor/", views.staff_floor_map, name="floor_map"),
    path("staff/qr-codes/", views.qr_print_sheet, name="qr_print_sheet"),
    path("t/<slug:table_slug>/", views.customer_menu, name="customer_menu"),
    path("t/<slug:table_slug>/checkout/", views.customer_checkout, name="customer_checkout"),

    # JSON APIs
    path("api/t/<slug:table_slug>/order/", views.api_place_order, name="api_place_order"),
    path("api/t/<slug:table_slug>/alert/", views.api_call_waiter, name="api_call_waiter"),
    path("api/t/<slug:table_slug>/pay/", views.api_complete_payment, name="api_complete_payment"),
    path("api/order/<int:order_id>/status/", views.api_update_order_status, name="api_update_order_status"),
    path("api/alert/<int:alert_id>/resolve/", views.api_resolve_alert, name="api_resolve_alert"),
]