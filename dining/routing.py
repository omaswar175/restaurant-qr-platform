from django.urls import re_path
from . import consumers

websocket_urlpatterns = [
    re_path(r"ws/live/(?P<restro_slug>[\w-]+)/$", consumers.RestaurantRealtimeConsumer.as_asgi()),
]