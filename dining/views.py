import base64
import csv
import io
import json
import logging
import math
import os
import threading
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import qrcode
import qrcode.image.svg
from django.conf import settings
from django.contrib.auth.decorators import user_passes_test
from django.core.cache import cache
from django.db import transaction
from django.db.models import ProtectedError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.http import require_POST
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .models import DiningTable, MenuItem, Order, OrderItem, ServiceAlert, WaitlistEntry

logger = logging.getLogger(__name__)


def is_manager(user):
    return user.is_authenticated and user.is_active and user.is_superuser


def is_staff_member(user):
    return user.is_authenticated and user.is_active and (user.is_staff or user.is_superuser)


def staff_api_required(view_func):
    """Return JSON 403 for unauthenticated API calls instead of HTML redirect."""
    def _wrapped(request, *args, **kwargs):
        if not is_staff_member(request.user):
            return JsonResponse({"error": "Staff authentication required."}, status=403)
        return view_func(request, *args, **kwargs)
    return _wrapped


def is_rate_limited(request, scope, limit=10, window_secs=60):
    """Lightweight rate limiter backed by Django cache / Redis."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    ip = forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR", "unknown")
    key = f"rl:{scope}:{ip}"
    try:
        count = cache.get(key, 0)
        if count >= limit:
            return True
        if count == 0:
            cache.set(key, 1, timeout=window_secs)
        else:
            cache.incr(key)
    except Exception:
        pass
    return False


def parse_json_body(request):
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return None


def safe_int(val, default=1, min_val=1, max_val=100):
    try:
        parsed = int(val)
        return max(min_val, min(max_val, parsed))
    except (ValueError, TypeError):
        return default


def safe_decimal(val, default=Decimal("0.00"), min_val=Decimal("0.00"), max_val=Decimal("100000.00")):
    try:
        parsed = Decimal(str(val))
        if not parsed.is_finite():
            return default
        return max(min_val, min(max_val, parsed))
    except (InvalidOperation, ValueError, TypeError):
        return default


def get_gst_rate():
    raw = str(
        getattr(settings, "GST_PERCENT", "")
        or os.environ.get("GST_PERCENT", "5")
    ).strip()
    return safe_decimal(raw, default=Decimal("5.00"), min_val=Decimal("0.00"), max_val=Decimal("50.00"))


def compute_gst_amount(subtotal):
    rate = get_gst_rate()
    if rate <= Decimal("0.00") or subtotal <= Decimal("0.00"):
        return Decimal("0.00")
    return (subtotal * rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _send_channel_payload(payload):
    try:
        channel_layer = get_channel_layer()
        if channel_layer is not None:
            async_to_sync(channel_layer.group_send)(
                "restaurant_live",
                {"type": "broadcast_event", "payload": payload},
            )
    except Exception as exc:
        logger.warning("WebSocket broadcast skipped: %s", exc)


def broadcast_live(payload):
    """Fire-and-forget WebSocket broadcast so HTTP responses never block on Redis/Channels."""
    threading.Thread(target=_send_channel_payload, args=(payload,), daemon=True).start()


def parse_customizations_input(raw_value):
    """Accept JSON list or shorthand like 'Extra Curry, Extra Pav:25, Extra Cheese:40'."""
    if not raw_value:
        return []
    raw_value = raw_value.strip()
    if raw_value.startswith("["):
        try:
            parsed = json.loads(raw_value)
            if isinstance(parsed, list):
                return [
                    {
                        "name": str(item.get("name", "")).strip()[:60],
                        "price": max(0.0, float(item.get("price", 0))),
                    }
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
                price_val = max(0.0, float(opt_price.strip()))
            except ValueError:
                price_val = 0.0
            options.append({"name": opt_name.strip()[:60], "price": price_val})
        else:
            options.append({"name": part[:60], "price": 0.0})
    return options


def calculate_distance_meters(lat1, lon1, lat2, lon2):
    R = 6371000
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
    upi_id = (
        getattr(settings, "RESTAURANT_UPI_ID", "")
        or os.environ.get("RESTAURANT_UPI_ID", "").strip()
        or "restaurant@upi"
    )
    gst_percent = get_gst_rate()
    return {
        "brand_name": getattr(settings, "BRAND_NAME", "TableFlow"),
        "restaurant_name": getattr(settings, "RESTAURANT_NAME", "Demo Bistro"),
        "restaurant_upi_id": upi_id,
        "gst_percent": gst_percent,
        "enforce_geofence": getattr(settings, "ENFORCE_GEOFENCE", False),
    }


def customer_waitlist(request):
    if request.GET.get("new") == "1":
        request.session.pop("waitlist_ticket_id", None)
        return redirect("customer_waitlist")

    entry = None
    session_ticket_id = request.session.get("waitlist_ticket_id")

    if request.method == "POST":
        if session_ticket_id:
            existing_session_entry = WaitlistEntry.objects.filter(
                id=session_ticket_id,
                status="WAITING",
            ).first()
            if existing_session_entry:
                return redirect("customer_waitlist")

        if is_rate_limited(request, "waitlist_join", limit=5, window_secs=120):
            return JsonResponse({"error": "Too many waitlist requests. Please wait a minute."}, status=429)

        guest_name = request.POST.get("guest_name", "").strip()[:100]
        phone = request.POST.get("phone", "").strip()[:20]
        party_size = safe_int(request.POST.get("party_size"), default=2, min_val=1, max_val=20)
        if guest_name:
            recent_cutoff = timezone.now() - timezone.timedelta(minutes=5)
            dup_qs = WaitlistEntry.objects.filter(
                status="WAITING",
                guest_name__iexact=guest_name,
                party_size=party_size,
                created_at__gte=recent_cutoff,
            )
            if phone:
                dup_qs = dup_qs.filter(phone=phone)

            existing_dup = dup_qs.first()
            if existing_dup:
                request.session["waitlist_ticket_id"] = existing_dup.id
                return redirect("customer_waitlist")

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
            return redirect("customer_waitlist")

    if session_ticket_id:
        candidate = WaitlistEntry.objects.select_related("assigned_table").filter(id=session_ticket_id).first()
        if candidate:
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
    unpaid_orders = table.orders.exclude(status="PAID").prefetch_related("items__menu_item")
    subtotal = sum((o.total_amount for o in unpaid_orders), Decimal("0.00"))
    gst_amount = compute_gst_amount(subtotal)
    bill_with_gst = subtotal + gst_amount
    tip_total = sum((o.tip_amount for o in unpaid_orders), Decimal("0.00"))
    has_unserved = unpaid_orders.filter(status__in=["PENDING", "PREPARING"]).exists()
    is_payment_pending = unpaid_orders.exists() and unpaid_orders.filter(status="PAYMENT_PENDING").exists()
    is_bill_approved = unpaid_orders.exists() and not unpaid_orders.filter(bill_approved=False).exists()
    can_pay = unpaid_orders.exists() and not has_unserved and is_bill_approved and not is_payment_pending

    pending_method = ""
    if is_payment_pending:
        first_pending = unpaid_orders.filter(status="PAYMENT_PENDING").first()
        pending_method = first_pending.payment_method if first_pending else "UPI"

    ctx = base_context()
    ctx.update({
        "table": table,
        "orders": unpaid_orders,
        "subtotal": subtotal,
        "gst_amount": gst_amount,
        "bill_with_gst": bill_with_gst,
        "tip_total": tip_total,
        "grand_total": bill_with_gst + tip_total,
        "can_pay": can_pay,
        "has_unserved": has_unserved,
        "is_bill_approved": is_bill_approved,
        "is_payment_pending": is_payment_pending,
        "pending_method": pending_method,
    })
    return render(request, "customer/checkout.html", ctx)


@user_passes_test(is_staff_member, login_url="/admin/login/")
def kitchen_display(request):
    active_orders = Order.objects.filter(status__in=["PENDING", "PREPARING"]).prefetch_related(
        "items__menu_item", "table"
    )
    ctx = base_context()
    ctx["orders"] = active_orders
    return render(request, "kitchen/kds.html", ctx)


@user_passes_test(is_staff_member, login_url="/admin/login/")
def staff_floor_map(request):
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add_waitlist":
            guest_name = request.POST.get("guest_name", "").strip()[:100]
            phone = request.POST.get("phone", "").strip()[:20]
            party_size = safe_int(request.POST.get("party_size"), default=4, min_val=1, max_val=20)
            notes = request.POST.get("notes", "").strip()[:150]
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
    total_revenue = sum((o.total_amount + compute_gst_amount(o.total_amount) + o.tip_amount for o in paid_orders), Decimal("0.00"))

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


@user_passes_test(is_staff_member, login_url="/admin/login/")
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
    if is_rate_limited(request, f"order:{table_slug}", limit=12, window_secs=60):
        return JsonResponse({"error": "Too many orders submitted. Please wait a moment."}, status=429)

    table = get_object_or_404(DiningTable, slug=table_slug)
    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    if getattr(settings, "ENFORCE_GEOFENCE", False):
        user_lat = data.get("lat")
        user_lon = data.get("lon")
        if user_lat is None or user_lon is None:
            return JsonResponse({"error": "Location permission is required to place a table order."}, status=403)
        try:
            dist = calculate_distance_meters(
                settings.RESTAURANT_LAT,
                settings.RESTAURANT_LON,
                float(user_lat),
                float(user_lon),
            )
        except (ValueError, TypeError):
            return JsonResponse({"error": "Invalid location coordinates."}, status=400)
        if dist > settings.GEOFENCE_RADIUS_METERS:
            return JsonResponse(
                {"error": f"You are {int(dist)}m away. Please order from inside the restaurant."},
                status=403,
            )

    items_data = data.get("items", [])
    if not isinstance(items_data, list) or not items_data or len(items_data) > 50:
        return JsonResponse({"error": "Cart is empty or invalid."}, status=400)

    allowed_spices = {"Mild", "Medium", "Spicy"}
    item_ids = [safe_int(e.get("id"), default=0, min_val=0, max_val=999999) for e in items_data if isinstance(e, dict)]
    menu_map = MenuItem.objects.filter(id__in=item_ids, is_available=True).in_bulk()

    with transaction.atomic():
        order = Order.objects.create(table=table, status="PENDING", bill_approved=False)
        total = Decimal("0.00")
        serialized_items = []

        for entry in items_data:
            if not isinstance(entry, dict) or "id" not in entry:
                continue
            item_id = safe_int(entry.get("id"), default=0, min_val=0, max_val=999999)
            menu_item = menu_map.get(item_id)
            if not menu_item:
                continue

            qty = safe_int(entry.get("qty", 1), default=1, min_val=1, max_val=30)
            spice = str(entry.get("spice", "Medium"))
            if spice not in allowed_spices:
                spice = "Medium"
            portion = str(entry.get("portion", "Regular"))[:20]
            guest_note = str(entry.get("notes", "")).strip()[:200]

            allowed_addons = {
                str(opt.get("name", "")).strip(): safe_decimal(opt.get("price", 0))
                for opt in (menu_item.customizations or [])
                if isinstance(opt, dict) and str(opt.get("name", "")).strip()
            }
            raw_customs = entry.get("customizations") or []
            validated_customs = []
            if isinstance(raw_customs, list):
                for opt in raw_customs[:10]:
                    opt_name = str(opt.get("name", "")).strip() if isinstance(opt, dict) else str(opt).strip()
                    if opt_name in allowed_addons:
                        validated_customs.append({
                            "name": opt_name,
                            "price": float(allowed_addons[opt_name]),
                        })

            order_item = OrderItem.objects.create(
                order=order,
                menu_item=menu_item,
                quantity=qty,
                spice_level=spice,
                portion=portion,
                selected_customizations=validated_customs,
                notes=guest_note,
            )
            total += order_item.subtotal()
            serialized_items.append({
                "name": menu_item.name,
                "qty": qty,
                "spice": spice,
                "portion": portion,
                "customizations": validated_customs,
                "notes": guest_note,
                "station": menu_item.station,
            })

        if total <= Decimal("0.00") or not serialized_items:
            order.delete()
            return JsonResponse({"error": "No valid menu items in cart."}, status=400)

        order.total_amount = total
        order.save(update_fields=["total_amount"])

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
    if is_rate_limited(request, f"alert:{table_slug}", limit=6, window_secs=60):
        return JsonResponse({"error": "Alert already sent. Staff will assist you shortly."}, status=429)

    table = get_object_or_404(DiningTable, slug=table_slug)
    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    valid_types = {choice[0] for choice in ServiceAlert.ALERT_TYPES}
    alert_type = str(data.get("alert_type", "WAITER")).upper()
    if alert_type not in valid_types:
        alert_type = "WAITER"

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
@staff_api_required
def api_update_order_status(request, order_id):
    order = get_object_or_404(Order, id=order_id)
    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    valid_statuses = {choice[0] for choice in Order.STATUS_CHOICES}
    new_status = str(data.get("status", "READY")).upper()
    if new_status not in valid_statuses:
        return JsonResponse({"error": "Invalid order status."}, status=400)

    est_mins = data.get("estimated_mins")
    order.status = new_status
    update_fields = ["status"]

    if new_status == "PREPARING":
        order.prep_started_at = timezone.now()
        update_fields.append("prep_started_at")
        if est_mins is not None:
            order.estimated_mins = safe_int(est_mins, default=15, min_val=1, max_val=180)
            update_fields.append("estimated_mins")

    order.save(update_fields=update_fields)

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
@staff_api_required
def api_resolve_alert(request, alert_id):
    alert = get_object_or_404(ServiceAlert, id=alert_id)
    alert.is_resolved = True
    alert.save(update_fields=["is_resolved"])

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
    unpaid = list(table.orders.exclude(status="PAID").order_by("created_at"))

    if not unpaid:
        return JsonResponse({"error": "No unpaid orders to settle."}, status=400)

    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    tip = safe_decimal(data.get("tip", 0), default=Decimal("0.00"), min_val=Decimal("0.00"), max_val=Decimal("50000.00"))
    split_count = safe_int(data.get("split_count", 1), default=1, min_val=1, max_val=50)
    method = str(data.get("payment_method", "UPI")).upper()
    if method not in {"UPI", "CARD", "CASH"}:
        method = "UPI"

    # Live preview sync when customer changes tip or split count before hitting Submit
    if data.get("preview_only"):
        with transaction.atomic():
            for idx, order in enumerate(unpaid):
                order.split_count = split_count
                order.tip_amount = tip if idx == 0 else Decimal("0.00")
                order.save(update_fields=["split_count", "tip_amount"])

        broadcast_live({
            "event": "BILL_UPDATED",
            "table": table.number,
        })
        return JsonResponse({"ok": True, "preview": True})

    if is_rate_limited(request, f"pay:{table_slug}", limit=6, window_secs=60):
        return JsonResponse({"error": "Too many payment attempts. Please wait."}, status=429)

    if any(o.status in ("PENDING", "PREPARING") for o in unpaid):
        return JsonResponse(
            {"error": "Your order is still being prepared in the kitchen. Payment opens once your food is served."},
            status=400,
        )
    if any(not o.bill_approved for o in unpaid):
        return JsonResponse(
            {"error": "Waiting for the manager to review and open your bill before payment."},
            status=403,
        )

    with transaction.atomic():
        for idx, order in enumerate(unpaid):
            order.status = "PAYMENT_PENDING"
            order.payment_method = method
            order.split_count = split_count
            order.tip_amount = tip if idx == 0 else Decimal("0.00")
            order.save(update_fields=["status", "payment_method", "split_count", "tip_amount"])

        table.status = "BILL"
        table.save(update_fields=["status"])

    broadcast_live({
        "event": "PAYMENT_SUBMITTED",
        "table": table.number,
        "payment_method": method,
    })
    broadcast_live({
        "event": "TABLE_UPDATE",
        "table": table.number,
        "status": "BILL",
    })
    return JsonResponse({"ok": True, "pending_verification": True})


# --- MANAGER-ONLY ADMIN DASHBOARD ---

@user_passes_test(is_manager, login_url="/admin/login/")
def manager_dashboard(request):
    base_url = request.build_absolute_uri("/").rstrip("/")
    message = None

    now = timezone.localtime(timezone.now())
    today_date = now.date()
    default_month_str = today_date.strftime("%Y-%m")
    gst_rate = get_gst_rate()

    # Owner monthly report filter (YYYY-MM)
    selected_month_str = request.GET.get("report_month", default_month_str).strip()
    try:
        rep_year, rep_month = map(int, selected_month_str.split("-"))
        if not (2020 <= rep_year <= 2100 and 1 <= rep_month <= 12):
            raise ValueError
    except ValueError:
        rep_year, rep_month = today_date.year, today_date.month
        selected_month_str = default_month_str

    selected_month_qs = Order.objects.filter(
        created_at__year=rep_year,
        created_at__month=rep_month,
    ).select_related("table").prefetch_related("items__menu_item")
    selected_paid_qs = selected_month_qs.filter(status="PAID")

    # One-click CSV accounting export (?report_month=YYYY-MM&export=csv)
    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="TableFlow_Sales_{selected_month_str}.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "Order ID",
            "Date",
            "Time",
            "Table",
            "Items",
            "Subtotal (INR)",
            f"GST {gst_rate}% (INR)",
            "Tip (INR)",
            "Grand Total (INR)",
            "Payment Method",
            "Split Count",
        ])
        for o in selected_paid_qs.order_by("created_at"):
            local_dt = timezone.localtime(o.created_at)
            items_text = "; ".join(f"{it.quantity}x {it.menu_item.name}" for it in o.items.all())
            gst_val = compute_gst_amount(o.total_amount)
            writer.writerow([
                o.id,
                local_dt.strftime("%Y-%m-%d"),
                local_dt.strftime("%H:%M"),
                f"Table {o.table.number}",
                items_text,
                f"{o.total_amount:.2f}",
                f"{gst_val:.2f}",
                f"{o.tip_amount:.2f}",
                f"{(o.total_amount + gst_val + o.tip_amount):.2f}",
                o.payment_method or "UPI",
                o.split_count or 1,
            ])
        return response

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add_table":
            raw_num = request.POST.get("number", "").strip().upper().lstrip("T")
            table_num = safe_int(raw_num, default=0, min_val=1, max_val=999)
            capacity = safe_int(request.POST.get("capacity"), default=4, min_val=1, max_val=30)
            wifi_ssid = request.POST.get("wifi_ssid", "DemoBistro_Guest").strip()[:60]
            wifi_password = request.POST.get("wifi_password", "bistro2026").strip()[:60]
            if table_num > 0:
                slug = f"t{table_num}"
                DiningTable.objects.get_or_create(
                    slug=slug,
                    defaults={
                        "number": table_num,
                        "capacity": capacity,
                        "wifi_ssid": wifi_ssid,
                        "wifi_password": wifi_password,
                    },
                )
                broadcast_live({"event": "TABLE_UPDATE", "table": table_num, "status": "AVAILABLE"})
                message = f"Table {table_num} added with live QR code!"

        elif action == "add_menu":
            name = request.POST.get("name", "").strip()[:120]
            category = request.POST.get("category", "MAINS")
            station = request.POST.get("station", "CURRY")
            price = safe_decimal(request.POST.get("price"), default=Decimal("0.00"), min_val=Decimal("1.00"))
            prep_time = safe_int(request.POST.get("prep_time"), default=12, min_val=1, max_val=180)
            description = request.POST.get("description", "").strip()[:500]
            allergens = request.POST.get("allergens", "").strip()[:120]
            image_url = request.POST.get("image_url", "").strip()[:300]
            customizations = parse_customizations_input(request.POST.get("customizations", ""))
            is_veg = request.POST.get("is_veg") == "on"
            is_featured = request.POST.get("is_featured") == "on"
            if name and price > 0:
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

        elif action == "update_menu_item":
            item = get_object_or_404(MenuItem, id=request.POST.get("item_id"))
            new_price = safe_decimal(request.POST.get("price"), default=item.price, min_val=Decimal("1.00"))
            new_customs = parse_customizations_input(request.POST.get("customizations", ""))
            item.price = new_price
            item.customizations = new_customs
            item.save(update_fields=["price", "customizations"])
            message = f"Updated '{item.name}' price & add-on options!"

        elif action == "toggle_availability":
            item = get_object_or_404(MenuItem, id=request.POST.get("item_id"))
            item.is_available = not item.is_available
            item.save(update_fields=["is_available"])
            status_label = "IN STOCK" if item.is_available else "SOLD OUT"
            message = f"'{item.name}' marked {status_label}!"

        elif action == "update_extra_charge":
            order_item = get_object_or_404(OrderItem, id=request.POST.get("order_item_id"))
            charge = safe_decimal(request.POST.get("extra_charge", 0), default=Decimal("0.00"), min_val=Decimal("0.00"))
            order_item.extra_charge = charge
            order_item.save(update_fields=["extra_charge"])

            order = order_item.order
            new_total = sum((it.subtotal() for it in order.items.select_related("menu_item").all()), Decimal("0.00"))
            order.total_amount = new_total
            order.save(update_fields=["total_amount"])

            broadcast_live({
                "event": "BILL_UPDATED",
                "table": order.table.number,
                "order_id": order.id,
            })
            message = f"Updated extra request charge to ₹{charge} on Table {order.table.number} (Order #{order.id})!"

        elif action == "manual_bill_override":
            table = get_object_or_404(DiningTable, id=request.POST.get("table_id"))
            unpaid_orders = list(table.orders.exclude(status="PAID").order_by("created_at"))
            if unpaid_orders:
                target_subtotal = safe_decimal(
                    request.POST.get("custom_subtotal"),
                    default=Decimal("0.00"),
                    min_val=Decimal("0.00"),
                    max_val=Decimal("500000.00"),
                )
                with transaction.atomic():
                    for idx, order in enumerate(unpaid_orders):
                        order.total_amount = target_subtotal if idx == 0 else Decimal("0.00")
                        order.save(update_fields=["total_amount"])

                broadcast_live({
                    "event": "BILL_UPDATED",
                    "table": table.number,
                })
                message = f"Table {table.number} bill subtotal manually updated to ₹{target_subtotal} (+ {gst_rate}% GST)!"

        elif action == "approve_table_bill":
            table = get_object_or_404(DiningTable, id=request.POST.get("table_id"))
            unpaid_orders = list(table.orders.exclude(status="PAID").order_by("created_at"))
            custom_raw = request.POST.get("custom_subtotal", "").strip()
            with transaction.atomic():
                if custom_raw != "" and unpaid_orders:
                    target_subtotal = safe_decimal(
                        custom_raw,
                        default=Decimal("0.00"),
                        min_val=Decimal("0.00"),
                        max_val=Decimal("500000.00"),
                    )
                    for idx, order in enumerate(unpaid_orders):
                        order.total_amount = target_subtotal if idx == 0 else Decimal("0.00")
                        order.bill_approved = True
                        order.save(update_fields=["total_amount", "bill_approved"])
                else:
                    for order in unpaid_orders:
                        order.bill_approved = True
                        order.save(update_fields=["bill_approved"])

                if unpaid_orders:
                    table.status = "BILL"
                    table.save(update_fields=["status"])

            broadcast_live({
                "event": "BILL_APPROVED",
                "table": table.number,
            })
            broadcast_live({
                "event": "TABLE_UPDATE",
                "table": table.number,
                "status": "BILL",
            })
            message = f"Table {table.number} bill is now OPEN & unlocked for customer payment!"

        elif action == "confirm_table_payment":
            table = get_object_or_404(DiningTable, id=request.POST.get("table_id"))
            unpaid_orders = table.orders.exclude(status="PAID")
            if unpaid_orders.exists():
                with transaction.atomic():
                    for order in unpaid_orders:
                        order.status = "PAID"
                        if not order.payment_method:
                            order.payment_method = "CASH"
                        order.save()

                    table.status = "AVAILABLE"
                    table.save(update_fields=["status"])

                next_family = get_best_waitlist_match(table)
                broadcast_live({
                    "event": "PAYMENT_CONFIRMED",
                    "table": table.number,
                })
                broadcast_live({
                    "event": "TABLE_UPDATE",
                    "table": table.number,
                    "status": "AVAILABLE",
                    "suggested_guest": f"{next_family.guest_name} ({next_family.party_size} pax)" if next_family else None,
                })
                message = f"Payment verified & Table {table.number} is now settled and FREE!"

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

    menu_items = MenuItem.objects.all().order_by("category", "name")
    active_orders = (
        Order.objects.exclude(status="PAID")
        .select_related("table")
        .prefetch_related("items__menu_item")
        .order_by("table__number", "created_at")
    )

    table_bills_map = {}
    for o in active_orders:
        t_id = o.table.id
        if t_id not in table_bills_map:
            table_bills_map[t_id] = {
                "table": o.table,
                "orders": [],
                "subtotal": Decimal("0.00"),
                "gst_amount": Decimal("0.00"),
                "tip_total": Decimal("0.00"),
                "grand_total": Decimal("0.00"),
                "split_count": 1,
                "per_person": Decimal("0.00"),
                "all_approved": True,
                "has_unserved": False,
                "has_extra_requests": False,
                "payment_pending": False,
                "payment_method": "",
            }
        entry = table_bills_map[t_id]
        entry["orders"].append(o)
        entry["subtotal"] += o.total_amount
        entry["tip_total"] += o.tip_amount or Decimal("0.00")
        if o.split_count and o.split_count > 1:
            entry["split_count"] = o.split_count
        entry["gst_amount"] = compute_gst_amount(entry["subtotal"])
        entry["grand_total"] = entry["subtotal"] + entry["gst_amount"] + entry["tip_total"]
        entry["per_person"] = (entry["grand_total"] / Decimal(entry["split_count"])).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if not o.bill_approved:
            entry["all_approved"] = False
        if o.status == "PAYMENT_PENDING":
            entry["payment_pending"] = True
            entry["payment_method"] = o.payment_method or "UPI"
        if o.status in ("PENDING", "PREPARING"):
            entry["has_unserved"] = True
        for it in o.items.all():
            if it.notes:
                entry["has_extra_requests"] = True

    table_bills = list(table_bills_map.values())
    alerts = ServiceAlert.objects.filter(is_resolved=False).select_related("table")

    today_orders_qs = Order.objects.filter(created_at__date=today_date)
    today_paid_qs = today_orders_qs.filter(status="PAID")
    today_revenue = sum((o.total_amount + compute_gst_amount(o.total_amount) + o.tip_amount for o in today_paid_qs), Decimal("0.00"))

    month_orders_count = selected_paid_qs.count()
    month_food_revenue = sum((o.total_amount for o in selected_paid_qs), Decimal("0.00"))
    month_gst_revenue = sum((compute_gst_amount(o.total_amount) for o in selected_paid_qs), Decimal("0.00"))
    month_tip_revenue = sum((o.tip_amount for o in selected_paid_qs), Decimal("0.00"))
    month_revenue = month_food_revenue + month_gst_revenue + month_tip_revenue

    upi_total = sum((o.total_amount + compute_gst_amount(o.total_amount) + o.tip_amount for o in selected_paid_qs.filter(payment_method="UPI")), Decimal("0.00"))
    card_total = sum((o.total_amount + compute_gst_amount(o.total_amount) + o.tip_amount for o in selected_paid_qs.filter(payment_method="CARD")), Decimal("0.00"))
    cash_total = sum((o.total_amount + compute_gst_amount(o.total_amount) + o.tip_amount for o in selected_paid_qs.filter(payment_method="CASH")), Decimal("0.00"))

    paid_orders = Order.objects.filter(status="PAID")
    total_revenue = sum((o.total_amount + compute_gst_amount(o.total_amount) + o.tip_amount for o in paid_orders), Decimal("0.00"))

    ctx = base_context()
    ctx.update({
        "tables": tables,
        "tables_with_qr": tables_with_qr,
        "menu_items": menu_items,
        "active_orders": active_orders,
        "table_bills": table_bills,
        "alerts": alerts,
        "today_orders_count": today_orders_qs.count(),
        "today_revenue": today_revenue,
        "selected_month": selected_month_str,
        "month_orders_count": month_orders_count,
        "month_food_revenue": month_food_revenue,
        "month_gst_revenue": month_gst_revenue,
        "month_tip_revenue": month_tip_revenue,
        "month_revenue": month_revenue,
        "upi_total": upi_total,
        "card_total": card_total,
        "cash_total": cash_total,
        "total_revenue": total_revenue,
        "total_orders": paid_orders.count(),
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