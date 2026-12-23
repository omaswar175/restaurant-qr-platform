const cart = {}; // key -> { id, type, comboId, comboTitle, comboItems, name, basePrice, unitPrice, spice, customizations, notes, isUpsell, qty }

const ALERT_CONFIRM_MESSAGES = {
    WATER: "Water refill request sent to barista/server!",
    NAPKINS: "Napkin request sent to barista/server!",
    WAITER: "Barista/server has been called to your table!",
    BILL: "Bill request sent to manager/counter!",
};

function showAssistancePopup(message) {
    let toast = document.getElementById("assistanceToastPopup");
    if (!toast) {
        toast = document.createElement("div");
        toast.id = "assistanceToastPopup";
        toast.style.cssText = `
            position: fixed;
            top: 20px;
            left: 50%;
            transform: translateX(-50%);
            z-index: 10000;
            background: #065f46;
            color: #ecfdf5;
            border: 2px solid #34d399;
            padding: 12px 18px;
            border-radius: 12px;
            font-weight: 800;
            font-size: 0.92rem;
            box-shadow: 0 10px 25px rgba(28, 20, 16, 0.45);
            text-align: center;
            max-width: 90vw;
        `;
        document.body.appendChild(toast);
    }
    toast.textContent = `✅ ${message}`;
    toast.style.display = "block";
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => {
        toast.style.display = "none";
    }, 3500);
}

function getRestroSlug() {
    const shell = document.querySelector(".app-shell");
    return (
        shell?.dataset.restroSlug ||
        (typeof RESTRO_SLUG !== "undefined" ? RESTRO_SLUG : "") ||
        window.location.pathname.split("/").filter(Boolean)[0] ||
        ""
    );
}

function getRestroPrefix() {
    const slug = getRestroSlug();
    return slug ? `/${slug}` : "";
}

function getTableSlugFromPath() {
    const parts = window.location.pathname.split("/").filter(Boolean);
    const tIdx = parts.indexOf("t");
    if (tIdx !== -1 && parts[tIdx + 1]) {
        return parts[tIdx + 1];
    }
    return typeof TABLE_SLUG !== "undefined" ? TABLE_SLUG : "default";
}

function getCartStorageKey() {
    return `avega_cart_${getRestroSlug()}_${getTableSlugFromPath()}`;
}

function saveCartToSession() {
    try {
        sessionStorage.setItem(getCartStorageKey(), JSON.stringify(cart));
    } catch (e) {}
}

function normalizeItemId(rawId) {
    if (typeof rawId === "number") return Number.isFinite(rawId) ? rawId : 0;
    const str = String(rawId || "").trim();
    if (/^\d+$/.test(str)) return parseInt(str, 10);
    return str;
}

function restoreCartFromSession() {
    try {
        const raw = sessionStorage.getItem(getCartStorageKey());
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== "object") return;
        Object.keys(cart).forEach((k) => delete cart[k]);
        Object.entries(parsed).forEach(([k, val]) => {
            if (val && typeof val === "object" && Number(val.qty) > 0) {
                const isCombo = val.type === "combo" || Boolean(val.comboId);
                cart[k] = {
                    id: normalizeItemId(val.id),
                    type: isCombo ? "combo" : "item",
                    comboId: isCombo ? parseInt(val.comboId, 10) || 0 : null,
                    comboTitle: isCombo ? String(val.comboTitle || val.name || "Café Combo") : "",
                    comboItems: Array.isArray(val.comboItems) ? val.comboItems : [],
                    name: String(val.name || "Café Item"),
                    basePrice: parseFloat(val.basePrice) || 0,
                    unitPrice: parseFloat(val.unitPrice) || 0,
                    spice: String(val.spice || "Hot"),
                    customizations: Array.isArray(val.customizations) ? val.customizations : [],
                    notes: String(val.notes || ""),
                    isUpsell: Boolean(val.isUpsell),
                    qty: parseInt(val.qty, 10) || 1,
                };
            }
        });
    } catch (e) {}
}

