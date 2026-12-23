import base64
import csv
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import threading
import urllib.error
import urllib.request
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps

import qrcode
import qrcode.image.svg
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth import logout as auth_logout
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Avg, ProtectedError
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import (
    CustomerFeedback,
    DiningTable,
    LoyaltyMember,
    MenuItem,
    Order,
    OrderItem,
    PromoCombo,
    Restaurant,
    RestaurantStaff,
    ServiceAlert,
    WaitlistEntry,
)

logger = logging.getLogger(__name__)
SESSION_EPOCH_TTL = 60 * 60 * 24 * 30  # 30 days
UNSERVED_ORDER_STATUSES = ("PENDING", "PREPARING")


def get_razorpay_credentials():
    key_id = (getattr(settings, "RAZORPAY_KEY_ID", "") or os.environ.get("RAZORPAY_KEY_ID", "")).strip()
    key_secret = (getattr(settings, "RAZORPAY_KEY_SECRET", "") or os.environ.get("RAZORPAY_KEY_SECRET", "")).strip()
    return key_id, key_secret


def get_restaurant_or_404(restro_slug):
    return get_object_or_404(Restaurant, slug=restro_slug, is_active=True)


def user_can_access_restaurant(user, restaurant, require_manager=False):
    if not (user and user.is_authenticated and user.is_active):
        return False
    if user.is_superuser:
        return True
    qs = RestaurantStaff.objects.filter(user=user, restaurant=restaurant)
    if require_manager:
        qs = qs.filter(is_manager=True)
    return qs.exists()


def restaurant_staff_required(require_manager=False, json_response=False):
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, restro_slug, *args, **kwargs):
            restaurant = get_restaurant_or_404(restro_slug)
            if not request.user.is_authenticated:
                if json_response:
                    return JsonResponse({"error": "Authentication required."}, status=403)
                return redirect(f"/admin/login/?next={request.path}")
            if not user_can_access_restaurant(request.user, restaurant, require_manager=require_manager):
                if json_response:
                    return JsonResponse({"error": "You do not have access to this cafe."}, status=403)
                raise PermissionDenied("You do not have access to this cafe.")
            request.restaurant = restaurant
            return view_func(request, restro_slug, *args, **kwargs)
        return _wrapped
    return decorator


@require_POST
def staff_logout(request, restro_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    next_url = request.POST.get("next", "").strip()
    if not next_url.startswith("/"):
        next_url = f"/{restaurant.slug}/staff/manager/"
    auth_logout(request)
    return redirect(f"/admin/login/?next={next_url}")


def is_rate_limited(request, scope, limit=10, window_secs=60):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    ip = forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR", "unknown")
    key = f"rl:{scope}:{ip}"
    try:
        added = cache.add(key, 1, timeout=window_secs)
        if added:
            return False
        count = cache.incr(key)
        return count > limit
    except Exception:
        return False


def _csv_safe(value):
    text = str(value if value is not None else "")
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def normalize_phone(raw_phone):
    digits = re.sub(r"\D", "", str(raw_phone or ""))
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]
    return digits[:15]


def parse_json_body(request):
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return None


def safe_int(val, default=1, min_val=1, max_val=500):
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


