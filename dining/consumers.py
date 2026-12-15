import json
import time
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from .models import Restaurant, RestaurantStaff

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

STRING_FIELD_LIMITS = {
    "player": 40,
    "name": 40,
    "table": 20,
    "choice": 80,
    "prompt": 120,
}


class RestaurantRealtimeConsumer(AsyncWebsocketConsumer):
    @database_sync_to_async
    def _validate_access(self, restro_slug, user):
        restro = Restaurant.objects.filter(slug=restro_slug, is_active=True).first()
        if not restro:
            return False, False
        if not (user and user.is_authenticated and user.is_active):
            return True, False
        if user.is_superuser:
            return True, True
        is_restro_staff = RestaurantStaff.objects.filter(user=user, restaurant=restro).exists()
        return True, is_restro_staff

    async def connect(self):
        self.restro_slug = self.scope["url_route"]["kwargs"].get("restro_slug", "")
        user = self.scope.get("user")
        exists, is_staff = await self._validate_access(self.restro_slug, user)
        if not exists:
            await self.close(code=4004)
            return

        self.room_group_name = f"restaurant_live_{self.restro_slug}"
        self._msg_timestamps = []
        self.is_staff = is_staff
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, "room_group_name"):
            await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    def _is_rate_limited(self, limit=25, window_secs=10):
        now = time.monotonic()
        self._msg_timestamps = [t for t in self._msg_timestamps if now - t < window_secs]
        if len(self._msg_timestamps) >= limit:
            return True
        self._msg_timestamps.append(now)
        return False

    def _sanitize_game_payload(self, data):
        cleaned = {"event": str(data["event"])}
        for key, value in data.items():
            if key == "event":
                continue
            if isinstance(value, str):
                max_len = STRING_FIELD_LIMITS.get(key, 120)
                cleaned[key] = value[:max_len]
            elif isinstance(value, (int, float, bool)) or value is None:
                cleaned[key] = value
            elif isinstance(value, (list, dict)):
                serialized = json.dumps(value)
                if len(serialized) <= 2048:
                    cleaned[key] = value
        return cleaned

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

        payload = self._sanitize_game_payload(data)
        await self.channel_layer.group_send(
            self.room_group_name,
            {"type": "broadcast_event", "payload": payload},
        )

    async def broadcast_event(self, event):
        payload = event.get("payload") or {}
        event_name = str(payload.get("event", ""))

        if event_name in STAFF_ONLY_EVENTS and not self.is_staff:
            return

        await self.send(text_data=json.dumps(payload))