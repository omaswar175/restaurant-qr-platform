const protocol = window.location.protocol === "https:" ? "wss://" : "ws://";
const socket = new WebSocket(`${protocol}${window.location.host}/ws/live/`);

socket.onmessage = function (e) {
    const data = JSON.parse(e.data);
    // Refresh KDS or Floor Map automatically on live order/alert events
    if (["NEW_ORDER", "WAITER_ALERT", "TABLE_UPDATE", "ORDER_STATUS"].includes(data.event)) {
        window.location.reload();
    }
};

async function markOrderReady(orderId) {
    await fetch(`/api/order/${orderId}/status/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getCSRFToken() },
        body: JSON.stringify({ status: "READY" })
    });
    window.location.reload();
}

async function resolveAlert(alertId) {
    await fetch(`/api/alert/${alertId}/resolve/`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": getCSRFToken() }
    });
    window.location.reload();
}