function lockOrderingAfterEndedSession() {
    if (typeof window.markTableSessionSettled === "function") {
        window.markTableSessionSettled();
    } else {
        window.__SESSION_SETTLED__ = true;
        window.DINING_SESSION_TOKEN = "";
        const notice = document.getElementById("settledSessionNotice");
        if (notice) notice.style.display = "block";
        document.querySelectorAll(".btn-add, #heroQuickAddBtn, #cartBar .btn-primary, .btn-combo-add").forEach((btn) => {
            btn.disabled = true;
            btn.style.opacity = "0.5";
            btn.style.cursor = "not-allowed";
        });
    }
}

(function injectSwiggyStyles() {
    if (document.getElementById("swiggyStepperStyles")) return;
    const style = document.createElement("style");
    style.id = "swiggyStepperStyles";
    style.textContent = `
        .swiggy-stepper {
            display: inline-flex;
            align-items: center;
            justify-content: space-between;
            background: #faf6f0;
            border: 1.5px solid #c26d1f;
            border-radius: 8px;
            min-width: 94px;
            height: 36px;
            box-shadow: 0 2px 6px rgba(194, 109, 31, 0.16);
            overflow: hidden;
        }
        .swiggy-stepper button {
            background: transparent;
            border: none;
            color: #c26d1f;
            font-size: 1.15rem;
            font-weight: 800;
            width: 30px;
            height: 100%;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 0;
        }
        .swiggy-stepper button:active {
            background: #fef3c7;
        }
        .swiggy-stepper span {
            color: #c26d1f;
            font-weight: 800;
            font-size: 0.95rem;
            min-width: 24px;
            text-align: center;
            font-variant-numeric: tabular-nums;
        }
        #cartDrawerBackdrop {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(28, 20, 16, 0.6);
            z-index: 998;
        }
        #cartDrawer {
            display: none;
            position: fixed;
            left: 50%;
            bottom: 64px;
            transform: translateX(-50%);
            width: 100%;
            max-width: 480px;
            background: #faf6f0;
            color: #1c1410;
            border: 1px solid #d6c7b8;
            border-radius: 16px 16px 0 0;
            box-shadow: 0 -8px 25px rgba(28, 20, 16, 0.28);
            z-index: 999;
            padding: 18px;
            box-sizing: border-box;
            max-height: 65vh;
            overflow-y: auto;
        }
        .drawer-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid #e6ddd2;
            padding-bottom: 10px;
            margin-bottom: 10px;
        }
        .drawer-item {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 10px;
            padding: 10px 0;
            border-bottom: 1px dashed #d6c7b8;
        }
        .btn-clear-cart {
            background: #fee2e2;
            color: #dc2626;
            border: none;
            padding: 5px 10px;
            border-radius: 6px;
            font-size: 0.8rem;
            font-weight: 700;
            cursor: pointer;
        }
        .upsell-box {
            margin-top: 12px;
            background: #fffbeb;
            border: 1px solid #f59e0b;
            border-radius: 12px;
            padding: 10px 12px;
        }
        .upsell-pill-btn {
            background: #f59e0b;
            color: #1c1410;
            border: none;
            border-radius: 999px;
            padding: 5px 10px;
            font-size: 0.76rem;
            font-weight: 800;
            cursor: pointer;
        }
    `;
    document.head.appendChild(style);
})();

