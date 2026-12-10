import json
import time
from channels.generic.websocket import AsyncWebsocketConsumer

ALLOWED_CLIENT_GAME_EVENTS = {
    "GAME_SYNC_REQ",
    "GAME_FULL_STATE",
    "GAME_TAB_SWITCH",
    "GAME_TTT_MOVE",
    "GAME_TTT_RESET",
    "GAME_TTT_MODE",
    "GAME_TRIVIA_SCORE",
    "GAME_TRIVIA_NEXT",
    "GAME_CHARADES",
    "GAME_POLL_VOTE",
    "GAME_POLL_ADD_CHOICE",
    "GAME_POLL_NEXT",
}

STAFF_ONLY_EVENTS = {
    "WAITER_ALERT",
    "WAITLIST_UPDATE",
}


class RestaurantRealtimeConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.room_group_name = "restaurant_live"
        self._msg_timestamps = []
        user = self.scope.get("user")
        self.is_staff = bool(
            user and user.is_authenticated and user.is_active and (user.is_staff or user.is_superuser)
        )
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    def _is_rate_limited(self, limit=25, window_secs=10):
        now = time.monotonic()
        self._msg_timestamps = [t for t in self._msg_timestamps if now - t < window_secs]
        if len(self._msg_timestamps) >= limit:
            return True
        self._msg_timestamps.append(now)
        return False

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data or len(text_data) > 4096:
            return
        if self._is_rate_limited():
            return

        try:
            data = json.loads(text_data)
        except (ValueError, TypeError):
            return

        if not isinstance(data, dict):
            return

        event_name = str(data.get("event", ""))
        if event_name not in ALLOWED_CLIENT_GAME_EVENTS:
            return

        # Sanitize string fields to prevent oversized/HTML payloads
        if "player" in data:
            data["player"] = str(data["player"])[:40]
        if "name" in data:
            data["name"] = str(data["name"])[:40]

        await self.channel_layer.group_send(
            self.room_group_name,
            {"type": "broadcast_event", "payload": data},
        )

    async def broadcast_event(self, event):
        payload = event.get("payload") or {}
        event_name = str(payload.get("event", ""))

        # Do not leak staff-only waiter alerts or waitlist guest names to unauthenticated customer sockets
        if event_name in STAFF_ONLY_EVENTS and not self.is_staff:
            return

        await self.send(text_data=json.dumps(payload))