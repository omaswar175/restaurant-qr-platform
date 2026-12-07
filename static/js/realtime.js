const protocol = window.location.protocol === "https:" ? "wss://" : "ws://";
const socket = new WebSocket(`${protocol}${window.location.host}/ws/live/`);

function getSafeCSRFToken() {
    if (typeof getCSRFToken === "function") {
        return getCSRFToken();
    }
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
}

socket.onmessage = function (e) {
    const data = JSON.parse(e.data);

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

    // Refresh KDS or Floor Map automatically on live order/alert events
    if (["NEW_ORDER", "WAITER_ALERT", "TABLE_UPDATE", "ORDER_STATUS"].includes(data.event)) {
        window.location.reload();
    }
};

async function markOrderReady(orderId) {
    await fetch(`/api/order/${orderId}/status/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getSafeCSRFToken() },
        body: JSON.stringify({ status: "READY" })
    });
    window.location.reload();
}

async function resolveAlert(alertId) {
    await fetch(`/api/alert/${alertId}/resolve/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getSafeCSRFToken() }
    });
    window.location.reload();
}