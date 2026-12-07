import json
from channels.generic.websocket import AsyncWebsocketConsumer


class RestaurantRealtimeConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.room_group_name = "restaurant_live"
        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.room_group_name, self.channel_name)

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return

        if str(data.get("event", "")).startswith("GAME_"):
            await self.channel_layer.group_send(
                self.room_group_name,
                {"type": "broadcast_event", "payload": data},
            )

    async def broadcast_event(self, event):
        await self.send(text_data=json.dumps(event["payload"]))