function escapeHtml(str) {
    return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function buildCartKey(id, spice, customizations, notes, extra = {}) {
    const addonSig = (customizations || [])
        .map((c) => `${c.name}:${Number(c.price || 0)}`)
        .sort()
        .join("|");
    const prefix = extra.type === "combo" && extra.comboId ? `combo_${extra.comboId}` : String(id);
    return `${prefix}_${spice}_${addonSig}_${(notes || "").trim()}`;
}

function getUpsellSuggestionsForCart() {
    const catalog = window.UPSELL_CATALOG || {};
    const existingIds = new Set();
    Object.values(cart).forEach((it) => {
        if (typeof it.id === "number" && it.id > 0) existingIds.add(it.id);
        if (Array.isArray(it.comboItems)) {
            it.comboItems.forEach((ci) => {
                if (ci && ci.id) existingIds.add(parseInt(ci.id, 10));
            });
        }
    });

    const picks = [];
    const seen = new Set();

    existingIds.forEach((dishId) => {
        const list = catalog[String(dishId)] || [];
        list.forEach((sug) => {
            if (!existingIds.has(sug.id) && !seen.has(sug.id) && picks.length < 2) {
                seen.add(sug.id);
                picks.push(sug);
            }
        });
    });

    if (picks.length < 2) {
        Object.values(catalog).forEach((list) => {
            list.forEach((sug) => {
                if (!existingIds.has(sug.id) && !seen.has(sug.id) && picks.length < 2) {
                    seen.add(sug.id);
                    picks.push(sug);
                }
            });
        });
    }
    return picks;
}

document.addEventListener("DOMContentLoaded", () => {
    const backdrop = document.createElement("div");
    backdrop.id = "cartDrawerBackdrop";
    backdrop.onclick = () => toggleCartDrawer(false);

    const drawer = document.createElement("div");
    drawer.id = "cartDrawer";
    drawer.innerHTML = `
        <div class="drawer-header">
            <strong style="font-size:1.05rem;">☕ Your Café Order Cart</strong>
            <div style="display:flex; gap:8px; align-items:center;">
                <button type="button" class="btn-clear-cart" onclick="clearCart()">Clear All</button>
                <button type="button" onclick="toggleCartDrawer(false)" style="background:none;border:none;font-size:1.2rem;cursor:pointer;color:#1c1410;">✕</button>
            </div>
        </div>
        <div id="drawerItemsList"></div>
        <div id="drawerUpsellSlot"></div>
    `;
    document.body.appendChild(backdrop);
    document.body.appendChild(drawer);

    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") toggleCartDrawer(false);
    });

    document.querySelectorAll(".dish-actions").forEach((actions) => {
        const spiceSelect = actions.querySelector(".spice-select");
        const addBtn = actions.querySelector(".btn-add");
        if (!spiceSelect || !addBtn) return;

        const id = spiceSelect.id.replace("spice-", "");
        const onclickAttr = addBtn.getAttribute("onclick") || "";
        const match = onclickAttr.match(/add(?:DishWithExtras|ToCart)\(\d+,\s*'([^']*)',\s*([\d.]+)\)/);
        const name = match ? match[1] : "Café Item";
        const price = match ? parseFloat(match[2]) : 0;

        const stepper = document.createElement("div");
        stepper.className = "swiggy-stepper";
        stepper.id = `stepper-${id}`;
        stepper.style.display = "none";
        stepper.innerHTML = `
            <button type="button" class="step-minus">−</button>
            <span class="step-qty">1</span>
            <button type="button" class="step-plus">+</button>
        `;
        actions.appendChild(stepper);

        stepper.querySelector(".step-minus").addEventListener("click", () => {
            const matchingKeys = Object.keys(cart).filter(
                (k) => cart[k].type !== "combo" && cart[k].id === parseInt(id, 10) && cart[k].spice === spiceSelect.value
            );
            if (matchingKeys.length > 0) {
                adjustCartKeyQty(matchingKeys[matchingKeys.length - 1], -1);
            }
        });
        stepper.querySelector(".step-plus").addEventListener("click", () => {
            if (typeof window.addDishWithExtras === "function") {
                window.addDishWithExtras(parseInt(id, 10), name, price);
            } else {
                addToCart(id, name, price);
            }
        });

        spiceSelect.addEventListener("change", renderCartUI);
    });

    const cartBar = document.getElementById("cartBar");
    if (cartBar && cartBar.firstElementChild) {
        cartBar.firstElementChild.style.cursor = "pointer";
        cartBar.firstElementChild.addEventListener("click", () => toggleCartDrawer());
    }

    restoreCartFromSession();
    renderCartUI();
});

