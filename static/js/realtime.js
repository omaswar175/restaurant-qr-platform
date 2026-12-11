function getRestroPrefix() {
    const container = document.querySelector("[data-restro-slug]");
    const slug =
        (typeof RESTRO_SLUG !== "undefined" ? RESTRO_SLUG : "") ||
        container?.dataset.restroSlug ||
        window.location.pathname.split("/").filter(Boolean)[0] ||
        "";
    return slug ? `/${slug}` : "";
}

const protocol = window.location.protocol === "https:" ? "wss://" : "ws://";
const socket = new WebSocket(`${protocol}${window.location.host}/ws/live${getRestroPrefix()}/`);

function getSafeCSRFToken() {
    if (typeof getCSRFToken === "function") {
        return getCSRFToken();
    }
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
}

socket.onmessage = function (e) {
    let data;
    try {
        data = JSON.parse(e.data);
    } catch (err) {
        return;
    }

    if (data.event === "WAITER_ALERT") {
        const reasonEl = document.getElementById(`table-reason-${data.table}`);
        if (reasonEl && data.alert_type) {
            reasonEl.textContent = `🔔 ${data.alert_type}`;
        }
    }

    if (data.event === "TABLE_UPDATE") {
        const reasonEl = document.getElementById(`table-reason-${data.table}`);
        if (reasonEl && data.status !== "HELP" && data.status !== "BILL") {
            reasonEl.textContent = "";
        }
    }

    // Only force reload on legacy pages without smooth AJAX sync
    const hasSmoothSync = Boolean(document.getElementById("floorTablesGrid") || document.getElementById("kdsGrid"));
    if (!hasSmoothSync && ["NEW_ORDER", "WAITER_ALERT", "TABLE_UPDATE", "ORDER_STATUS"].includes(data.event)) {
        window.location.reload();
    }
};

async function markOrderReady(orderId) {
    await fetch(`${getRestroPrefix()}/api/order/${orderId}/status/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getSafeCSRFToken() },
        body: JSON.stringify({ status: "READY" })
    });
    window.location.reload();
}

async function resolveAlert(alertId) {
    await fetch(`${getRestroPrefix()}/api/alert/${alertId}/resolve/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getSafeCSRFToken() }
    });
    const alertEl = document.getElementById(`alert-${alertId}`);
    if (alertEl) {
        alertEl.remove();
    } else {
        window.location.reload();
    }
}