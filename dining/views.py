import base64
import io
import json
import math
from decimal import Decimal
import qrcode
import qrcode.image.svg
from django.conf import settings
from django.contrib.auth.decorators import user_passes_test
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .models import DiningTable, MenuItem, Order, OrderItem, ServiceAlert, WaitlistEntry
from django.utils import timezone
from django.db.models import ProtectedError


def is_manager(user):
    return user.is_active and user.is_superuser


def broadcast_live(payload):
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        "restaurant_live",
        {"type": "broadcast_event", "payload": payload},
    )


def parse_customizations_input(raw_value):
    """Accept JSON list or shorthand like 'Half:160, Full:280, Extra Cheese:40'."""
    if not raw_value:
        return []
    raw_value = raw_value.strip()
    if raw_value.startswith("["):
        try:
            parsed = json.loads(raw_value)
            if isinstance(parsed, list):
                return [
                    {"name": str(item.get("name", "")).strip(), "price": float(item.get("price", 0))}
                    for item in parsed
                    if isinstance(item, dict) and str(item.get("name", "")).strip()
                ]
        except (ValueError, TypeError):
            return []

    options = []
    for part in raw_value.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            opt_name, opt_price = part.split(":", 1)
            try:
                price_val = float(opt_price.strip())
            except ValueError:
                price_val = 0.0
            options.append({"name": opt_name.strip(), "price": price_val})
        else:
            options.append({"name": part, "price": 0.0})
    return options


def calculate_distance_meters(lat1, lon1, lat2, lon2):
    R = 6371000  # Earth radius in meters
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def get_best_waitlist_match(table):
    """Strict First-Come, First-Served: find earliest waiting family fitting this table."""
    waiting = WaitlistEntry.objects.filter(status="WAITING")
    return waiting.filter(party_size__lte=table.capacity).first()


def estimate_wait_minutes(tables):
    """Estimate current wait in minutes from live table statuses."""
    if tables.filter(status="AVAILABLE").exists():
        return 0
    if tables.filter(status="BILL").exists():
        return 5
    if tables.filter(status="EATING").exists():
        return 15
    if tables.filter(status="PREPARING").exists():
        return 20
    return 25 if tables.exists() else 0


def base_context():
    return {
        "brand_name": getattr(settings, "BRAND_NAME", "TableFlow"),
        "restaurant_name": getattr(settings, "RESTAURANT_NAME", "Demo Bistro"),
        "enforce_geofence": getattr(settings, "ENFORCE_GEOFENCE", False),
    }


def customer_waitlist(request):
    # Allow explicit reset when starting a new visit
    if request.GET.get("new") == "1":
        request.session.pop("waitlist_ticket_id", None)
        return redirect("customer_waitlist")

    entry = None
    entry_id = request.GET.get("ticket") or request.session.get("waitlist_ticket_id")

    if request.method == "POST":
        guest_name = request.POST.get("guest_name", "").strip()
        phone = request.POST.get("phone", "").strip()
        party_size = int(request.POST.get("party_size") or 2)
        if guest_name:
            entry = WaitlistEntry.objects.create(
                guest_name=guest_name,
                phone=phone,
                party_size=party_size,
            )
            request.session["waitlist_ticket_id"] = entry.id
            broadcast_live({
                "event": "WAITLIST_UPDATE",
                "action": "ADDED",
                "guest": entry.guest_name,
                "party_size": entry.party_size,
            })
            return redirect(f"/waitlist/?ticket={entry.id}")

    if entry_id:
        candidate = WaitlistEntry.objects.select_related("assigned_table").filter(id=entry_id).first()
        if candidate:
            # Clear stale session ticket if cancelled or if the seated table has already been freed
            if candidate.status == "CANCELLED":
                request.session.pop("waitlist_ticket_id", None)
            elif candidate.status == "SEATED" and (
                not candidate.assigned_table or candidate.assigned_table.status == "AVAILABLE"
            ):
                request.session.pop("waitlist_ticket_id", None)
            else:
                entry = candidate

    waiting_list = list(WaitlistEntry.objects.filter(status="WAITING"))
    queue_position = None
    if entry and entry.status == "WAITING":
        for idx, item in enumerate(waiting_list, start=1):
            if item.id == entry.id:
                queue_position = idx
                break

    tables = DiningTable.objects.all()
    ctx = base_context()
    ctx.update({
        "entry": entry,
        "queue_position": queue_position,
        "total_waiting": len(waiting_list),
        "est_wait_mins": estimate_wait_minutes(tables),
    })
    return render(request, "customer/waitlist.html", ctx)


