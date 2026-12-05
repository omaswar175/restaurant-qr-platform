const cart = {}; // key: `${id}_${spice}` -> { id, name, price, spice, qty }

// Inject Swiggy Stepper & Cart Drawer styles
(function injectSwiggyStyles() {
    const style = document.createElement("style");
    style.textContent = `
        .swiggy-stepper {
            display: inline-flex;
            align-items: center;
            justify-content: space-between;
            background: #ffffff;
            border: 1.5px solid #ea580c;
            border-radius: 8px;
            min-width: 94px;
            height: 36px;
            box-shadow: 0 2px 6px rgba(234, 88, 12, 0.16);
            overflow: hidden;
        }
        .swiggy-stepper button {
            background: transparent;
            border: none;
            color: #ea580c;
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
            background: #ffedd5;
        }
        .swiggy-stepper span {
            color: #ea580c;
            font-weight: 800;
            font-size: 0.95rem;
            min-width: 24px;
            text-align: center;
        }
        #cartDrawerBackdrop {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(15, 23, 42, 0.55);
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
            background: #ffffff;
            color: #0f172a;
            border-radius: 16px 16px 0 0;
            box-shadow: 0 -8px 25px rgba(0, 0, 0, 0.25);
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
            border-bottom: 1px solid #e2e8f0;
            padding-bottom: 10px;
            margin-bottom: 10px;
        }
        .drawer-item {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 10px 0;
            border-bottom: 1px dashed #e2e8f0;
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
    `;
    document.head.appendChild(style);
})();

document.addEventListener("DOMContentLoaded", () => {
    // 1. Create Slide-Up Cart Drawer
    const backdrop = document.createElement("div");
    backdrop.id = "cartDrawerBackdrop";
    backdrop.onclick = () => toggleCartDrawer(false);

    const drawer = document.createElement("div");
    drawer.id = "cartDrawer";
    drawer.innerHTML = `
        <div class="drawer-header">
            <strong style="font-size:1.05rem;">Your Order Cart</strong>
            <div style="display:flex; gap:8px; align-items:center;">
                <button type="button" class="btn-clear-cart" onclick="clearCart()">Clear All</button>
                <button type="button" onclick="toggleCartDrawer(false)" style="background:none;border:none;font-size:1.2rem;cursor:pointer;">✕</button>
            </div>
        </div>
        <div id="drawerItemsList"></div>
    `;
    document.body.appendChild(backdrop);
    document.body.appendChild(drawer);

    // 2. Attach Swiggy Stepper beside every .btn-add and listen for spice changes
    document.querySelectorAll(".dish-actions").forEach((actions) => {
        const spiceSelect = actions.querySelector(".spice-select");
        const addBtn = actions.querySelector(".btn-add");
        if (!spiceSelect || !addBtn) return;

        const id = spiceSelect.id.replace("spice-", "");
        const match = addBtn.getAttribute("onclick").match(/addToCart\(\d+,\s*'([^']*)',\s*([\d.]+)\)/);
        const name = match ? match[1] : "Dish";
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
            updateCartQty(id, name, price, spiceSelect.value, -1);
        });
        stepper.querySelector(".step-plus").addEventListener("click", () => {
            updateCartQty(id, name, price, spiceSelect.value, 1);
        });

        spiceSelect.addEventListener("change", renderCartUI);
    });

    // 3. Make the left side of #cartBar toggle the slide-up cart drawer
    const cartBar = document.getElementById("cartBar");
    if (cartBar && cartBar.firstElementChild) {
        cartBar.firstElementChild.style.cursor = "pointer";
        cartBar.firstElementChild.addEventListener("click", () => toggleCartDrawer());
    }
});

function addToCart(id, name, price) {
    const spiceEl = document.getElementById(`spice-${id}`);
    const spice = spiceEl ? spiceEl.value : "Medium";
    updateCartQty(id, name, price, spice, 1);
}

function updateCartQty(id, name, price, spice, delta) {
    const key = `${id}_${spice}`;
    if (!cart[key]) {
        cart[key] = { id: parseInt(id, 10), name, price: parseFloat(price), spice, qty: 0 };
    }
    cart[key].qty += delta;
    if (cart[key].qty <= 0) {
        delete cart[key];
    }
    renderCartUI();
}

