import json
import logging

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 1000
MAX_HISTORY_TURNS = 10

SYSTEM_INSTRUCTION = (
    "You are the Swasthya-Sewa Assistant, a helpful and concise guide for "
    "Swasthya-Sewa (a healthcare booking and teleconsultation platform in Nepal). "
    "Help patients find the right medical specialty or doctor, explain how to "
    "book appointments, pay via eSewa/Khalti, or join telemedicine video calls. "
    "Keep replies brief (2-4 short sentences). Never diagnose conditions or "
    "prescribe medication; for severe or emergency symptoms, advise seeking "
    "immediate emergency medical care."
)


@require_POST
def chatbot_reply(request):
    """Handle floating assistant chat messages using the Gemini API."""
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON payload."}, status=400)

    if payload.get("reset"):
        request.session.pop("chatbot_history", None)
        return JsonResponse({"ok": True})

    user_message = (payload.get("message") or "").strip()
    if not user_message:
        return JsonResponse({"error": "Please enter a message."}, status=400)
    if len(user_message) > MAX_MESSAGE_LENGTH:
        return JsonResponse(
            {"error": f"Message must be {MAX_MESSAGE_LENGTH} characters or fewer."},
            status=400,
        )

    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if not api_key:
        return JsonResponse(
            {"error": "Gemini assistant is not configured (missing GEMINI_API_KEY)."},
            status=503,
        )

    history_data = request.session.get("chatbot_history", [])
    history = [
        types.Content(
            role=turn["role"],
            parts=[types.Part.from_text(text=turn["text"])],
        )
        for turn in history_data
        if turn.get("role") in ("user", "model") and turn.get("text")
    ]

    primary_model = getattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")
    fallback_model = "gemini-3.5-flash-lite"
    models_to_try = [primary_model] if primary_model == fallback_model else [primary_model, fallback_model]

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=15000),
    )
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        temperature=0.5,
        max_output_tokens=300,
    )

    reply_text = ""
    last_error = None
    for model_name in models_to_try:
        try:
            chat = client.chats.create(
                model=model_name,
                config=config,
                history=history,
            )
            response = chat.send_message(user_message)
            reply_text = (response.text or "").strip() or "I couldn't generate a response right now."
            last_error = None
            break
        except Exception as exc:
            last_error = exc
            logger.warning("Gemini request failed on model %s: %s", model_name, exc)

    if last_error is not None:
        logger.exception("Gemini chatbot request failed on all models", exc_info=last_error)
        return JsonResponse(
            {"error": "Assistant is temporarily unavailable. Please try again."},
            status=502,
        )

    updated_history = history_data + [
        {"role": "user", "text": user_message},
        {"role": "model", "text": reply_text},
    ]
    request.session["chatbot_history"] = updated_history[-(MAX_HISTORY_TURNS * 2):]

    return JsonResponse({"reply": reply_text})
