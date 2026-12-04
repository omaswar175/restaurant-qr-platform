let cart = [];
let currentTip = 0;

function addToCart(id, name, price) {
    const spiceEl = document.getElementById(`spice-${id}`);
    const spice = spiceEl ? spiceEl.value : "Medium";
    const existing = cart.find(i => i.id === id && i.spice === spice);
    if (existing) {
        existing.qty += 1;
    } else {
        cart.push({ id, name, price, spice, qty: 1 });
    }
    renderCartBar();
}

function renderCartBar() {
    const bar = document.getElementById("cartBar");
    if (!bar) return;
    const totalQty = cart.reduce((sum, i) => sum + i.qty, 0);
    const totalPrice = cart.reduce((sum, i) => sum + (i.price * i.qty), 0);
    document.getElementById("cartCount").textContent = `${totalQty} item(s)`;
    document.getElementById("cartTotal").textContent = `₹${totalPrice.toFixed(2)}`;
    bar.classList.toggle("hidden", totalQty === 0);
}

function filterMenu(category, btn) {
    document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
    btn.classList.add("active");
    document.querySelectorAll(".dish-card").forEach(card => {
        card.style.display = (category === "ALL" || card.dataset.category === category) ? "flex" : "none";
    });
}

function getBrowserLocation() {
    return new Promise((resolve, reject) => {
        if (!navigator.geolocation) {
            reject(new Error("Geolocation is not supported by your browser."));
        } else {
            navigator.geolocation.getCurrentPosition(
                pos => resolve({ lat: pos.coords.latitude, lon: pos.coords.longitude }),
                () => reject(new Error("Please allow location access to verify you are at the restaurant."))
            );
        }
    });
}

async function placeOrder(tableSlug) {
    if (cart.length === 0) {
        alert("Your cart is empty.");
        return;
    }

    const shell = document.querySelector(".app-shell");
    const enforceGeofence = shell && shell.dataset.geofence === "true";
    let payload = { items: cart };

    if (enforceGeofence) {
        try {
            const coords = await getBrowserLocation();
            payload.lat = coords.lat;
            payload.lon = coords.lon;
        } catch (err) {
            alert(err.message);
            return;
        }
    }

    try {
        const res = await fetch(`/api/t/${tableSlug}/order/`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": getCSRFToken()
            },
            body: JSON.stringify(payload)
        });

        if (res.ok) {
            cart = [];
            window.location.reload();
        } else {
            const errText = await res.text();
            alert(`Order failed (${res.status}): ${errText}`);
        }
    } catch (err) {
        alert("Network error sending order: " + err.message);
    }
}

async function sendAlert(tableSlug, alertType) {
    const res = await fetch(`/api/t/${tableSlug}/alert/`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCSRFToken()
        },
        body: JSON.stringify({ alert_type: alertType })
    });
    if (res.ok) {
        document.getElementById("waiterModal").close();
        alert("Request sent to staff!");
    } else {
        alert("Failed to send alert (" + res.status + ")");
    }
}

function setTip(amount) {
    currentTip = amount;
    recalculateBill();
}

function recalculateBill() {
    const baseEl = document.getElementById("baseSubtotal");
    if (!baseEl) return;
    const base = parseFloat(baseEl.dataset.amount || 0);
    const split = parseInt(document.getElementById("splitCount").value || 1);
    const perPerson = (base + currentTip) / split;
    document.getElementById("perPersonAmount").textContent = `₹${perPerson.toFixed(2)}`;
}

async function completePayment(tableSlug) {
    const splitCount = parseInt(document.getElementById("splitCount").value || 1);
    const method = document.getElementById("payMethod").value;
    const res = await fetch(`/api/t/${tableSlug}/pay/`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCSRFToken()
        },
        body: JSON.stringify({ tip: currentTip, split_count: splitCount, payment_method: method })
    });
    if (res.ok) {
        alert("Payment recorded! Thank you for dining with us.");
        window.location.href = `/t/${tableSlug}/`;
    } else {
        alert("Payment failed (" + res.status + ")");
    }
}