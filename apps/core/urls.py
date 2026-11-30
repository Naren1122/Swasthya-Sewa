from django.urls import path

from .views import chatbot_reply

app_name = "core"

urlpatterns = [
    path("assistant/chat/", chatbot_reply, name="chatbot_reply"),
]