def customer_menu(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    menu_items = MenuItem.objects.filter(is_available=True)
    featured_items = menu_items.filter(is_featured=True)[:6]
    if not featured_items.exists():
        featured_items = menu_items[:5]

    active_orders = table.orders.exclude(status="PAID")
    ctx = base_context()
    ctx.update({
        "table": table,
        "menu_items": menu_items,
        "featured_items": featured_items,
        "active_orders": active_orders,
    })
    return render(request, "customer/menu.html", ctx)


def customer_checkout(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    unpaid_orders = table.orders.exclude(status="PAID")
    subtotal = sum((o.total_amount for o in unpaid_orders), Decimal("0.00"))
    has_unserved = unpaid_orders.filter(status__in=["PENDING", "PREPARING"]).exists()
    can_pay = unpaid_orders.exists() and not has_unserved

    ctx = base_context()
    ctx.update({
        "table": table,
        "orders": unpaid_orders,
        "subtotal": subtotal,
        "can_pay": can_pay,
        "has_unserved": has_unserved,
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
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add_waitlist":
            guest_name = request.POST.get("guest_name", "").strip()
            phone = request.POST.get("phone", "").strip()
            party_size = int(request.POST.get("party_size") or 4)
            notes = request.POST.get("notes", "").strip()
            if guest_name:
                entry = WaitlistEntry.objects.create(
                    guest_name=guest_name,
                    phone=phone,
                    party_size=party_size,
                    notes=notes,
                )
                broadcast_live({
                    "event": "WAITLIST_UPDATE",
                    "action": "ADDED",
                    "guest": entry.guest_name,
                    "party_size": entry.party_size,
                })
            return redirect("staff_floor_map")

        elif action == "seat_waitlist":
            entry = get_object_or_404(WaitlistEntry, id=request.POST.get("entry_id"))
            table_id = request.POST.get("table_id")
            if table_id:
                table = get_object_or_404(DiningTable, id=table_id)
                entry.status = "SEATED"
                entry.assigned_table = table
                entry.save(update_fields=["status", "assigned_table"])

                table.status = "ORDERING"
                table.save(update_fields=["status"])
                broadcast_live({
                    "event": "TABLE_UPDATE",
                    "table": table.number,
                    "status": "ORDERING",
                })
                broadcast_live({"event": "WAITLIST_UPDATE", "action": "SEATED"})
            return redirect("staff_floor_map")

        elif action == "cancel_waitlist":
            entry = get_object_or_404(WaitlistEntry, id=request.POST.get("entry_id"))
            entry.status = "CANCELLED"
            entry.save(update_fields=["status"])
            broadcast_live({"event": "WAITLIST_UPDATE", "action": "CANCELLED"})
            return redirect("staff_floor_map")

    tables = DiningTable.objects.all()
    available_tables = tables.filter(status="AVAILABLE")
    waitlist = WaitlistEntry.objects.filter(status="WAITING")
    alerts = ServiceAlert.objects.filter(is_resolved=False).select_related("table")
    paid_orders = Order.objects.filter(status="PAID")
    total_revenue = sum((o.total_amount + o.tip_amount for o in paid_orders), Decimal("0.00"))

    ctx = base_context()
    ctx.update({
        "tables": tables,
        "available_tables": available_tables,
        "waitlist": waitlist,
        "est_wait_mins": estimate_wait_minutes(tables),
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

    waitlist_url = request.build_absolute_uri("/waitlist/")
    wl_img = qrcode.make(waitlist_url, image_factory=qrcode.image.svg.SvgPathImage)
    wl_stream = io.BytesIO()
    wl_img.save(wl_stream)

    ctx = base_context()
    ctx["qr_cards"] = qr_cards
    ctx["waitlist_qr"] = {
        "url": waitlist_url,
        "svg": wl_stream.getvalue().decode("utf-8"),
    }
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
        portion = entry.get("portion", "Regular")
        selected_customs = entry.get("customizations") or []
        if not isinstance(selected_customs, list):
            selected_customs = []

        order_item = OrderItem.objects.create(
            order=order,
            menu_item=menu_item,
            quantity=qty,
            spice_level=spice,
            portion=portion,
            selected_customizations=selected_customs,
        )
        total += order_item.subtotal()
        serialized_items.append({
            "name": menu_item.name,
            "qty": qty,
            "spice": spice,
            "portion": portion,
            "customizations": selected_customs,
            "station": menu_item.station,
        })

    order.total_amount = total
    order.save(update_fields=["total_amount"])

    # Keep status as ORDERING until kitchen starts cooking or marks ready
    if table.status not in ("PREPARING", "EATING", "BILL", "HELP"):
        table.status = "ORDERING"
        table.save(update_fields=["status"])

    broadcast_live({
        "event": "NEW_ORDER",
        "order_id": order.id,
        "table": table.number,
        "items": serialized_items,
    })
    broadcast_live({"event": "TABLE_UPDATE", "table": table.number, "status": table.status})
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

    # Sync floor map table status with kitchen progress
    table = order.table
    new_table_status = None
    if new_status == "PREPARING" and table.status not in ("BILL", "HELP"):
        new_table_status = "PREPARING"
    elif new_status in ("READY", "SERVED") and table.status not in ("BILL", "HELP"):
        new_table_status = "EATING"

    if new_table_status and table.status != new_table_status:
        table.status = new_table_status
        table.save(update_fields=["status"])
        broadcast_live({
            "event": "TABLE_UPDATE",
            "table": table.number,
            "status": new_table_status,
        })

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

    # Restore table status accurately based on its active orders
    table = alert.table
    active_orders = table.orders.exclude(status="PAID")
    if active_orders.filter(status__in=["READY", "SERVED"]).exists():
        restored_status = "EATING"
    elif active_orders.filter(status="PREPARING").exists():
        restored_status = "PREPARING"
    elif active_orders.exists():
        restored_status = "ORDERING"
    else:
        restored_status = "AVAILABLE"

    table.status = restored_status
    table.save(update_fields=["status"])
    broadcast_live({"event": "TABLE_UPDATE", "table": table.number, "status": restored_status})
    return JsonResponse({"ok": True})


@require_POST
def api_complete_payment(request, table_slug):
    table = get_object_or_404(DiningTable, slug=table_slug)
    unpaid = table.orders.exclude(status="PAID")

    if not unpaid.exists():
        return JsonResponse({"error": "No unpaid orders to settle."}, status=400)
    if unpaid.filter(status__in=["PENDING", "PREPARING"]).exists():
        return JsonResponse(
            {"error": "Your order is still being prepared in the kitchen. Payment opens once your food is served."},
            status=400,
        )

    data = json.loads(request.body)
    tip = Decimal(str(data.get("tip", 0)))
    split_count = int(data.get("split_count", 1))
    method = data.get("payment_method", "UPI")

    for idx, order in enumerate(unpaid):
        order.status = "PAID"
        order.payment_method = method
        order.split_count = split_count
        if idx == 0:
            order.tip_amount = tip
        order.save()

    table.status = "AVAILABLE"
    table.save(update_fields=["status"])
    request.session.pop("waitlist_ticket_id", None)

    next_family = get_best_waitlist_match(table)
    broadcast_live({
        "event": "TABLE_UPDATE",
        "table": table.number,
        "status": "AVAILABLE",
        "suggested_guest": f"{next_family.guest_name} ({next_family.party_size} pax)" if next_family else None,
    })
    return JsonResponse({"ok": True})


# --- MANAGER-ONLY ADMIN DASHBOARD (Full KDS/Floor Records, Tables, QRs & Menu) ---

@user_passes_test(is_manager, login_url="/admin/login/")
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
            image_url = request.POST.get("image_url", "").strip()
            customizations = parse_customizations_input(request.POST.get("customizations", ""))
            is_veg = request.POST.get("is_veg") == "on"
            is_featured = request.POST.get("is_featured") == "on"
            if name:
                MenuItem.objects.create(
                    name=name,
                    category=category,
                    station=station,
                    price=price,
                    prep_time_mins=prep_time,
                    description=description,
                    allergens=allergens,
                    image_url=image_url,
                    customizations=customizations,
                    is_veg=is_veg,
                    is_featured=is_featured,
                    is_available=True,
                )
                message = f"'{name}' added to the live menu!"

        elif action == "toggle_featured":
            item = get_object_or_404(MenuItem, id=request.POST.get("item_id"))
            item.is_featured = not item.is_featured
            item.save(update_fields=["is_featured"])
            state = "added to" if item.is_featured else "removed from"
            message = f"'{item.name}' {state} the 3D QR Showcase Platter!"

    tables = DiningTable.objects.all().order_by("id")
    tables_with_qr = []
    for t in tables:
        table_url = f"{base_url}/t/{t.slug}/"
        qr_img = qrcode.make(table_url)
        buf = io.BytesIO()
        qr_img.save(buf, format="PNG")
        qr_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        tables_with_qr.append({"table": t, "url": table_url, "qr_b64": qr_b64})

    menu_items = MenuItem.objects.filter(is_available=True).order_by("category", "name")
    active_orders = (
        Order.objects.exclude(status="PAID")
        .select_related("table")
        .prefetch_related("items__menu_item")
        .order_by("-created_at")
    )
    alerts = ServiceAlert.objects.filter(is_resolved=False).select_related("table")

    now = timezone.localtime(timezone.now())
    today_date = now.date()

    # Today's Orders & Paid Revenue
    today_orders_qs = Order.objects.filter(created_at__date=today_date)
    today_paid_qs = today_orders_qs.filter(status="PAID")
    today_revenue = sum((o.total_amount + o.tip_amount for o in today_paid_qs), Decimal("0.00"))

    # Current Month's Orders & Paid Revenue
    month_orders_qs = Order.objects.filter(
        created_at__year=today_date.year,
        created_at__month=today_date.month,
    )
    month_paid_qs = month_orders_qs.filter(status="PAID")
    month_revenue = sum((o.total_amount + o.tip_amount for o in month_paid_qs), Decimal("0.00"))

    # All-Time Totals
    paid_orders = Order.objects.filter(status="PAID")
    total_revenue = sum((o.total_amount + o.tip_amount for o in paid_orders), Decimal("0.00"))

    ctx = base_context()
    ctx.update({
        "tables": tables,
        "tables_with_qr": tables_with_qr,
        "menu_items": menu_items,
        "active_orders": active_orders,
        "alerts": alerts,
        "today_orders_count": today_orders_qs.count(),
        "today_revenue": today_revenue,
        "month_orders_count": month_orders_qs.count(),
        "month_revenue": month_revenue,
        "total_revenue": total_revenue,
        "total_orders": Order.objects.count(),
        "message": message,
    })
    return render(request, "staff/manager.html", ctx)


@user_passes_test(is_manager, login_url="/admin/login/")
@require_POST
def delete_menu_item(request, item_id):
    item = get_object_or_404(MenuItem, id=item_id)
    try:
        item.delete()
    except ProtectedError:
        item.is_available = False
        item.save(update_fields=["is_available"])
    return redirect("manager_dashboard")


@user_passes_test(is_manager, login_url="/admin/login/")
@require_POST
def delete_table(request, table_id):
    get_object_or_404(DiningTable, id=table_id).delete()
    return redirect("manager_dashboard")