def compute_gst_amount(subtotal, restaurant):
    rate = restaurant.gst_percent or Decimal("0.00")
    if rate <= Decimal("0.00") or subtotal <= Decimal("0.00"):
        return Decimal("0.00")
    return (subtotal * rate / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def order_net_subtotal(order):
    raw = order.total_amount or Decimal("0.00")
    disc = order.discount_amount or Decimal("0.00")
    return max(Decimal("0.00"), raw - disc)


def recalculate_order_total(order, items=None):
    if items is None:
        items = list(order.items.select_related("menu_item").all())
    new_total = sum((it.subtotal() for it in items), Decimal("0.00"))
    discount = order.discount_amount or Decimal("0.00")
    if discount >= new_total:
        discount = max(Decimal("0.00"), new_total - Decimal("1.00")) if new_total > Decimal("1.00") else Decimal("0.00")
    order.total_amount = new_total
    order.discount_amount = discount
    order.save(update_fields=["total_amount", "discount_amount"])
    return new_total


def _send_channel_payload(restro_slug, payload):
    try:
        channel_layer = get_channel_layer()
        if channel_layer is not None:
            async_to_sync(channel_layer.group_send)(
                f"restaurant_live_{restro_slug}",
                {"type": "broadcast_event", "payload": payload},
            )
    except Exception as exc:
        logger.warning("WebSocket broadcast skipped: %s", exc)


def broadcast_live(restro_slug, payload):
    threading.Thread(target=_send_channel_payload, args=(restro_slug, payload), daemon=True).start()


def broadcast_after_commit(restro_slug, payload):
    conn = transaction.get_connection()
    if conn.in_atomic_block:
        transaction.on_commit(lambda: broadcast_live(restro_slug, payload))
    else:
        broadcast_live(restro_slug, payload)


def parse_customizations_input(raw_value):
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


def get_best_waitlist_match(restaurant, table):
    waiting = WaitlistEntry.objects.filter(
        restaurant=restaurant,
        status="WAITING",
        party_size__lte=table.capacity,
    ).order_by("created_at", "id")
    return waiting.first()


def estimate_wait_minutes(tables):
    if tables.filter(status="AVAILABLE").exists():
        return 0
    if tables.filter(status="BILL").exists():
        return 5
    if tables.filter(status="EATING").exists():
        return 12
    if tables.filter(status="PREPARING").exists():
        return 15
    return 20 if tables.exists() else 0


def sync_table_status_from_orders(restaurant, table):
    active_orders = table.orders.filter(restaurant=restaurant).exclude(status="PAID")
    if ServiceAlert.objects.filter(restaurant=restaurant, table=table, is_resolved=False).exists():
        target = "HELP"
    elif active_orders.filter(status="PAYMENT_PENDING").exists():
        target = "BILL"
    elif active_orders.filter(status__in=["READY", "SERVED"]).exists():
        target = "EATING"
    elif active_orders.filter(status="PREPARING").exists():
        target = "PREPARING"
    elif active_orders.exists():
        target = "ORDERING"
    else:
        target = "AVAILABLE"

    if table.status != target:
        table.status = target
        table.save(update_fields=["status"])
    return target


def get_table_session_epoch(restaurant_slug, table_slug):
    key = f"table_epoch:{restaurant_slug}:{table_slug}"
    epoch = cache.get(key)
    if epoch is None:
        epoch = 1
        cache.set(key, epoch, timeout=SESSION_EPOCH_TTL)
    try:
        return int(epoch)
    except (ValueError, TypeError):
        return 1


def get_table_active_session_token(restaurant_slug, table_slug, epoch=None):
    if epoch is None:
        epoch = get_table_session_epoch(restaurant_slug, table_slug)
    key = f"table_session_token:{restaurant_slug}:{table_slug}:{epoch}"
    return cache.get(key)


def set_table_active_session_token(restaurant_slug, table_slug, epoch, token):
    key = f"table_session_token:{restaurant_slug}:{table_slug}:{epoch}"
    cache.set(key, token, timeout=SESSION_EPOCH_TTL)


def bump_table_session_epoch(restaurant_slug, table_slug):
    key = f"table_epoch:{restaurant_slug}:{table_slug}"
    current = get_table_session_epoch(restaurant_slug, table_slug)
    new_epoch = current + 1
    cache.set(key, new_epoch, timeout=SESSION_EPOCH_TTL)
    cache.delete(f"table_session_token:{restaurant_slug}:{table_slug}:{new_epoch}")
    return new_epoch


def record_loyalty_settlement(restaurant, orders):
    spend_by_phone = {}
    for order in orders:
        phone = normalize_phone(order.loyalty_phone)
        if not phone:
            continue
        net_sub = order_net_subtotal(order)
        order_total = net_sub + compute_gst_amount(net_sub, restaurant) + (order.tip_amount or Decimal("0.00"))
        spend_by_phone[phone] = spend_by_phone.get(phone, Decimal("0.00")) + order_total

    for phone, spent in spend_by_phone.items():
        earned_points = int((spent // Decimal("10.00")))
        member, created = LoyaltyMember.objects.select_for_update().get_or_create(
            restaurant=restaurant,
            phone=phone,
            defaults={
                "points_balance": earned_points,
                "total_points_earned": earned_points,
                "visit_count": 1,
                "total_spent": spent,
            },
        )
        if not created:
            member.visit_count = (member.visit_count or 0) + 1
            member.total_spent = (member.total_spent or Decimal("0.00")) + spent
            member.points_balance = (member.points_balance or 0) + earned_points
            member.total_points_earned = (member.total_points_earned or 0) + earned_points
            member.save(update_fields=["visit_count", "total_spent", "points_balance", "total_points_earned", "updated_at"])


def settle_table_orders(restaurant, table, unpaid_orders, payment_method="CASH", payment_ref=None):
    now_ts = timezone.now()
    has_rzp_field = any(f.name == "razorpay_payment_id" for f in Order._meta.fields)
    for order in unpaid_orders:
        order.status = "PAID"
        order.settled_at = now_ts
        update_fields = ["status", "settled_at"]
        if not order.payment_method:
            order.payment_method = payment_method
            update_fields.append("payment_method")
        if has_rzp_field and payment_ref and not getattr(order, "razorpay_payment_id", None):
            setattr(order, "razorpay_payment_id", payment_ref)
            update_fields.append("razorpay_payment_id")
        order.save(update_fields=update_fields)

    record_loyalty_settlement(restaurant, unpaid_orders)

    ServiceAlert.objects.filter(restaurant=restaurant, table=table, is_resolved=False).update(is_resolved=True)
    table.status = "AVAILABLE"
    table.save(update_fields=["status"])
    next_family = get_best_waitlist_match(restaurant, table)
    return f"{next_family.guest_name} ({next_family.party_size} pax)" if next_family else None


def build_upsell_catalog(restaurant, menu_items):
    items_list = list(menu_items)
    by_id = {it.id: it for it in items_list}
    paired_categories = {
        "ESPRESSO": ["BAKERY", "PASTRIES", "COMBOS"],
        "COLD_BREW": ["BAKERY", "PASTRIES", "COMBOS"],
        "TEA_MATCHA": ["BAKERY", "PASTRIES"],
        "BAKERY": ["ESPRESSO", "COLD_BREW", "TEA_MATCHA"],
        "PASTRIES": ["ESPRESSO", "COLD_BREW", "TEA_MATCHA"],
        "COMBOS": ["COLD_BREW", "PASTRIES"],
    }
    catalog = {}
    for item in items_list:
        explicit = [u for u in item.upsell_items.all() if u.is_available and u.id != item.id]
        suggestions = explicit[:3]
        if len(suggestions) < 2:
            preferred_cats = paired_categories.get(item.category, ["BAKERY", "PASTRIES"])
            for cat in preferred_cats:
                for cand in items_list:
                    if cand.id != item.id and cand.category == cat and all(s.id != cand.id for s in suggestions):
                        suggestions.append(cand)
                        if len(suggestions) >= 2:
                            break
                if len(suggestions) >= 2:
                    break
        if len(suggestions) < 2:
            for cand in items_list:
                if cand.id != item.id and all(s.id != cand.id for s in suggestions):
                    suggestions.append(cand)
                    if len(suggestions) >= 2:
                        break
        catalog[str(item.id)] = [
            {"id": s.id, "name": s.name, "price": float(s.price), "category": s.category}
            for s in suggestions[:2]
            if s.id in by_id
        ]
    return catalog


def base_context(restaurant):
    rzp_key_id, _ = get_razorpay_credentials()
    return {
        "brand_name": getattr(settings, "BRAND_NAME", "AVEGA"),
        "venue_label": "Cafe",
        "restaurant": restaurant,
        "restro_slug": restaurant.slug,
        "restaurant_name": restaurant.name,
        "restaurant_upi_id": restaurant.upi_id or "cafe@upi",
        "gst_percent": restaurant.gst_percent,
        "enforce_geofence": restaurant.enforce_geofence,
        "razorpay_key_id": rzp_key_id,
        "razorpay_enabled": bool(rzp_key_id),
    }


def platform_home(request):
    brand = getattr(settings, "BRAND_NAME", "AVEGA")
    restaurants = Restaurant.objects.filter(is_active=True)
    if restaurants.count() == 1:
        first = restaurants.first()
        first_table = first.tables.first()
        if first_table:
            return redirect("customer_menu", restro_slug=first.slug, table_slug=first_table.slug)
        return redirect("customer_waitlist", restro_slug=first.slug)
    return HttpResponse(
        f"<h2>{brand} Multi-Cafe Platform</h2><ul>"
        + "".join(
            f'<li><strong>{r.name}</strong> — <a href="/{r.slug}/waitlist/">Waitlist</a> | '
            f'<a href="/{r.slug}/staff/manager/">Manager</a> | <a href="/{r.slug}/kds/">Barista KDS</a></li>'
            for r in restaurants
        )
        + "</ul>"
    )


def customer_waitlist(request, restro_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    session_key = f"waitlist_ticket_{restaurant.slug}"

    if request.GET.get("new") == "1":
        request.session.pop(session_key, None)
        return redirect("customer_waitlist", restro_slug=restaurant.slug)

    entry = None
    session_ticket_id = request.session.get(session_key)

    if request.method == "POST":
        if session_ticket_id:
            existing_session_entry = WaitlistEntry.objects.filter(
                id=session_ticket_id,
                restaurant=restaurant,
                status="WAITING",
            ).first()
            if existing_session_entry:
                return redirect("customer_waitlist", restro_slug=restaurant.slug)

        if is_rate_limited(request, f"waitlist_join:{restaurant.slug}", limit=5, window_secs=120):
            return JsonResponse({"error": "Too many waitlist requests. Please wait a minute."}, status=429)

        guest_name = request.POST.get("guest_name", "").strip()[:100]
        phone = request.POST.get("phone", "").strip()[:20]
        party_size = safe_int(request.POST.get("party_size"), default=2, min_val=1, max_val=20)
        if guest_name:
            recent_cutoff = timezone.now() - timezone.timedelta(minutes=5)
            dup_qs = WaitlistEntry.objects.filter(
                restaurant=restaurant,
                status="WAITING",
                guest_name__iexact=guest_name,
                party_size=party_size,
                created_at__gte=recent_cutoff,
            )
            if phone:
                dup_qs = dup_qs.filter(phone=phone)

            existing_dup = dup_qs.first()
            if existing_dup:
                request.session[session_key] = existing_dup.id
                return redirect("customer_waitlist", restro_slug=restaurant.slug)

            with transaction.atomic():
                entry = WaitlistEntry.objects.create(
                    restaurant=restaurant,
                    guest_name=guest_name,
                    phone=phone,
                    party_size=party_size,
                )
                broadcast_after_commit(restaurant.slug, {
                    "event": "WAITLIST_UPDATE",
                    "action": "ADDED",
                    "guest": entry.guest_name,
                    "party_size": entry.party_size,
                })
            request.session[session_key] = entry.id
            return redirect("customer_waitlist", restro_slug=restaurant.slug)

    if session_ticket_id:
        candidate = (
            WaitlistEntry.objects.select_related("assigned_table")
            .filter(id=session_ticket_id, restaurant=restaurant)
            .first()
        )
        if candidate:
            if candidate.status == "CANCELLED":
                request.session.pop(session_key, None)
            elif candidate.status == "SEATED" and (
                not candidate.assigned_table or candidate.assigned_table.status == "AVAILABLE"
            ):
                request.session.pop(session_key, None)
            else:
                entry = candidate

    waiting_list = list(WaitlistEntry.objects.filter(restaurant=restaurant, status="WAITING").order_by("created_at", "id"))
    queue_position = None
    if entry and entry.status == "WAITING":
        for idx, item in enumerate(waiting_list, start=1):
            if item.id == entry.id:
                queue_position = idx
                break

    tables = DiningTable.objects.filter(restaurant=restaurant)
    ctx = base_context(restaurant)
    ctx.update({
        "entry": entry,
        "queue_position": queue_position,
        "total_waiting": len(waiting_list),
        "est_wait_mins": estimate_wait_minutes(tables),
    })
    return render(request, "customer/waitlist.html", ctx)


def customer_menu(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    table = get_object_or_404(DiningTable, restaurant=restaurant, slug=table_slug)

    current_epoch = get_table_session_epoch(restaurant.slug, table.slug)
    sess_epoch_key = f"dining_epoch:{restaurant.slug}:{table.slug}"
    sess_token_key = f"dining_session_token:{restaurant.slug}:{table.slug}"

    active_orders_qs = table.orders.filter(restaurant=restaurant).exclude(status="PAID")
    has_active_orders = active_orders_qs.exists()
    active_table_token = get_table_active_session_token(restaurant.slug, table.slug, current_epoch)

    user_epoch = request.session.get(sess_epoch_key)
    user_token = request.session.get(sess_token_key)
    scanned_qr = request.GET.get("qr") == "1"

    session_ended = False

    if scanned_qr:
        if not active_table_token:
            active_table_token = uuid.uuid4().hex
            set_table_active_session_token(restaurant.slug, table.slug, current_epoch, active_table_token)
        user_token = active_table_token
        request.session[sess_token_key] = user_token
        request.session[sess_epoch_key] = current_epoch
        session_ended = False
    else:
        if user_epoch == current_epoch and active_table_token and user_token == active_table_token:
            session_ended = False
        elif (
            user_epoch is None
            and not user_token
            and current_epoch == 1
            and not active_table_token
            and not has_active_orders
        ):
            active_table_token = uuid.uuid4().hex
            set_table_active_session_token(restaurant.slug, table.slug, current_epoch, active_table_token)
            user_token = active_table_token
            request.session[sess_token_key] = user_token
            request.session[sess_epoch_key] = current_epoch
            session_ended = False
        else:
            session_ended = True

    menu_items = list(MenuItem.objects.filter(restaurant=restaurant, is_available=True).prefetch_related("upsell_items"))
    featured_items = [m for m in menu_items if m.is_featured][:6] or menu_items[:5]
    upsell_map = build_upsell_catalog(restaurant, menu_items)

    promo_combos = []
    for combo in PromoCombo.objects.filter(restaurant=restaurant, is_active=True).prefetch_related("items"):
        c_items = [it for it in combo.items.all() if it.is_available]
        if c_items:
            reg = sum((it.price for it in c_items), Decimal("0.00"))
            sav = max(Decimal("0.00"), reg - combo.combo_price)
            payload_list = [
                {"id": it.id, "name": it.name, "price": float(it.price), "qty": 1}
                for it in c_items
            ]
            promo_combos.append({
                "id": combo.id,
                "title": combo.title,
                "description": combo.description,
                "combo_price": combo.combo_price,
                "regular_price": reg,
                "savings": sav,
                "items_payload": json.dumps(payload_list),
                "item_names": ", ".join(it.name for it in c_items),
            })

    ctx = base_context(restaurant)
    ctx.update({
        "table": table,
        "menu_items": menu_items,
        "featured_items": featured_items,
        "upsell_catalog_json": json.dumps(upsell_map),
        "promo_combos": promo_combos,
        "active_orders": active_orders_qs,
        "session_epoch": current_epoch,
        "dining_session_token": user_token if not session_ended else "",
        "session_ended": session_ended,
    })
    return render(request, "customer/menu.html", ctx)


def customer_checkout(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    table = get_object_or_404(DiningTable, restaurant=restaurant, slug=table_slug)
    unpaid_orders = list(
        table.orders.filter(restaurant=restaurant)
        .exclude(status="PAID")
        .prefetch_related("items__menu_item")
        .order_by("created_at")
    )

    settled_orders = []
    settled_subtotal = Decimal("0.00")
    settled_discount = Decimal("0.00")
    settled_gst = Decimal("0.00")
    settled_tip = Decimal("0.00")
    settled_grand = Decimal("0.00")
    settled_method = "UPI"
    settled_at = None
    existing_feedback = None

    if not unpaid_orders:
        latest_paid = (
            table.orders.filter(restaurant=restaurant, status="PAID")
            .prefetch_related("items__menu_item")
            .order_by("-settled_at", "-created_at")
            .first()
        )
        if latest_paid:
            anchor_dt = latest_paid.settled_at or latest_paid.created_at
            cutoff = anchor_dt - timezone.timedelta(hours=3)
            settled_orders = list(
                table.orders.filter(
                    restaurant=restaurant,
                    status="PAID",
                    created_at__gte=cutoff,
                )
                .prefetch_related("items__menu_item")
                .order_by("created_at")
            )
            settled_subtotal = sum((order_net_subtotal(o) for o in settled_orders), Decimal("0.00"))
            settled_discount = sum((o.discount_amount or Decimal("0.00") for o in settled_orders), Decimal("0.00"))
            settled_gst = compute_gst_amount(settled_subtotal, restaurant)
            settled_tip = sum((o.tip_amount for o in settled_orders), Decimal("0.00"))
            settled_grand = settled_subtotal + settled_gst + settled_tip
            settled_method = latest_paid.payment_method or "UPI"
            settled_at = anchor_dt

            previous_paid = (
                table.orders.filter(restaurant=restaurant, status="PAID", id__lt=settled_orders[0].id)
                .order_by("-settled_at", "-created_at")
                .first()
            ) if settled_orders else None
            fb_qs = CustomerFeedback.objects.filter(
                restaurant=restaurant,
                table=table,
                created_at__gte=settled_orders[0].created_at,
                created_at__lte=anchor_dt + timezone.timedelta(hours=2),
            )
            if previous_paid and previous_paid.settled_at:
                fb_qs = fb_qs.filter(created_at__gt=previous_paid.settled_at)
            existing_feedback = fb_qs.order_by("-created_at").first()

    subtotal = sum((order_net_subtotal(o) for o in unpaid_orders), Decimal("0.00"))
    discount_total = sum((o.discount_amount or Decimal("0.00") for o in unpaid_orders), Decimal("0.00"))
    gst_amount = compute_gst_amount(subtotal, restaurant)
    bill_with_gst = subtotal + gst_amount
    tip_total = sum((o.tip_amount for o in unpaid_orders), Decimal("0.00"))
    has_unserved = any(o.status in UNSERVED_ORDER_STATUSES for o in unpaid_orders)
    is_payment_pending = bool(unpaid_orders) and any(o.status == "PAYMENT_PENDING" for o in unpaid_orders)
    is_bill_approved = bool(unpaid_orders) and all(o.bill_approved for o in unpaid_orders)
    can_pay = bool(unpaid_orders) and not has_unserved and is_bill_approved and not is_payment_pending

    pending_method = ""
    if is_payment_pending:
        first_pending = next((o for o in unpaid_orders if o.status == "PAYMENT_PENDING"), None)
        pending_method = first_pending.payment_method if first_pending else "UPI"

    ctx = base_context(restaurant)
    ctx.update({
        "table": table,
        "orders": unpaid_orders,
        "subtotal": subtotal,
        "discount_total": discount_total,
        "gst_amount": gst_amount,
        "bill_with_gst": bill_with_gst,
        "tip_total": tip_total,
        "grand_total": bill_with_gst + tip_total,
        "can_pay": can_pay,
        "has_unserved": has_unserved,
        "is_bill_approved": is_bill_approved,
        "is_payment_pending": is_payment_pending,
        "pending_method": pending_method,
        "settled_orders": settled_orders,
        "settled_subtotal": settled_subtotal,
        "settled_discount": settled_discount,
        "settled_gst": settled_gst,
        "settled_tip": settled_tip,
        "settled_grand": settled_grand,
        "settled_method": settled_method,
        "settled_at": settled_at,
        "existing_feedback": existing_feedback,
    })
    return render(request, "customer/checkout.html", ctx)


def api_loyalty_lookup(request, restro_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    if is_rate_limited(request, f"loyalty_lookup:{restaurant.slug}", limit=20, window_secs=60):
        return JsonResponse({"error": "Too many lookup requests. Please try again shortly."}, status=429)

    raw_phone = request.GET.get("phone") or (
        (parse_json_body(request) or {}).get("phone") if request.method == "POST" else ""
    )
    phone = normalize_phone(raw_phone)
    if not phone or len(phone) < 7:
        return JsonResponse({"error": "Please provide a valid phone number."}, status=400)

    suffix = phone[-10:]
    member = (
        LoyaltyMember.objects.filter(restaurant=restaurant, phone=phone).first()
        or LoyaltyMember.objects.filter(restaurant=restaurant, phone__endswith=suffix).first()
    )

    if member is not None:
        return JsonResponse({
            "found": True,
            "phone": member.phone,
            "guest_name": member.guest_name or "",
            "points_balance": member.points_balance,
            "total_points_earned": member.total_points_earned,
            "visit_count": member.visit_count,
            "total_spent": f"{(member.total_spent or Decimal('0.00')):.2f}",
        })

    visits_count = WaitlistEntry.objects.filter(restaurant=restaurant, phone__endswith=suffix).count()
    latest_guest = (
        WaitlistEntry.objects.filter(restaurant=restaurant, phone__endswith=suffix)
        .order_by("-created_at")
        .values_list("guest_name", flat=True)
        .first()
    )
    return JsonResponse({
        "found": visits_count > 0,
        "phone": phone,
        "guest_name": latest_guest or "",
        "points_balance": 0,
        "total_points_earned": 0,
        "visit_count": visits_count,
        "total_spent": "0.00",
    })


@require_POST
def api_submit_feedback(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    table = get_object_or_404(DiningTable, restaurant=restaurant, slug=table_slug)
    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    rating = safe_int(data.get("rating"), default=5, min_val=1, max_val=5)
    valid_tags = {c[0] for c in CustomerFeedback.ISSUE_CHOICES}
    issue_tag = str(data.get("issue_tag", "NONE")).upper()
    if issue_tag not in valid_tags:
        issue_tag = "NONE"
    comment = str(data.get("comment", "")).strip()[:300]

    with transaction.atomic():
        fb = CustomerFeedback.objects.create(
            restaurant=restaurant,
            table=table,
            rating=rating,
            issue_tag=issue_tag,
            comment=comment,
        )
        if rating <= 3 or issue_tag != "NONE":
            broadcast_after_commit(restaurant.slug, {
                "event": "CUSTOMER_FEEDBACK",
                "table": table.number,
                "rating": rating,
                "issue_tag": fb.get_issue_tag_display(),
                "comment": comment,
            })
    return JsonResponse({"ok": True, "rating": rating, "issue_tag": fb.get_issue_tag_display()})


@restaurant_staff_required(require_manager=False)
def kitchen_display(request, restro_slug):
    restaurant = request.restaurant
    active_orders = Order.objects.filter(
        restaurant=restaurant, status__in=["PENDING", "PREPARING"]
    ).prefetch_related("items__menu_item", "table")
    ctx = base_context(restaurant)
    ctx["orders"] = active_orders
    return render(request, "kitchen/kds.html", ctx)


@restaurant_staff_required(require_manager=False)
def staff_floor_map(request, restro_slug):
    restaurant = request.restaurant
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add_waitlist":
            guest_name = request.POST.get("guest_name", "").strip()[:100]
            phone = request.POST.get("phone", "").strip()[:20]
            party_size = safe_int(request.POST.get("party_size"), default=2, min_val=1, max_val=20)
            notes = request.POST.get("notes", "").strip()[:150]
            if guest_name:
                with transaction.atomic():
                    entry = WaitlistEntry.objects.create(
                        restaurant=restaurant,
                        guest_name=guest_name,
                        phone=phone,
                        party_size=party_size,
                        notes=notes,
                    )
                    broadcast_after_commit(restaurant.slug, {
                        "event": "WAITLIST_UPDATE",
                        "action": "ADDED",
                        "guest": entry.guest_name,
                        "party_size": entry.party_size,
                    })
            return redirect("staff_floor_map", restro_slug=restaurant.slug)

        elif action == "seat_waitlist":
            entry = get_object_or_404(WaitlistEntry, id=request.POST.get("entry_id"), restaurant=restaurant)
            table_id = request.POST.get("table_id")
            if table_id:
                with transaction.atomic():
                    table = get_object_or_404(
                        DiningTable.objects.select_for_update(),
                        id=table_id,
                        restaurant=restaurant,
                    )
                    entry.status = "SEATED"
                    entry.assigned_table = table
                    entry.save(update_fields=["status", "assigned_table"])

                    table.status = "ORDERING"
                    table.save(update_fields=["status"])
                    broadcast_after_commit(restaurant.slug, {
                        "event": "TABLE_UPDATE",
                        "table": table.number,
                        "status": "ORDERING",
                    })
                    broadcast_after_commit(restaurant.slug, {"event": "WAITLIST_UPDATE", "action": "SEATED"})
                bump_table_session_epoch(restaurant.slug, table.slug)
            return redirect("staff_floor_map", restro_slug=restaurant.slug)

        elif action == "cancel_waitlist":
            entry = get_object_or_404(WaitlistEntry, id=request.POST.get("entry_id"), restaurant=restaurant)
            with transaction.atomic():
                entry.status = "CANCELLED"
                entry.save(update_fields=["status"])
                broadcast_after_commit(restaurant.slug, {"event": "WAITLIST_UPDATE", "action": "CANCELLED"})
            return redirect("staff_floor_map", restro_slug=restaurant.slug)

    tables = DiningTable.objects.filter(restaurant=restaurant)
    available_tables = tables.filter(status="AVAILABLE")
    waitlist = WaitlistEntry.objects.filter(restaurant=restaurant, status="WAITING").order_by("created_at", "id")
    alerts = ServiceAlert.objects.filter(restaurant=restaurant, is_resolved=False).select_related("table")
    paid_orders = list(Order.objects.filter(restaurant=restaurant, status="PAID"))
    total_revenue = sum(
        (order_net_subtotal(o) + compute_gst_amount(order_net_subtotal(o), restaurant) + o.tip_amount for o in paid_orders),
        Decimal("0.00"),
    )

    ctx = base_context(restaurant)
    ctx.update({
        "tables": tables,
        "available_tables": available_tables,
        "waitlist": waitlist,
        "est_wait_mins": estimate_wait_minutes(tables),
        "alerts": alerts,
        "total_revenue": total_revenue,
        "total_orders": len(paid_orders),
    })
    return render(request, "staff/floor_map.html", ctx)


@restaurant_staff_required(require_manager=False)
def qr_print_sheet(request, restro_slug):
    restaurant = request.restaurant
    tables = DiningTable.objects.filter(restaurant=restaurant)
    qr_cards = []
    for table in tables:
        table_url = request.build_absolute_uri(f"/{restaurant.slug}/t/{table.slug}/?qr=1")
        img = qrcode.make(table_url, image_factory=qrcode.image.svg.SvgPathImage)
        stream = io.BytesIO()
        img.save(stream)
        qr_cards.append({
            "number": table.number,
            "slug": table.slug,
            "url": table_url,
            "svg": stream.getvalue().decode("utf-8"),
        })

    waitlist_url = request.build_absolute_uri(f"/{restaurant.slug}/waitlist/")
    wl_img = qrcode.make(waitlist_url, image_factory=qrcode.image.svg.SvgPathImage)
    wl_stream = io.BytesIO()
    wl_img.save(wl_stream)

    ctx = base_context(restaurant)
    ctx["qr_cards"] = qr_cards
    ctx["waitlist_qr"] = {
        "url": waitlist_url,
        "svg": wl_stream.getvalue().decode("utf-8"),
    }
    return render(request, "staff/qr_sheet.html", ctx)


@require_POST
def api_place_order(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    if is_rate_limited(request, f"order:{restaurant.slug}:{table_slug}", limit=12, window_secs=60):
        return JsonResponse({"error": "Too many orders submitted. Please wait a moment."}, status=429)

    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    current_epoch = get_table_session_epoch(restaurant.slug, table_slug)
    active_table_token = get_table_active_session_token(restaurant.slug, table_slug, current_epoch)
    sess_epoch_key = f"dining_epoch:{restaurant.slug}:{table_slug}"
    sess_token_key = f"dining_session_token:{restaurant.slug}:{table_slug}"
    user_epoch = request.session.get(sess_epoch_key)
    user_token = request.session.get(sess_token_key) or str(data.get("session_token") or "").strip()

    if (
        not active_table_token
        or user_token != active_table_token
        or (user_epoch is not None and user_epoch != current_epoch)
    ):
        return JsonResponse(
            {"error": "This cafe session has ended. Please scan the table QR code again to start a new order."},
            status=403,
        )

    if restaurant.enforce_geofence and restaurant.latitude is not None and restaurant.longitude is not None:
        user_lat = data.get("lat")
        user_lon = data.get("lon")
        if user_lat is None or user_lon is None:
            return JsonResponse({"error": "Location permission is required to place a cafe order."}, status=403)
        try:
            dist = calculate_distance_meters(
                restaurant.latitude,
                restaurant.longitude,
                float(user_lat),
                float(user_lon),
            )
        except (ValueError, TypeError):
            return JsonResponse({"error": "Invalid location coordinates."}, status=400)
        if dist > restaurant.geofence_radius_meters:
            return JsonResponse(
                {"error": f"You are {int(dist)}m away. Please order from inside the cafe."},
                status=403,
            )

    items_data = data.get("items", [])
    if not isinstance(items_data, list) or not items_data or len(items_data) > 100:
        return JsonResponse({"error": "Cart is empty or invalid."}, status=400)

    loyalty_phone = normalize_phone(data.get("loyalty_phone") or data.get("phone"))
    allowed_spices = {"Mild", "Medium", "Spicy", "Regular", "Hot", "Iced"}
    combo_map = {
        c.id: c
        for c in PromoCombo.objects.filter(restaurant=restaurant, is_active=True).prefetch_related("items")
    }

    candidate_item_ids = []
    for entry in items_data:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id", entry.get("item_id"))
        if raw_id is not None:
            candidate_item_ids.append(safe_int(raw_id, default=0, min_val=0, max_val=999999))
        combo_id = safe_int(entry.get("combo_id"), default=0, min_val=0, max_val=999999)
        if combo_id and combo_id in combo_map:
            candidate_item_ids.extend(it.id for it in combo_map[combo_id].items.all() if it.is_available)

    menu_map = MenuItem.objects.filter(restaurant=restaurant, id__in=candidate_item_ids, is_available=True).in_bulk()

    with transaction.atomic():
        table = get_object_or_404(
            DiningTable.objects.select_for_update(),
            restaurant=restaurant,
            slug=table_slug,
        )

        order = Order.objects.create(
            restaurant=restaurant,
            table=table,
            status="PENDING",
            bill_approved=False,
            loyalty_phone=loyalty_phone,
        )
        total = Decimal("0.00")
        combo_discount = Decimal("0.00")
        serialized_items = []
        ordered_item_ids_for_combo = []

        for entry in items_data:
            if not isinstance(entry, dict):
                continue

            entry_type = str(entry.get("type", entry.get("item_type", ""))).lower()
            combo_id = safe_int(entry.get("combo_id"), default=0, min_val=0, max_val=999999)
            if not combo_id and entry_type == "combo":
                combo_id = safe_int(entry.get("id"), default=0, min_val=0, max_val=999999)

            qty = safe_int(entry.get("qty", 1), default=1, min_val=1, max_val=500)
            spice = str(entry.get("spice", "Regular"))
            if spice not in allowed_spices:
                spice = "Regular"
            portion = str(entry.get("portion", "Regular"))[:20]
            guest_note = str(entry.get("notes", "")).strip()[:200]
            is_upsell = bool(entry.get("is_upsell", False))

            if combo_id and combo_id in combo_map:
                combo = combo_map[combo_id]
                c_items = [it for it in combo.items.all() if it.is_available]
                if not c_items:
                    continue
                combo_note = f"Combo: {combo.title}" + (f" ({guest_note})" if guest_note else "")
                regular_bundle_total = Decimal("0.00")
                for c_item in c_items:
                    order_item = OrderItem.objects.create(
                        order=order,
                        menu_item=c_item,
                        quantity=qty,
                        spice_level=spice,
                        portion=portion,
                        selected_customizations=[],
                        notes=combo_note[:200],
                        is_upsell=False,
                    )
                    line_reg = order_item.subtotal()
                    regular_bundle_total += line_reg
                    total += line_reg
                    for _ in range(qty):
                        ordered_item_ids_for_combo.append(c_item.id)
                    serialized_items.append({
                        "name": f"{c_item.name} [{combo.title}]",
                        "qty": qty,
                        "spice": spice,
                        "portion": portion,
                        "customizations": [],
                        "notes": combo_note[:200],
                        "station": c_item.station,
                    })
                target_bundle_total = combo.combo_price * Decimal(qty)
                if target_bundle_total > Decimal("0.00") and regular_bundle_total > target_bundle_total:
                    combo_discount += regular_bundle_total - target_bundle_total
                continue

            raw_item_id = entry.get("id", entry.get("item_id"))
            if raw_item_id is None:
                continue
            item_id = safe_int(raw_item_id, default=0, min_val=0, max_val=999999)
            menu_item = menu_map.get(item_id)
            if not menu_item:
                continue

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
                is_upsell=is_upsell,
            )
            total += order_item.subtotal()
            for _ in range(qty):
                ordered_item_ids_for_combo.append(menu_item.id)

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

        if combo_discount == Decimal("0.00"):
            remaining_ids = list(ordered_item_ids_for_combo)
            for combo in combo_map.values():
                req_ids = [it.id for it in combo.items.all() if it.is_available]
                if not req_ids or combo.combo_price <= Decimal("0.00"):
                    continue
                while all(rid in remaining_ids for rid in req_ids):
                    for rid in req_ids:
                        remaining_ids.remove(rid)
                    sav = combo.savings_amount()
                    if sav > Decimal("0.00"):
                        combo_discount += sav

        if combo_discount >= total:
            combo_discount = max(Decimal("0.00"), total - Decimal("1.00"))

        order.total_amount = total
        order.discount_amount = combo_discount
        order.save(update_fields=["total_amount", "discount_amount"])

        if table.status not in ("PREPARING", "EATING", "BILL", "HELP"):
            table.status = "ORDERING"
            table.save(update_fields=["status"])

        broadcast_after_commit(restaurant.slug, {
            "event": "NEW_ORDER",
            "order_id": order.id,
            "token_number": order.token_number,
            "table": table.number,
            "items": serialized_items,
        })
        broadcast_after_commit(restaurant.slug, {
            "event": "TABLE_UPDATE",
            "table": table.number,
            "status": table.status,
        })

    return JsonResponse({"ok": True, "order_id": order.id, "token_number": order.token_number})


@require_POST
def api_call_waiter(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    if is_rate_limited(request, f"alert:{restaurant.slug}:{table_slug}", limit=6, window_secs=60):
        return JsonResponse({"error": "Alert already sent. Barista team will assist you shortly."}, status=429)

    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    valid_types = {choice[0] for choice in ServiceAlert.ALERT_TYPES}
    alert_type = str(data.get("alert_type", "WAITER")).upper()
    if alert_type not in valid_types:
        alert_type = "WAITER"

    with transaction.atomic():
        table = get_object_or_404(
            DiningTable.objects.select_for_update(),
            restaurant=restaurant,
            slug=table_slug,
        )
        alert = ServiceAlert.objects.create(restaurant=restaurant, table=table, alert_type=alert_type)
        new_status = "BILL" if alert_type == "BILL" else "HELP"
        table.status = new_status
        table.save(update_fields=["status"])

        broadcast_after_commit(restaurant.slug, {
            "event": "WAITER_ALERT",
            "alert_id": alert.id,
            "table": table.number,
            "alert_type": alert.get_alert_type_display(),
            "status": new_status,
        })
    return JsonResponse({"ok": True})


@require_POST
@restaurant_staff_required(require_manager=False, json_response=True)
def api_update_order_status(request, restro_slug, order_id):
    restaurant = request.restaurant
    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    valid_statuses = {choice[0] for choice in Order.STATUS_CHOICES}
    new_status = str(data.get("status", "SERVED")).upper()
    if new_status not in valid_statuses:
        return JsonResponse({"error": "Invalid order status."}, status=400)

    est_mins = data.get("estimated_mins")
    with transaction.atomic():
        order = get_object_or_404(
            Order.objects.select_related("table").select_for_update(),
            id=order_id,
            restaurant=restaurant,
        )
        order.status = new_status
        update_fields = ["status"]

        if new_status == "PREPARING":
            order.prep_started_at = timezone.now()
            update_fields.append("prep_started_at")
            order.estimated_mins = safe_int(est_mins, default=8, min_val=1, max_val=180)
            update_fields.append("estimated_mins")

        order.save(update_fields=update_fields)

        table = DiningTable.objects.select_for_update().get(id=order.table.id)
        new_table_status = sync_table_status_from_orders(restaurant, table)

        broadcast_after_commit(restaurant.slug, {
            "event": "TABLE_UPDATE",
            "table": table.number,
            "status": new_table_status,
        })

        broadcast_after_commit(restaurant.slug, {
            "event": "ORDER_STATUS",
            "order_id": order.id,
            "token_number": order.token_number,
            "table": table.number,
            "status": order.status,
            "status_display": order.get_status_display(),
            "estimated_mins": order.estimated_mins,
            "prep_started_at": order.prep_started_at.isoformat() if order.prep_started_at else None,
        })

    return JsonResponse({
        "ok": True,
        "status": order.status,
        "estimated_mins": order.estimated_mins,
        "prep_started_at": order.prep_started_at.isoformat() if order.prep_started_at else None,
    })


@require_POST
@restaurant_staff_required(require_manager=False, json_response=True)
def api_delete_order(request, restro_slug, order_id):
    restaurant = request.restaurant
    with transaction.atomic():
        order = get_object_or_404(
            Order.objects.select_related("table").select_for_update(),
            id=order_id,
            restaurant=restaurant,
        )
        if order.status == "PAID":
            return JsonResponse({"error": "Cannot delete an already paid order."}, status=400)

        table = DiningTable.objects.select_for_update().get(id=order.table.id)
        deleted_order_id = order.id
        deleted_token = order.token_number
        deleted_tip = order.tip_amount or Decimal("0.00")
        order.delete()

        if deleted_tip > Decimal("0.00"):
            next_unpaid = (
                table.orders.filter(restaurant=restaurant)
                .exclude(status="PAID")
                .select_for_update()
                .order_by("created_at")
                .first()
            )
            if next_unpaid:
                next_unpaid.tip_amount = (next_unpaid.tip_amount or Decimal("0.00")) + deleted_tip
                next_unpaid.save(update_fields=["tip_amount"])

        new_table_status = sync_table_status_from_orders(restaurant, table)

        broadcast_after_commit(restaurant.slug, {
            "event": "ORDER_DELETED",
            "order_id": deleted_order_id,
            "token_number": deleted_token,
            "table": table.number,
        })
        broadcast_after_commit(restaurant.slug, {
            "event": "BILL_UPDATED",
            "table": table.number,
        })
        broadcast_after_commit(restaurant.slug, {
            "event": "TABLE_UPDATE",
            "table": table.number,
            "status": new_table_status,
        })

    return JsonResponse({"ok": True, "order_deleted": True})


@require_POST
@restaurant_staff_required(require_manager=False, json_response=True)
def api_delete_order_item(request, restro_slug, item_id):
    restaurant = request.restaurant
    with transaction.atomic():
        order_item = get_object_or_404(
            OrderItem.objects.select_related("order__table").select_for_update(),
            id=item_id,
            order__restaurant=restaurant,
        )
        order = Order.objects.select_for_update().get(id=order_item.order.id)
        if order.status == "PAID":
            return JsonResponse({"error": "Cannot modify an already paid order."}, status=400)

        table = DiningTable.objects.select_for_update().get(id=order.table.id)
        order_id = order.id
        token_number = order.token_number
        order_item.delete()
        remaining_items = list(order.items.select_related("menu_item").all())
        if not remaining_items:
            order.delete()
            order_deleted = True
            new_total = Decimal("0.00")
        else:
            order_deleted = False
            new_total = recalculate_order_total(order, remaining_items)

        new_table_status = sync_table_status_from_orders(restaurant, table)

        if order_deleted:
            broadcast_after_commit(restaurant.slug, {
                "event": "ORDER_DELETED",
                "order_id": order_id,
                "token_number": token_number,
                "table": table.number,
            })
        broadcast_after_commit(restaurant.slug, {
            "event": "BILL_UPDATED",
            "table": table.number,
            "order_id": order_id,
            "token_number": token_number,
        })
        broadcast_after_commit(restaurant.slug, {
            "event": "TABLE_UPDATE",
            "table": table.number,
            "status": new_table_status,
        })

    return JsonResponse({
        "ok": True,
        "order_deleted": order_deleted,
        "order_id": order_id,
        "new_total": f"{new_total:.2f}",
    })


@require_POST
@restaurant_staff_required(require_manager=False, json_response=True)
def api_resolve_alert(request, restro_slug, alert_id):
    restaurant = request.restaurant
    with transaction.atomic():
        alert = get_object_or_404(
            ServiceAlert.objects.select_related("table").select_for_update(),
            id=alert_id,
            restaurant=restaurant,
        )
        alert.is_resolved = True
        alert.save(update_fields=["is_resolved"])

        table = DiningTable.objects.select_for_update().get(id=alert.table.id)
        restored_status = sync_table_status_from_orders(restaurant, table)
        broadcast_after_commit(restaurant.slug, {
            "event": "TABLE_UPDATE",
            "table": table.number,
            "status": restored_status,
        })

    return JsonResponse({"ok": True})


@require_POST
def api_complete_payment(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    tip = safe_decimal(data.get("tip", 0), default=Decimal("0.00"), min_val=Decimal("0.00"), max_val=Decimal("50000.00"))
    split_count = safe_int(data.get("split_count", 1), default=1, min_val=1, max_val=50)
    method = str(data.get("payment_method", "UPI")).upper()
    if method not in {"UPI", "CARD", "CASH", "RAZORPAY"}:
        method = "UPI"

    if data.get("preview_only"):
        with transaction.atomic():
            table = get_object_or_404(DiningTable.objects.select_for_update(), restaurant=restaurant, slug=table_slug)
            unpaid = list(table.orders.filter(restaurant=restaurant).exclude(status="PAID").select_for_update().order_by("created_at"))
            if not unpaid:
                return JsonResponse({"error": "No unpaid orders to preview."}, status=400)
            for idx, order in enumerate(unpaid):
                order.split_count = split_count
                order.tip_amount = tip if idx == 0 else Decimal("0.00")
                order.save(update_fields=["split_count", "tip_amount"])

            broadcast_after_commit(restaurant.slug, {
                "event": "BILL_UPDATED",
                "table": table.number,
            })
        return JsonResponse({"ok": True, "preview": True})

    if is_rate_limited(request, f"pay:{restaurant.slug}:{table_slug}", limit=6, window_secs=60):
        return JsonResponse({"error": "Too many payment attempts. Please wait."}, status=429)

    with transaction.atomic():
        table = get_object_or_404(DiningTable.objects.select_for_update(), restaurant=restaurant, slug=table_slug)
        unpaid = list(table.orders.filter(restaurant=restaurant).exclude(status="PAID").select_for_update().order_by("created_at"))
        if not unpaid:
            return JsonResponse({"error": "No unpaid orders to settle."}, status=400)

        if any(o.status in UNSERVED_ORDER_STATUSES for o in unpaid):
            return JsonResponse(
                {"error": "Your order is still being prepared or hasn't been marked served yet."},
                status=400,
            )
        if any(not o.bill_approved for o in unpaid):
            return JsonResponse(
                {"error": "Waiting for the cafe manager to review and open your bill before payment."},
                status=403,
            )

        for idx, order in enumerate(unpaid):
            order.status = "PAYMENT_PENDING"
            order.payment_method = method
            order.split_count = split_count
            order.tip_amount = tip if idx == 0 else Decimal("0.00")
            order.save(update_fields=["status", "payment_method", "split_count", "tip_amount"])

        table.status = "BILL"
        table.save(update_fields=["status"])

        broadcast_after_commit(restaurant.slug, {
            "event": "PAYMENT_SUBMITTED",
            "table": table.number,
            "payment_method": method,
        })
        broadcast_after_commit(restaurant.slug, {
            "event": "TABLE_UPDATE",
            "table": table.number,
            "status": "BILL",
        })

    return JsonResponse({"ok": True, "pending_verification": True})


@require_POST
def api_razorpay_create_order(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    key_id, key_secret = get_razorpay_credentials()
    if not key_id or not key_secret:
        return JsonResponse({"error": "Razorpay is not configured on the server yet."}, status=503)

    if is_rate_limited(request, f"rzp_create:{restaurant.slug}:{table_slug}", limit=8, window_secs=60):
        return JsonResponse({"error": "Too many payment requests. Please wait a moment."}, status=429)

    table = get_object_or_404(DiningTable, restaurant=restaurant, slug=table_slug)
    unpaid = list(table.orders.filter(restaurant=restaurant).exclude(status="PAID").order_by("created_at"))
    if not unpaid:
        return JsonResponse({"error": "No unpaid orders for this table."}, status=400)

    if any(o.status in UNSERVED_ORDER_STATUSES for o in unpaid):
        return JsonResponse({"error": "Your order has not been served yet."}, status=400)
    if any(not o.bill_approved for o in unpaid):
        return JsonResponse({"error": "Waiting for manager to approve and open the bill."}, status=403)

    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    tip = safe_decimal(data.get("tip", 0), default=Decimal("0.00"), min_val=Decimal("0.00"), max_val=Decimal("50000.00"))
    split_count = safe_int(data.get("split_count", 1), default=1, min_val=1, max_val=50)

    subtotal = sum((order_net_subtotal(o) for o in unpaid), Decimal("0.00"))
    gst_amount = compute_gst_amount(subtotal, restaurant)
    grand_total = subtotal + gst_amount + tip

    if grand_total < Decimal("1.00"):
        return JsonResponse({"error": "Minimum online payment amount is ₹1.00."}, status=400)

    amount_paise = int((grand_total * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    receipt_ref = f"{restaurant.slug[:15]}_t{table.number}_{int(timezone.now().timestamp())}"[:40]

    rzp_payload = json.dumps({
        "amount": amount_paise,
        "currency": "INR",
        "receipt": receipt_ref,
        "notes": {
            "restaurant": restaurant.slug,
            "table": str(table.number),
            "split_count": str(split_count),
        },
    }).encode("utf-8")

    auth_token = base64.b64encode(f"{key_id}:{key_secret}".encode("utf-8")).decode("utf-8")
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders",
        data=rzp_payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Basic {auth_token}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            rzp_order = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="ignore")
        logger.error("Razorpay order creation failed (%s): %s", err.code, detail)
        return JsonResponse({"error": "Unable to initiate Razorpay payment. Check API keys."}, status=502)
    except Exception as exc:
        logger.error("Razorpay network error: %s", exc)
        return JsonResponse({"error": "Payment gateway connection timed out. Please try again."}, status=502)

    with transaction.atomic():
        locked_table = get_object_or_404(DiningTable.objects.select_for_update(), id=table.id, restaurant=restaurant)
        locked_unpaid = list(locked_table.orders.filter(restaurant=restaurant).exclude(status="PAID").select_for_update().order_by("created_at"))
        for idx, order in enumerate(locked_unpaid):
            order.split_count = split_count
            order.tip_amount = tip if idx == 0 else Decimal("0.00")
            order.save(update_fields=["split_count", "tip_amount"])

    return JsonResponse({
        "ok": True,
        "key_id": key_id,
        "razorpay_order_id": rzp_order.get("id"),
        "amount": amount_paise,
        "currency": "INR",
        "restaurant_name": restaurant.name,
        "table_number": table.number,
    })


@require_POST
def api_razorpay_verify(request, restro_slug, table_slug):
    restaurant = get_restaurant_or_404(restro_slug)
    _, key_secret = get_razorpay_credentials()
    if not key_secret:
        return JsonResponse({"error": "Razorpay is not configured on the server."}, status=503)

    data = parse_json_body(request)
    if data is None:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    rzp_order_id = str(data.get("razorpay_order_id", "")).strip()
    rzp_payment_id = str(data.get("razorpay_payment_id", "")).strip()
    rzp_signature = str(data.get("razorpay_signature", "")).strip()

    if not rzp_order_id or not rzp_payment_id or not rzp_signature:
        return JsonResponse({"error": "Incomplete Razorpay verification payload."}, status=400)

    expected_sig = hmac.new(
        key_secret.encode("utf-8"),
        f"{rzp_order_id}|{rzp_payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, rzp_signature):
        logger.warning("Invalid Razorpay signature for %s table %s", restaurant.slug, table_slug)
        return JsonResponse({"error": "Payment signature verification failed."}, status=400)

    settled_now = False
    table_number = None

    with transaction.atomic():
        table = get_object_or_404(DiningTable.objects.select_for_update(), restaurant=restaurant, slug=table_slug)
        table_number = table.number
        unpaid = list(table.orders.filter(restaurant=restaurant).exclude(status="PAID").select_for_update().order_by("created_at"))
        if unpaid:
            suggested_guest = settle_table_orders(
                restaurant,
                table,
                unpaid,
                payment_method="RAZORPAY",
                payment_ref=rzp_payment_id,
            )
            settled_now = True
            logger.info(
                "Razorpay payment %s (order %s) settled %s table %s",
                rzp_payment_id,
                rzp_order_id,
                restaurant.slug,
                table_number,
            )
            broadcast_after_commit(restaurant.slug, {
                "event": "TABLE_UPDATE",
                "table": table_number,
                "status": "AVAILABLE",
                "suggested_guest": suggested_guest,
            })
            broadcast_after_commit(restaurant.slug, {"event": "PAYMENT_CONFIRMED", "table": table_number})

    if settled_now:
        bump_table_session_epoch(restaurant.slug, table_slug)

    return JsonResponse({"ok": True, "paid": True, "payment_id": rzp_payment_id})


@restaurant_staff_required(require_manager=True)
def manager_dashboard(request, restro_slug):
    restaurant = request.restaurant
    base_url = request.build_absolute_uri("/").rstrip("/")
    message = None

    now = timezone.localtime(timezone.now())
    today_date = now.date()
    default_month_str = today_date.strftime("%Y-%m")
    gst_rate = restaurant.gst_percent

    selected_month_str = request.GET.get("report_month", default_month_str).strip()
    try:
        rep_year, rep_month = map(int, selected_month_str.split("-"))
        if not (2020 <= rep_year <= 2100 and 1 <= rep_month <= 12):
            raise ValueError
    except ValueError:
        rep_year, rep_month = today_date.year, today_date.month
        selected_month_str = default_month_str

    selected_month_qs = Order.objects.filter(
        restaurant=restaurant,
        created_at__year=rep_year,
        created_at__month=rep_month,
    ).select_related("table").prefetch_related("items__menu_item")
    selected_paid_qs = selected_month_qs.filter(status="PAID")

    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{restaurant.slug}_Sales_{selected_month_str}.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "Order #",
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
            net_sub = order_net_subtotal(o)
            gst_val = compute_gst_amount(net_sub, restaurant)
            writer.writerow([
                _csv_safe(o.token_number),
                _csv_safe(local_dt.strftime("%Y-%m-%d")),
                _csv_safe(local_dt.strftime("%H:%M")),
                _csv_safe(f"Table {o.table.number}"),
                _csv_safe(items_text),
                f"{net_sub:.2f}",
                f"{gst_val:.2f}",
                f"{o.tip_amount:.2f}",
                f"{(net_sub + gst_val + o.tip_amount):.2f}",
                _csv_safe(o.payment_method or "UPI"),
                o.split_count or 1,
            ])
        return response

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add_table":
            raw_num = request.POST.get("number", "").strip().upper().lstrip("T")
            table_num = safe_int(raw_num, default=0, min_val=1, max_val=999)
            capacity = safe_int(request.POST.get("capacity"), default=2, min_val=1, max_val=30)
            wifi_ssid = request.POST.get("wifi_ssid", f"{restaurant.name}_CafeWiFi").strip()[:60]
            wifi_password = request.POST.get("wifi_password", "welcome2026").strip()[:60]
            if table_num > 0:
                slug = f"t{table_num}"
                with transaction.atomic():
                    DiningTable.objects.get_or_create(
                        restaurant=restaurant,
                        slug=slug,
                        defaults={
                            "number": table_num,
                            "capacity": capacity,
                            "wifi_ssid": wifi_ssid,
                            "wifi_password": wifi_password,
                        },
                    )
                    broadcast_after_commit(restaurant.slug, {"event": "TABLE_UPDATE", "table": table_num, "status": "AVAILABLE"})
                message = f"Table {table_num} added with live QR code!"

        elif action == "add_menu":
            name = request.POST.get("name", "").strip()[:120]
            category = request.POST.get("category", "ESPRESSO")
            station = request.POST.get("station", "BARISTA")
            price = safe_decimal(request.POST.get("price"), default=Decimal("0.00"), min_val=Decimal("1.00"))
            prep_time = safe_int(request.POST.get("prep_time"), default=8, min_val=1, max_val=180)
            description = request.POST.get("description", "").strip()[:500]
            allergens = request.POST.get("allergens", "").strip()[:120]
            image_url = request.POST.get("image_url", "").strip()[:300]
            customizations = parse_customizations_input(request.POST.get("customizations", ""))
            is_veg = request.POST.get("is_veg") == "on"
            is_featured = request.POST.get("is_featured") == "on"
            if name and price > 0:
                new_item = MenuItem.objects.create(
                    restaurant=restaurant,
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
                upsell_ids = [
                    safe_int(x, default=0)
                    for x in request.POST.getlist("upsell_ids")
                    if safe_int(x, default=0) != new_item.id
                ]
                if upsell_ids:
                    new_item.upsell_items.set(MenuItem.objects.filter(restaurant=restaurant, id__in=upsell_ids))
                message = f"'{name}' added to the live cafe menu!"

        elif action == "update_menu_item":
            item = get_object_or_404(MenuItem, id=request.POST.get("item_id"), restaurant=restaurant)
            new_price = safe_decimal(request.POST.get("price"), default=item.price, min_val=Decimal("1.00"))
            new_customs = parse_customizations_input(request.POST.get("customizations", ""))
            item.price = new_price
            item.customizations = new_customs
            item.save(update_fields=["price", "customizations"])
            message = f"Updated '{item.name}' price & add-on options!"

        elif action == "add_combo":
            title = request.POST.get("combo_title", "").strip()[:120]
            desc = request.POST.get("combo_desc", "").strip()[:240]
            combo_price = safe_decimal(request.POST.get("combo_price"), default=Decimal("0.00"), min_val=Decimal("1.00"))
            combo_item_ids = [safe_int(x, default=0) for x in request.POST.getlist("combo_items")]
            matched_items = list(MenuItem.objects.filter(restaurant=restaurant, id__in=combo_item_ids))
            if title and combo_price > 0 and len(matched_items) >= 2:
                combo = PromoCombo.objects.create(
                    restaurant=restaurant,
                    title=title,
                    description=desc,
                    combo_price=combo_price,
                    is_active=True,
                )
                combo.items.set(matched_items)
                message = f"Combo '{title}' (₹{combo_price}) is now live on the cafe menu!"

        elif action == "toggle_combo_active":
            combo = get_object_or_404(PromoCombo, id=request.POST.get("combo_id"), restaurant=restaurant)
            combo.is_active = not combo.is_active
            combo.save(update_fields=["is_active"])
            message = (
                f"Combo offer '{combo.title}' is now LIVE on the cafe menu!"
                if combo.is_active
                else f"Combo offer '{combo.title}' ended and removed from the customer menu!"
            )

        elif action == "delete_combo":
            combo = get_object_or_404(PromoCombo, id=request.POST.get("combo_id"), restaurant=restaurant)
            combo_title = combo.title
            combo.delete()
            message = f"Combo offer '{combo_title}' deleted!"

        elif action == "toggle_availability":
            item = get_object_or_404(MenuItem, id=request.POST.get("item_id"), restaurant=restaurant)
            item.is_available = not item.is_available
            item.save(update_fields=["is_available"])
            status_label = "IN STOCK" if item.is_available else "SOLD OUT"
            message = f"'{item.name}' marked {status_label}!"

        elif action == "update_extra_charge":
            with transaction.atomic():
                order_item = get_object_or_404(
                    OrderItem.objects.select_related("order__table").select_for_update(),
                    id=request.POST.get("order_item_id"),
                    order__restaurant=restaurant,
                )
                charge = safe_decimal(request.POST.get("extra_charge", 0), default=Decimal("0.00"), min_val=Decimal("0.00"))
                order_item.extra_charge = charge
                order_item.save(update_fields=["extra_charge"])

                order = Order.objects.select_for_update().get(id=order_item.order.id)
                recalculate_order_total(order)

                broadcast_after_commit(restaurant.slug, {
                    "event": "BILL_UPDATED",
                    "table": order.table.number,
                    "order_id": order.id,
                    "token_number": order.token_number,
                })
            message = f"Updated extra request charge to ₹{charge} on Table {order.table.number} (Order #{order.token_number})!"

        elif action == "manual_bill_override":
            target_subtotal = Decimal("0.00")
            unpaid_orders = []
            with transaction.atomic():
                table = get_object_or_404(DiningTable.objects.select_for_update(), id=request.POST.get("table_id"), restaurant=restaurant)
                unpaid_orders = list(table.orders.filter(restaurant=restaurant).exclude(status="PAID").select_for_update().order_by("created_at"))
                if unpaid_orders:
                    target_subtotal = safe_decimal(
                        request.POST.get("custom_subtotal"),
                        default=Decimal("0.00"),
                        min_val=Decimal("0.00"),
                        max_val=Decimal("500000.00"),
                    )
                    for idx, order in enumerate(unpaid_orders):
                        order.total_amount = target_subtotal if idx == 0 else Decimal("0.00")
                        order.discount_amount = Decimal("0.00")
                        order.save(update_fields=["total_amount", "discount_amount"])
                    broadcast_after_commit(restaurant.slug, {
                        "event": "BILL_UPDATED",
                        "table": table.number,
                    })

            if unpaid_orders:
                message = f"Table {table.number} bill subtotal manually updated to ₹{target_subtotal} (+ {gst_rate}% GST)!"

        elif action == "approve_table_bill":
            with transaction.atomic():
                table = get_object_or_404(DiningTable.objects.select_for_update(), id=request.POST.get("table_id"), restaurant=restaurant)
                unpaid_orders = list(table.orders.filter(restaurant=restaurant).exclude(status="PAID").select_for_update().order_by("created_at"))
                custom_raw = request.POST.get("custom_subtotal", "").strip()
                if custom_raw != "" and unpaid_orders:
                    target_subtotal = safe_decimal(
                        custom_raw,
                        default=Decimal("0.00"),
                        min_val=Decimal("0.00"),
                        max_val=Decimal("500000.00"),
                    )
                    for idx, order in enumerate(unpaid_orders):
                        order.total_amount = target_subtotal if idx == 0 else Decimal("0.00")
                        order.discount_amount = Decimal("0.00")
                        order.bill_approved = True
                        order.save(update_fields=["total_amount", "discount_amount", "bill_approved"])
                else:
                    for order in unpaid_orders:
                        order.bill_approved = True
                        order.save(update_fields=["bill_approved"])

                if unpaid_orders:
                    table.status = "BILL"
                    table.save(update_fields=["status"])

                broadcast_after_commit(restaurant.slug, {"event": "BILL_APPROVED", "table": table.number})
                broadcast_after_commit(restaurant.slug, {"event": "TABLE_UPDATE", "table": table.number, "status": "BILL"})
            message = f"Table {table.number} bill is now OPEN & unlocked for customer payment!"

        elif action == "confirm_table_payment":
            settled_now = False
            table_slug_settled = None
            with transaction.atomic():
                table = get_object_or_404(DiningTable.objects.select_for_update(), id=request.POST.get("table_id"), restaurant=restaurant)
                unpaid_orders = list(table.orders.filter(restaurant=restaurant).exclude(status="PAID").select_for_update())
                if unpaid_orders:
                    first_method = unpaid_orders[0].payment_method or "CASH"
                    suggested_guest = settle_table_orders(restaurant, table, unpaid_orders, payment_method=first_method)
                    settled_now = True
                    table_slug_settled = table.slug
                    broadcast_after_commit(restaurant.slug, {
                        "event": "TABLE_UPDATE",
                        "table": table.number,
                        "status": "AVAILABLE",
                        "suggested_guest": suggested_guest,
                    })
                    broadcast_after_commit(restaurant.slug, {"event": "PAYMENT_CONFIRMED", "table": table.number})

            if settled_now and table_slug_settled:
                bump_table_session_epoch(restaurant.slug, table_slug_settled)
                message = f"Payment verified & Table {table.number} is now settled and FREE!"

        elif action == "toggle_featured":
            item = get_object_or_404(MenuItem, id=request.POST.get("item_id"), restaurant=restaurant)
            item.is_featured = not item.is_featured
            item.save(update_fields=["is_featured"])
            state = "added to" if item.is_featured else "removed from"
            message = f"'{item.name}' {state} the 3D QR Showcase Platter!"

    tables = DiningTable.objects.filter(restaurant=restaurant).order_by("id")
    tables_with_qr = []
    for t in tables:
        table_url = f"{base_url}/{restaurant.slug}/t/{t.slug}/?qr=1"
        qr_img = qrcode.make(table_url)
        buf = io.BytesIO()
        qr_img.save(buf, format="PNG")
        qr_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        tables_with_qr.append({"table": t, "url": table_url, "qr_b64": qr_b64})

    menu_items = list(MenuItem.objects.filter(restaurant=restaurant).order_by("category", "name"))
    active_orders = list(
        Order.objects.filter(restaurant=restaurant)
        .exclude(status="PAID")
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
        entry["subtotal"] += order_net_subtotal(o)
        entry["tip_total"] += o.tip_amount or Decimal("0.00")
        if o.split_count and o.split_count > 1:
            entry["split_count"] = o.split_count
        entry["gst_amount"] = compute_gst_amount(entry["subtotal"], restaurant)
        entry["grand_total"] = entry["subtotal"] + entry["gst_amount"] + entry["tip_total"]
        entry["per_person"] = (entry["grand_total"] / Decimal(entry["split_count"])).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if not o.bill_approved:
            entry["all_approved"] = False
        if o.status == "PAYMENT_PENDING":
            entry["payment_pending"] = True
            entry["payment_method"] = o.payment_method or "UPI"
        if o.status in UNSERVED_ORDER_STATUSES:
            entry["has_unserved"] = True
        for it in o.items.all():
            if it.notes:
                entry["has_extra_requests"] = True

    table_bills = list(table_bills_map.values())
    alerts = ServiceAlert.objects.filter(restaurant=restaurant, is_resolved=False).select_related("table")

    today_orders_qs = Order.objects.filter(restaurant=restaurant, created_at__date=today_date)
    today_paid_qs = today_orders_qs.filter(status="PAID")
    today_revenue = sum(
        (order_net_subtotal(o) + compute_gst_amount(order_net_subtotal(o), restaurant) + o.tip_amount for o in today_paid_qs),
        Decimal("0.00"),
    )

    paid_month_list = list(selected_paid_qs.order_by("created_at"))
    month_orders_count = len(paid_month_list)
    month_food_revenue = sum((order_net_subtotal(o) for o in paid_month_list), Decimal("0.00"))
    month_gst_revenue = sum((compute_gst_amount(order_net_subtotal(o), restaurant) for o in paid_month_list), Decimal("0.00"))
    month_tip_revenue = sum((o.tip_amount for o in paid_month_list), Decimal("0.00"))
    month_revenue = month_food_revenue + month_gst_revenue + month_tip_revenue

    avg_order_value = (
        (month_revenue / Decimal(month_orders_count)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if month_orders_count > 0
        else Decimal("0.00")
    )

    upsell_revenue = Decimal("0.00")
    turn_durations_mins = []

    for o in paid_month_list:
        if o.settled_at and o.created_at and o.settled_at >= o.created_at:
            turn_durations_mins.append((o.settled_at - o.created_at).total_seconds() / 60.0)
        for it in o.items.all():
            if it.is_upsell:
                upsell_revenue += it.subtotal()

    avg_turn_mins = round(sum(turn_durations_mins) / len(turn_durations_mins), 1) if turn_durations_mins else None

    upi_total = sum(
        (order_net_subtotal(o) + compute_gst_amount(order_net_subtotal(o), restaurant) + o.tip_amount for o in paid_month_list if (o.payment_method or "UPI") in ("UPI", "RAZORPAY")),
        Decimal("0.00"),
    )
    card_total = sum(
        (order_net_subtotal(o) + compute_gst_amount(order_net_subtotal(o), restaurant) + o.tip_amount for o in paid_month_list if (o.payment_method or "") == "CARD"),
        Decimal("0.00"),
    )
    cash_total = sum(
        (order_net_subtotal(o) + compute_gst_amount(order_net_subtotal(o), restaurant) + o.tip_amount for o in paid_month_list if (o.payment_method or "") == "CASH"),
        Decimal("0.00"),
    )

    paid_orders = list(
        Order.objects.filter(restaurant=restaurant, status="PAID")
        .select_related("table")
        .prefetch_related("items__menu_item")
        .order_by("-created_at")
    )
    paid_bills_history = []
    total_revenue = Decimal("0.00")
    for idx, o in enumerate(paid_orders):
        net_sub = order_net_subtotal(o)
        gst_val = compute_gst_amount(net_sub, restaurant)
        grand_val = net_sub + gst_val + (o.tip_amount or Decimal("0.00"))
        total_revenue += grand_val
        if idx < 150:
            paid_bills_history.append({
                "order": o,
                "gst_amount": gst_val,
                "grand_total": grand_val,
            })

    promo_combos = list(PromoCombo.objects.filter(restaurant=restaurant).prefetch_related("items").order_by("-is_active", "-id"))

    ctx = base_context(restaurant)
    ctx.update({
        "tables": tables,
        "tables_with_qr": tables_with_qr,
        "menu_items": menu_items,
        "active_orders": active_orders,
        "table_bills": table_bills,
        "paid_bills_history": paid_bills_history,
        "alerts": alerts,
        "today_orders_count": today_orders_qs.count(),
        "today_revenue": today_revenue,
        "selected_month": selected_month_str,
        "month_orders_count": month_orders_count,
        "month_food_revenue": month_food_revenue,
        "month_gst_revenue": month_gst_revenue,
        "month_tip_revenue": month_tip_revenue,
        "month_revenue": month_revenue,
        "avg_order_value": avg_order_value,
        "upsell_revenue": upsell_revenue,
        "avg_turn_mins": avg_turn_mins,
        "promo_combos": promo_combos,
        "upi_total": upi_total,
        "card_total": card_total,
        "cash_total": cash_total,
        "total_revenue": total_revenue,
        "total_orders": len(paid_orders),
        "message": message,
    })
    return render(request, "staff/manager.html", ctx)


@restaurant_staff_required(require_manager=True)
def manager_reports(request, restro_slug):
    restaurant = request.restaurant
    now = timezone.localtime(timezone.now())
    today_date = now.date()
    default_month_str = today_date.strftime("%Y-%m")

    selected_month_str = request.GET.get("report_month", default_month_str).strip()
    try:
        rep_year, rep_month = map(int, selected_month_str.split("-"))
        if not (2020 <= rep_year <= 2100 and 1 <= rep_month <= 12):
            raise ValueError
    except ValueError:
        rep_year, rep_month = today_date.year, today_date.month
        selected_month_str = default_month_str

    selected_paid_qs = Order.objects.filter(
        restaurant=restaurant,
        created_at__year=rep_year,
        created_at__month=rep_month,
        status="PAID",
    ).select_related("table").prefetch_related("items__menu_item")

    menu_items = list(MenuItem.objects.filter(restaurant=restaurant).order_by("category", "name"))
    dish_stats_map = {
        m.id: {"id": m.id, "name": m.name, "category": m.category, "qty": 0, "revenue": Decimal("0.00")}
        for m in menu_items
    }

    for o in selected_paid_qs:
        for it in o.items.all():
            line_sub = it.subtotal()
            if it.menu_item_id in dish_stats_map:
                dish_stats_map[it.menu_item_id]["qty"] += it.quantity
                dish_stats_map[it.menu_item_id]["revenue"] += line_sub

    top_dishes = sorted(dish_stats_map.values(), key=lambda x: (-x["qty"], -x["revenue"]))[:5]
    low_dishes = sorted(dish_stats_map.values(), key=lambda x: (x["qty"], x["revenue"]))[:5]

    feedback_qs = CustomerFeedback.objects.filter(restaurant=restaurant).select_related("table")
    avg_rating_val = feedback_qs.aggregate(avg_r=Avg("rating"))["avg_r"]
    avg_rating = round(float(avg_rating_val), 1) if avg_rating_val is not None else None
    recent_feedback = list(feedback_qs[:20])

    ctx = base_context(restaurant)
    ctx.update({
        "selected_month": selected_month_str,
        "top_dishes": top_dishes,
        "low_dishes": low_dishes,
        "avg_rating": avg_rating,
        "feedback_count": feedback_qs.count(),
        "recent_feedback": recent_feedback,
    })
    return render(request, "staff/reports.html", ctx)


@restaurant_staff_required(require_manager=True)
@require_POST
def delete_menu_item(request, restro_slug, item_id):
    item = get_object_or_404(MenuItem, id=item_id, restaurant=request.restaurant)
    try:
        item.delete()
    except ProtectedError:
        item.is_available = False
        item.save(update_fields=["is_available"])
    return redirect("manager_dashboard", restro_slug=request.restaurant.slug)


@restaurant_staff_required(require_manager=True)
@require_POST
def delete_table(request, restro_slug, table_id):
    get_object_or_404(DiningTable, id=table_id, restaurant=request.restaurant).delete()
    return redirect("manager_dashboard", restro_slug=request.restaurant.slug)