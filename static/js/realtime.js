if (typeof window.getRestroPrefix !== "function") {
    window.getRestroPrefix = function getRestroPrefix() {
        const container = document.querySelector("[data-restro-slug]");
        const slug =
            (typeof RESTRO_SLUG !== "undefined" ? RESTRO_SLUG : "") ||
            container?.dataset.restroSlug ||
            window.location.pathname.split("/").filter(Boolean)[0] ||
            "";
        return slug ? `/${slug}` : "";
    };
}

if (typeof window.getSafeCSRFToken !== "function") {
    window.getSafeCSRFToken = function getSafeCSRFToken() {
        if (typeof getCSRFToken === "function") {
            const customToken = getCSRFToken();
            if (customToken) return customToken;
        }
        const input = document.querySelector("[name=csrfmiddlewaretoken]");
        if (input && input.value) return input.value;
        const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    };
}

(function initRealtimeBridge() {
    const wsProto = window.location.protocol === "https:" ? "wss://" : "ws://";
    let rtSocket = null;
    let reconnectTimer = null;

    function handleRealtimeMessage(e) {
        let data;
        try {
            data = JSON.parse(e.data);
        } catch (err) {
            return;
        }

        const evt = data.event || data.type;

        if (evt === "WAITER_ALERT") {
            const reasonEl = document.getElementById(`table-reason-${data.table}`);
            if (reasonEl && data.alert_type) {
                reasonEl.textContent = `☕ ${data.alert_type}`;
            }
        }

        if (evt === "TABLE_UPDATE") {
            const reasonEl = document.getElementById(`table-reason-${data.table}`);
            if (reasonEl && data.status !== "HELP" && data.status !== "BILL") {
                reasonEl.textContent = "";
            }
        }

        // Only force reload on legacy pages without smooth AJAX sync
        const hasSmoothSync = Boolean(
            document.getElementById("floorTablesGrid") ||
            document.getElementById("kdsGrid") ||
            document.getElementById("liveBillsMonitor")
        );
        if (!hasSmoothSync && ["NEW_ORDER", "WAITER_ALERT", "TABLE_UPDATE", "ORDER_STATUS"].includes(evt)) {
            window.location.reload();
        }
    }

    function connectRealtime() {
        if (reconnectTimer) {
            clearTimeout(reconnectTimer);
            reconnectTimer = null;
        }
        try {
            rtSocket = new WebSocket(`${wsProto}${window.location.host}/ws/live${window.getRestroPrefix()}/`);
            window.socket = rtSocket;
            rtSocket.onmessage = handleRealtimeMessage;
            rtSocket.onclose = () => {
                reconnectTimer = setTimeout(connectRealtime, 2500);
            };
            rtSocket.onerror = () => {
                try {
                    rtSocket.close();
                } catch (err) {}
            };
        } catch (err) {
            reconnectTimer = setTimeout(connectRealtime, 3000);
        }
    }

    connectRealtime();
})();

async function markOrderReady(orderId) {
    const res = await fetch(`${window.getRestroPrefix()}/api/order/${orderId}/status/`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": window.getSafeCSRFToken(),
        },
        body: JSON.stringify({ status: "READY" }),
    });
    if (res.ok) {
        window.location.reload();
    }
}

async function resolveAlert(alertId) {
    const res = await fetch(`${window.getRestroPrefix()}/api/alert/${alertId}/resolve/`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": window.getSafeCSRFToken(),
        },
    });
    if (!res.ok) return;

    const alertEl = document.getElementById(`alert-${alertId}`);
    if (alertEl) {
        alertEl.remove();
        const feed = document.getElementById("alertsFeed");
        if (feed && feed.querySelectorAll(".alert-item").length === 0 && !document.getElementById("noAlertsMsg")) {
            feed.innerHTML = `<p id="noAlertsMsg">All café tables served — no pending barista/server alerts.</p>`;
        }
    } else {
        window.location.reload();
    }
}