function addToCart(id, name, price, extras = {}) {
    if (window.__SESSION_SETTLED__ || (window.EXPECTED_EPOCH && window.DINING_EPOCH !== window.EXPECTED_EPOCH)) {
        alert("This table's bill is settled. Previous session cannot place new café orders.");
        return;
    }
    const isCombo = extras.type === "combo" && extras.comboId;
    const numericDishId = !isCombo ? parseInt(id, 10) : 0;
    const spiceEl = !isCombo && Number.isFinite(numericDishId) ? document.getElementById(`spice-${numericDishId}`) : null;
    const spice = extras.spice || (spiceEl ? spiceEl.value : "Hot");
    const customizations = Array.isArray(extras.customizations) ? extras.customizations : [];
    const notes = (extras.notes || "").trim();
    const isUpsell = Boolean(extras.isUpsell);

    const addonSum = customizations.reduce((sum, opt) => sum + (parseFloat(opt.price || 0) || 0), 0);
    const basePrice = parseFloat(price) || 0;
    const unitPrice = basePrice + addonSum;
    const key = buildCartKey(id, spice, customizations, notes, extras);

    if (!cart[key]) {
        cart[key] = {
            id: isCombo ? `combo_${extras.comboId}` : numericDishId,
            type: isCombo ? "combo" : "item",
            comboId: isCombo ? parseInt(extras.comboId, 10) : null,
            comboTitle: isCombo ? String(extras.comboTitle || name || "Café Combo") : "",
            comboItems: isCombo && Array.isArray(extras.comboItems) ? extras.comboItems : [],
            name,
            basePrice,
            unitPrice,
            spice,
            customizations,
            notes,
            isUpsell,
            qty: 0,
        };
    }
    cart[key].qty += 1;
    if (isUpsell) cart[key].isUpsell = true;
    saveCartToSession();
    renderCartUI();
}

function adjustCartKeyQty(key, delta) {
    if (!cart[key]) return;
    cart[key].qty += delta;
    if (cart[key].qty <= 0) {
        delete cart[key];
    }
    saveCartToSession();
    renderCartUI();
}

function clearCart() {
    Object.keys(cart).forEach((k) => delete cart[k]);
    saveCartToSession();
    toggleCartDrawer(false);
    renderCartUI();
}

function toggleCartDrawer(forceState) {
    const drawer = document.getElementById("cartDrawer");
    const backdrop = document.getElementById("cartDrawerBackdrop");
    if (!drawer || !backdrop) return;

    const isOpen = drawer.style.display === "block";
    const next = typeof forceState === "boolean" ? forceState : !isOpen;
    if (next && Object.keys(cart).length === 0) return;

    drawer.style.display = next ? "block" : "none";
    backdrop.style.display = next ? "block" : "none";
}