function clearCart() {
    Object.keys(cart).forEach((k) => delete cart[k]);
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
    // 1. Toggle + Add vs - 1 + on every dish card
    document.querySelectorAll(".dish-actions").forEach((actions) => {
        const spiceSelect = actions.querySelector(".spice-select");
        const addBtn = actions.querySelector(".btn-add");
        const stepper = actions.querySelector(".swiggy-stepper");
        if (!spiceSelect || !addBtn || !stepper) return;

        const id = spiceSelect.id.replace("spice-", "");
        const key = `${id}_${spiceSelect.value}`;
        const entry = cart[key];

        if (entry && entry.qty > 0) {
            addBtn.style.display = "none";
            stepper.style.display = "inline-flex";
            stepper.querySelector(".step-qty").textContent = entry.qty;
        } else {
            stepper.style.display = "none";
            addBtn.style.display = "";
        }
    });

    // 2. Render Drawer Items & Totals
    let totalQty = 0;
    let totalAmount = 0;
    const listEl = document.getElementById("drawerItemsList");
    if (listEl) listEl.innerHTML = "";

    Object.values(cart).forEach((item) => {
        totalQty += item.qty;
        totalAmount += item.price * item.qty;

        if (listEl) {
            const row = document.createElement("div");
            row.className = "drawer-item";
            row.innerHTML = `
                <div>
                    <div style="font-weight:700;">${item.name}</div>
                    <small style="color:#64748b;">Spice: ${item.spice} • ₹${item.price.toFixed(2)} each</small>
                </div>
                <div class="swiggy-stepper">
                    <button type="button" class="d-minus">−</button>
                    <span>${item.qty}</span>
                    <button type="button" class="d-plus">+</button>
                </div>
            `;
            row.querySelector(".d-minus").onclick = () => updateCartQty(item.id, item.name, item.price, item.spice, -1);
            row.querySelector(".d-plus").onclick = () => updateCartQty(item.id, item.name, item.price, item.spice, 1);
            listEl.appendChild(row);
        }
    });

    // 3. Update Sticky Bottom Bar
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

function filterMenu(category, btnEl) {
    document.querySelectorAll(".category-tabs .tab").forEach((t) => t.classList.remove("active"));
    if (btnEl) btnEl.classList.add("active");

    document.querySelectorAll(".dish-card").forEach((card) => {
        if (category === "ALL" || card.dataset.category === category) {
            card.style.display = "";
        } else {
            card.style.display = "none";
        }
    });
}

function getCookie(name) {
    const match = document.cookie.split("; ").find((row) => row.startsWith(name + "="));
    return match ? decodeURIComponent(match.split("=")[1]) : "";
}

async function placeOrder(tableSlug) {
    const items = Object.values(cart);
    if (items.length === 0) return;

    const shell = document.querySelector(".app-shell");
    const enforceGeofence = shell?.dataset.geofence === "true";
    const payload = { items };

    if (enforceGeofence && navigator.geolocation) {
        try {
            const pos = await new Promise((resolve, reject) =>
                navigator.geolocation.getCurrentPosition(resolve, reject, { timeout: 8000 })
            );
            payload.lat = pos.coords.latitude;
            payload.lon = pos.coords.longitude;
        } catch (err) {
            alert("Please allow Location access to place an order from your table.");
            return;
        }
    }

    const res = await fetch(`/api/t/${tableSlug}/order/`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCookie("csrftoken"),
        },
        body: JSON.stringify(payload),
    });

    const data = await res.json();
    if (res.ok && data.ok) {
        window.location.reload();
    } else {
        alert(data.error || "Could not place order.");
    }
}

async function sendAlert(tableSlug, alertType) {
    const res = await fetch(`/api/t/${tableSlug}/alert/`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCookie("csrftoken"),
        },
        body: JSON.stringify({ alert_type: alertType }),
    });
    if (res.ok) {
        document.getElementById("waiterModal")?.close();
        alert("Staff notified! Someone will be at your table shortly.");
    }
}