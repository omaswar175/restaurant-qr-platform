from django.contrib import admin
from django.urls import path
from dining import views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", views.platform_home, name="platform_home"),

    # Customer Routes (Scoped by Restaurant Slug)
    path("<slug:restro_slug>/waitlist/", views.customer_waitlist, name="customer_waitlist"),
    path("<slug:restro_slug>/t/<slug:table_slug>/", views.customer_menu, name="customer_menu"),
    path("<slug:restro_slug>/t/<slug:table_slug>/checkout/", views.customer_checkout, name="customer_checkout"),

    # Staff & KDS Routes (Scoped by Restaurant Slug)
    path("<slug:restro_slug>/kds/", views.kitchen_display, name="kitchen_display"),
    path("<slug:restro_slug>/staff/floor/", views.staff_floor_map, name="staff_floor_map"),
    path("<slug:restro_slug>/staff/qr-codes/", views.qr_print_sheet, name="qr_print_sheet"),
    path("<slug:restro_slug>/staff/logout/", views.staff_logout, name="staff_logout"),

    # API Routes (Scoped by Restaurant Slug)
    path("<slug:restro_slug>/api/loyalty/lookup/", views.api_loyalty_lookup, name="api_loyalty_lookup"),
    path("<slug:restro_slug>/api/t/<slug:table_slug>/feedback/", views.api_submit_feedback, name="api_submit_feedback"),
    path("<slug:restro_slug>/api/t/<slug:table_slug>/order/", views.api_place_order, name="api_place_order"),
    path("<slug:restro_slug>/api/t/<slug:table_slug>/alert/", views.api_call_waiter, name="api_call_waiter"),
    path("<slug:restro_slug>/api/t/<slug:table_slug>/pay/", views.api_complete_payment, name="api_complete_payment"),
    path("<slug:restro_slug>/api/t/<slug:table_slug>/razorpay/create/", views.api_razorpay_create_order, name="api_razorpay_create_order"),
    path("<slug:restro_slug>/api/t/<slug:table_slug>/razorpay/verify/", views.api_razorpay_verify, name="api_razorpay_verify"),
    path("<slug:restro_slug>/api/order/<int:order_id>/status/", views.api_update_order_status, name="api_update_order_status"),
    path("<slug:restro_slug>/api/order/<int:order_id>/delete/", views.api_delete_order, name="api_delete_order"),
    path("<slug:restro_slug>/api/order-item/<int:item_id>/delete/", views.api_delete_order_item, name="api_delete_order_item"),
    path("<slug:restro_slug>/api/alert/<int:alert_id>/resolve/", views.api_resolve_alert, name="api_resolve_alert"),

    # Manager Admin Dashboard (Scoped by Restaurant Slug)
    path("<slug:restro_slug>/staff/manager/", views.manager_dashboard, name="manager_dashboard"),
    path("<slug:restro_slug>/staff/manager/reports/", views.manager_reports, name="manager_reports"),
    path("<slug:restro_slug>/staff/manager/menu/delete/<int:item_id>/", views.delete_menu_item, name="delete_menu_item"),
    path("<slug:restro_slug>/staff/manager/table/delete/<int:table_id>/", views.delete_table, name="delete_table"),
]