function renderCartUI() {
    document.querySelectorAll(".dish-actions").forEach((actions) => {
        const spiceSelect = actions.querySelector(".spice-select");
        const addBtn = actions.querySelector(".btn-add");
        const stepper = actions.querySelector(".swiggy-stepper");
        if (!spiceSelect || !addBtn || !stepper) return;

        const id = parseInt(spiceSelect.id.replace("spice-", ""), 10);
        const totalForSpice = Object.values(cart)
            .filter((item) => item.type !== "combo" && item.id === id && item.spice === spiceSelect.value)
            .reduce((sum, item) => sum + item.qty, 0);

        if (totalForSpice > 0) {
            addBtn.style.display = "none";
            stepper.style.display = "inline-flex";
            stepper.querySelector(".step-qty").textContent = totalForSpice;
        } else {
            stepper.style.display = "none";
            addBtn.style.display = "";
        }
    });

    let totalQty = 0;
    let totalAmount = 0;
    const listEl = document.getElementById("drawerItemsList");
    if (listEl) listEl.innerHTML = "";

    Object.entries(cart).forEach(([key, item]) => {
        totalQty += item.qty;
        totalAmount += item.unitPrice * item.qty;

        if (listEl) {
            const addonLabels = (item.customizations || []).map((c) =>
                c.price > 0 ? `+${escapeHtml(c.name)} (+₹${Number(c.price).toFixed(0)})` : `+${escapeHtml(c.name)}`
            );
            const comboSubHtml =
                item.type === "combo" && Array.isArray(item.comboItems) && item.comboItems.length
                    ? `<div style="font-size:0.76rem; color:#b45309; font-weight:600; margin-top:2px;">Includes: ${item.comboItems.map((ci) => escapeHtml(ci.name)).join(", ")}</div>`
                    : "";
            const noteHtml = item.notes
                ? `<div style="font-size:0.78rem; color:#b45309; font-weight:600; margin-top:2px;">📝 “${escapeHtml(item.notes)}”</div>`
                : "";
            const addonsHtml = addonLabels.length
                ? `<div style="font-size:0.78rem; color:#047857; font-weight:600; margin-top:2px;">${addonLabels.join(", ")}</div>`
                : "";

            const row = document.createElement("div");
            row.className = "drawer-item";
            row.innerHTML = `
                <div>
                    <div style="font-weight:700;">${escapeHtml(item.name)} ${item.isUpsell ? '<small style="color:#b45309;">• Paired</small>' : ""}</div>
                    <small style="color:#6e5a4f;">Prep / Temp: ${escapeHtml(item.spice)} • ₹${item.unitPrice.toFixed(2)} each</small>
                    ${comboSubHtml}
                    ${addonsHtml}
                    ${noteHtml}
                </div>
                <div class="swiggy-stepper">
                    <button type="button" class="d-minus">−</button>
                    <span>${item.qty}</span>
                    <button type="button" class="d-plus">+</button>
                </div>
            `;
            row.querySelector(".d-minus").onclick = () => adjustCartKeyQty(key, -1);
            row.querySelector(".d-plus").onclick = () => adjustCartKeyQty(key, 1);
            listEl.appendChild(row);
        }
    });

    const upsellSlot = document.getElementById("drawerUpsellSlot");
    if (upsellSlot) {
        const suggestions = totalQty > 0 ? getUpsellSuggestionsForCart() : [];
        if (suggestions.length > 0) {
            upsellSlot.innerHTML = `
                <div class="upsell-box">
                    <div style="font-size:0.8rem; font-weight:800; color:#92400e; margin-bottom:6px;">✨ Pairs Great With Your Coffee</div>
                    <div style="display:flex; flex-direction:column; gap:6px;">
                        ${suggestions
                            .map(
                                (s) => `
                            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; font-size:0.84rem;">
                                <span><strong>${escapeHtml(s.name)}</strong> <small style="color:#6e5a4f;">(₹${Number(s.price).toFixed(0)})</small></span>
                                <button type="button" class="upsell-pill-btn" onclick="addToCart(${s.id}, '${escapeHtml(s.name).replace(/'/g, "\\'")}', ${Number(s.price)}, { isUpsell: true })">+ Add</button>
                            </div>
                        `
                            )
                            .join("")}
                    </div>
                </div>
            `;
        } else {
            upsellSlot.innerHTML = "";
        }
    }

    const cartBar = document.getElementById("cartBar");
    const cartCount = document.getElementById("cartCount");
    const cartTotal = document.getElementById("cartTotal");

    if (totalQty > 0) {
        cartBar?.classList.remove("hidden");
        if (cartCount) cartCount.innerHTML = `${totalQty} item(s) <small style="opacity:0.8;">▲ View</small>`;
        if (cartTotal) cartTotal.textContent = `₹${totalAmount.toFixed(2)}`;
    } else {
        cartBar?.classList.add("hidden");
        toggleCartDrawer(false);
    }
}

function getSafeCSRFToken() {
    const input = document.querySelector("[name=csrfmiddlewaretoken]");
    if (input && input.value) return input.value;
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
}

