import base64
import io
import json
import math
from decimal import Decimal
import qrcode
import qrcode.image.svg
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .models import DiningTable, MenuItem, Order, OrderItem, ServiceAlert
from django.utils import timezone


def broadcast_live(payload):
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        "restaurant_live",
        {"type": "broadcast_event", "payload": payload},
    )


def calculate_distance_meters(lat1, lon1, lat2, lon2):
    R = 6371000  # Earth radius in meters
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def base_context():
    return {
        "brand_name": getattr(settings, "BRAND_NAME", "TableFlow"),
        "restaurant_name": getattr(settings, "RESTAURANT_NAME", "Demo Bistro"),
        "enforce_geofence": getattr(settings, "ENFORCE_GEOFENCE", False),
    }


def customer_menu(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    if table.status == "AVAILABLE":
        table.status = "ORDERING"
        table.save(update_fields=["status"])
        broadcast_live({"event": "TABLE_UPDATE", "table": table.number, "status": "ORDERING"})

    menu_items = MenuItem.objects.filter(is_available=True)
    active_orders = table.orders.exclude(status="PAID")
    ctx = base_context()
    ctx.update({
        "table": table,
        "menu_items": menu_items,
        "active_orders": active_orders,
    })
    return render(request, "customer/menu.html", ctx)


def customer_checkout(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    unpaid_orders = table.orders.exclude(status="PAID")
    subtotal = sum((o.total_amount for o in unpaid_orders), Decimal("0.00"))
    ctx = base_context()
    ctx.update({
        "table": table,
        "orders": unpaid_orders,
        "subtotal": subtotal,
    })
    return render(request, "customer/checkout.html", ctx)


def kitchen_display(request):
    active_orders = Order.objects.filter(status__in=["PENDING", "PREPARING"]).prefetch_related(
        "items__menu_item", "table"
    )
    ctx = base_context()
    ctx["orders"] = active_orders
    return render(request, "kitchen/kds.html", ctx)


def staff_floor_map(request):
    tables = DiningTable.objects.all()
    alerts = ServiceAlert.objects.filter(is_resolved=False).select_related("table")
    paid_orders = Order.objects.filter(status="PAID")
    total_revenue = sum((o.total_amount + o.tip_amount for o in paid_orders), Decimal("0.00"))
    ctx = base_context()
    ctx.update({
        "tables": tables,
        "alerts": alerts,
        "total_revenue": total_revenue,
        "total_orders": Order.objects.count(),
    })
    return render(request, "staff/floor_map.html", ctx)


def qr_print_sheet(request):
    tables = DiningTable.objects.all()
    qr_cards = []
    for table in tables:
        table_url = request.build_absolute_uri(f"/t/{table.slug}/")
        img = qrcode.make(table_url, image_factory=qrcode.image.svg.SvgPathImage)
        stream = io.BytesIO()
        img.save(stream)
        qr_cards.append({
            "number": table.number,
            "slug": table.slug,
            "url": table_url,
            "svg": stream.getvalue().decode("utf-8"),
        })
    ctx = base_context()
    ctx["qr_cards"] = qr_cards
    return render(request, "staff/qr_sheet.html", ctx)


@require_POST
def api_place_order(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    data = json.loads(request.body)

    if getattr(settings, "ENFORCE_GEOFENCE", False):
        user_lat = data.get("lat")
        user_lon = data.get("lon")
        if user_lat is None or user_lon is None:
            return JsonResponse({"error": "Location permission is required to place a table order."}, status=403)
        dist = calculate_distance_meters(
            settings.RESTAURANT_LAT,
            settings.RESTAURANT_LON,
            float(user_lat),
            float(user_lon),
        )
        if dist > settings.GEOFENCE_RADIUS_METERS:
            return JsonResponse(
                {"error": f"You are {int(dist)}m away. Please order from inside the restaurant."},
                status=403,
            )

    items_data = data.get("items", [])
    if not items_data:
        return JsonResponse({"error": "Cart is empty"}, status=400)

    order = Order.objects.create(table=table, status="PENDING")
    total = Decimal("0.00")
    serialized_items = []

    for entry in items_data:
        menu_item = get_object_or_404(MenuItem, id=entry["id"])
        qty = int(entry.get("qty", 1))
        spice = entry.get("spice", "Medium")
        OrderItem.objects.create(
            order=order,
            menu_item=menu_item,
            quantity=qty,
            spice_level=spice,
        )
        total += menu_item.price * qty
        serialized_items.append({
            "name": menu_item.name,
            "qty": qty,
            "spice": spice,
            "station": menu_item.station,
        })

    order.total_amount = total
    order.save(update_fields=["total_amount"])

    table.status = "EATING"
    table.save(update_fields=["status"])

    broadcast_live({
        "event": "NEW_ORDER",
        "order_id": order.id,
        "table": table.number,
        "items": serialized_items,
    })
    broadcast_live({"event": "TABLE_UPDATE", "table": table.number, "status": "EATING"})
    return JsonResponse({"ok": True, "order_id": order.id})


@require_POST
def api_call_waiter(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    data = json.loads(request.body)
    alert_type = data.get("alert_type", "WAITER")

    alert = ServiceAlert.objects.create(table=table, alert_type=alert_type)
    new_status = "BILL" if alert_type == "BILL" else "HELP"
    table.status = new_status
    table.save(update_fields=["status"])

    broadcast_live({
        "event": "WAITER_ALERT",
        "alert_id": alert.id,
        "table": table.number,
        "alert_type": alert.get_alert_type_display(),
        "status": new_status,
    })
    return JsonResponse({"ok": True})



@require_POST
def api_update_order_status(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    data = json.loads(request.body)
    new_status = data.get("status", "READY")
    est_mins = data.get("estimated_mins")

    order.status = new_status
    update_fields = ["status"]

    if new_status == "PREPARING":
        order.prep_started_at = timezone.now()
        update_fields.append("prep_started_at")
        if est_mins is not None:
            order.estimated_mins = int(est_mins)
            update_fields.append("estimated_mins")

    order.save(update_fields=update_fields)

    broadcast_live({
        "event": "ORDER_STATUS",
        "order_id": order.id,
        "table": order.table.number,
        "status": order.status,
        "status_display": order.get_status_display(),
        "estimated_mins": order.estimated_mins,
        "prep_started_at": order.prep_started_at.isoformat() if order.prep_started_at else None,
    })
    return JsonResponse({"ok": True})



@require_POST
def api_resolve_alert(request, alert_id):
    alert = get_object_or_404(ServiceAlert, id=alert_id)
    alert.is_resolved = True
    alert.save(update_fields=["is_resolved"])
    alert.table.status = "EATING"
    alert.table.save(update_fields=["status"])
    broadcast_live({"event": "TABLE_UPDATE", "table": alert.table.number, "status": "EATING"})
    return JsonResponse({"ok": True})


@require_POST
def api_complete_payment(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    data = json.loads(request.body)
    tip = Decimal(str(data.get("tip", 0)))
    split_count = int(data.get("split_count", 1))
    method = data.get("payment_method", "UPI")

    unpaid = table.orders.exclude(status="PAID")
    for idx, order in enumerate(unpaid):
        order.status = "PAID"
        order.payment_method = method
        order.split_count = split_count
        if idx == 0:
            order.tip_amount = tip
        order.save()

    table.status = "AVAILABLE"
    table.save(update_fields=["status"])
    broadcast_live({"event": "TABLE_UPDATE", "table": table.number, "status": "AVAILABLE"})
    return JsonResponse({"ok": True})


# --- MANAGER ADMIN DASHBOARD (Add/Delete Tables & Menu, Auto-Generate QRs) ---

@staff_member_required(login_url="/admin/login/")
def manager_dashboard(request):
    base_url = request.build_absolute_uri("/").rstrip("/")
    message = None

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add_table":
            number = request.POST.get("number", "").strip()
            capacity = int(request.POST.get("capacity") or 4)
            wifi_ssid = request.POST.get("wifi_ssid", "DemoBistro_Guest").strip()
            wifi_password = request.POST.get("wifi_password", "bistro2026").strip()
            if number:
                clean_num = number.upper().lstrip("T")
                slug = f"t{clean_num.lower()}"
                DiningTable.objects.get_or_create(
                    slug=slug,
                    defaults={
                        "number": clean_num,
                        "capacity": capacity,
                        "wifi_ssid": wifi_ssid,
                        "wifi_password": wifi_password,
                    },
                )
                broadcast_live({"event": "TABLE_UPDATE", "table": clean_num, "status": "AVAILABLE"})
                message = f"Table {clean_num} added with live QR code!"

        elif action == "add_menu":
            name = request.POST.get("name", "").strip()
            category = request.POST.get("category", "MAINS")
            station = request.POST.get("station", "CURRY")
            price = request.POST.get("price") or 0
            prep_time = int(request.POST.get("prep_time") or 12)
            description = request.POST.get("description", "").strip()
            allergens = request.POST.get("allergens", "").strip()
            is_veg = request.POST.get("is_veg") == "on"
            if name:
                MenuItem.objects.create(
                    name=name,
                    category=category,
                    station=station,
                    price=price,
                    prep_time_mins=prep_time,
                    description=description,
                    allergens=allergens,
                    is_veg=is_veg,
                    is_available=True,
                )
                message = f"'{name}' added to the live menu!"

    tables_with_qr = []
    for t in DiningTable.objects.all().order_by("id"):
        table_url = f"{base_url}/t/{t.slug}/"
        qr_img = qrcode.make(table_url)
        buf = io.BytesIO()
        qr_img.save(buf, format="PNG")
        qr_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        tables_with_qr.append({"table": t, "url": table_url, "qr_b64": qr_b64})

    menu_items = MenuItem.objects.all().order_by("category", "name")
    ctx = base_context()
    ctx.update({
        "tables_with_qr": tables_with_qr,
        "menu_items": menu_items,
        "message": message,
    })
    return render(request, "staff/manager.html", ctx)


@staff_member_required(login_url="/admin/login/")
@require_POST
def delete_menu_item(request, item_id):
    get_object_or_404(MenuItem, id=item_id).delete()
    return redirect("manager_dashboard")


@staff_member_required(login_url="/admin/login/")
@require_POST
def delete_table(request, table_id):
    get_object_or_404(DiningTable, id=table_id).delete()
    return redirect("manager_dashboard")