let isPlacingOrder = false;

async function placeOrder(tableSlug) {
    if (window.__SESSION_SETTLED__ || (window.EXPECTED_EPOCH && window.DINING_EPOCH !== window.EXPECTED_EPOCH)) {
        alert("This table's bill is settled. Previous session cannot place new café orders.");
        return;
    }
    if (isPlacingOrder) return;
    const items = Object.values(cart).map((it) => {
        if (it.type === "combo" && it.comboId) {
            return {
                type: "combo",
                combo_id: it.comboId,
                qty: it.qty,
                spice: it.spice,
                notes: it.notes,
            };
        }
        return {
            id: it.id,
            name: it.name,
            qty: it.qty,
            spice: it.spice,
            customizations: it.customizations,
            notes: it.notes,
            is_upsell: it.isUpsell,
        };
    });
    if (items.length === 0) return;

    const orderBtn = document.querySelector("#cartBar button, #cartBar .btn-primary, [onclick*='placeOrder']");
    const originalText = orderBtn ? orderBtn.textContent : "";

    isPlacingOrder = true;
    if (orderBtn) {
        orderBtn.disabled = true;
        orderBtn.style.opacity = "0.75";
        orderBtn.textContent = "⏳ Sending Order...";
    }

    const resetBtn = () => {
        isPlacingOrder = false;
        if (orderBtn) {
            orderBtn.disabled = false;
            orderBtn.style.opacity = "";
            orderBtn.textContent = originalText || "Place Café Order";
        }
    };

    const shell = document.querySelector(".app-shell");
    const enforceGeofence = shell?.dataset.geofence === "true";
    const payload = {
        items,
        session_token: window.DINING_SESSION_TOKEN || "",
    };

    if (enforceGeofence && navigator.geolocation) {
        try {
            const pos = await new Promise((resolve, reject) =>
                navigator.geolocation.getCurrentPosition(resolve, reject, {
                    enableHighAccuracy: false,
                    maximumAge: 60000,
                    timeout: 3500,
                })
            );
            payload.lat = pos.coords.latitude;
            payload.lon = pos.coords.longitude;
        } catch (err) {
            resetBtn();
            alert("Please allow Location access to place a café order from your table.");
            return;
        }
    }

    try {
        const res = await fetch(`${getRestroPrefix()}/api/t/${tableSlug}/order/`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": getSafeCSRFToken(),
            },
            body: JSON.stringify(payload),
        });

        const data = await res.json().catch(() => ({}));
        if (res.ok && data.ok) {
            Object.keys(cart).forEach((k) => delete cart[k]);
            saveCartToSession();
            if (orderBtn) orderBtn.textContent = "✅ Order Sent!";
            window.location.reload();
        } else if (res.status === 403) {
            lockOrderingAfterEndedSession();
            resetBtn();
            alert(data.error || "This café session has ended. Please scan the table QR code for a new session.");
        } else {
            resetBtn();
            alert(data.error || "Could not place order.");
        }
    } catch (err) {
        resetBtn();
        alert("Network error. Please tap Place Order again.");
    }
}

let isSendingAlert = false;

async function sendAlert(tableSlug, alertType) {
    if (isSendingAlert) return;
    isSendingAlert = true;
    const defaultMsg = ALERT_CONFIRM_MESSAGES[alertType] || "Request sent to barista/server!";
    try {
        const res = await fetch(`${getRestroPrefix()}/api/t/${tableSlug}/alert/`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": getSafeCSRFToken(),
            },
            body: JSON.stringify({ alert_type: alertType }),
        });
        const data = await res.json().catch(() => ({}));
        document.getElementById("waiterModal")?.close();
        if (res.ok) {
            showAssistancePopup(data.message || defaultMsg);
        } else {
            showAssistancePopup(data.error || defaultMsg);
        }
    } catch (err) {
        document.getElementById("waiterModal")?.close();
        showAssistancePopup(defaultMsg);
    } finally {
        isSendingAlert = false;
    }
}