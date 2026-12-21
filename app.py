import threading
import time
from typing import Any, Dict, Optional
from flask import Flask, jsonify, request
import requests
from config import Config
from customer_flow import handle_customer_message
from database import db, get_business_by_phone_number_id
from owner_commands import handle_owner_command
from scheduler import run_report_for_business

app = Flask(__name__)

DEDUP_TTL_SECONDS = 3600
_seen_message_ids: Dict[str, float] = {}
_seen_lock = threading.Lock()

IMAGE_COOLDOWN_SECONDS = 3600
_image_sent_at: Dict[str, float] = {}
_image_lock = threading.Lock()


def _is_duplicate_message(message_id: Optional[str]) -> bool:
    if not message_id:
        return False

    now = time.monotonic()
    with _seen_lock:
        expired = [k for k, ts in _seen_message_ids.items() if now - ts > DEDUP_TTL_SECONDS]
        for k in expired:
            del _seen_message_ids[k]
        if message_id in _seen_message_ids:
            return True
        _seen_message_ids[message_id] = now

    # Persistent dedup across Render restarts/cold starts (requires unique index on message_id)
    try:
        col = db["processed_messages"]
        col.insert_one({"message_id": message_id, "created_at": time.time()})
        return False
    except Exception as exc:
        if "duplicate" in str(exc).lower() or "e11000" in str(exc).lower():
            return True
        print(f"[DEDUP DB WARN]: {exc}")
        return False


def _should_send_info_image(business_id: str, sender_phone: str, text: str) -> bool:
    key = f"{business_id}:{sender_phone}"
    lower = text.lower().strip()
    now = time.monotonic()

    with _image_lock:
        last = _image_sent_at.get(key, 0.0)
        if any(word in lower for word in ("menu", "info", "price", "prices", "hi", "hello", "hey")):
            if now - last > 30:
                _image_sent_at[key] = now
                return True
            return False

        if now - last > IMAGE_COOLDOWN_SECONDS:
            _image_sent_at[key] = now
            return True
        return False


def send_whatsapp_text(phone_number_id: str, to_phone: str, body: Optional[str]) -> None:
    if not body:
        return

    if not Config.WHATSAPP_TOKEN:
        print(f"[DEV REPLY -> {to_phone} via {phone_number_id}]: {body}")
        return

    url = f"https://graph.facebook.com/{Config.WHATSAPP_API_VERSION}/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {Config.WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": str(to_phone),
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=15)
    if not resp.ok:
        print(f"[WhatsApp Send Error {resp.status_code}]: {resp.text}")


def send_whatsapp_image(
    phone_number_id: str,
    to_phone: str,
    caption: Optional[str] = None,
    media_id: Optional[str] = None,
    image_url: Optional[str] = None,
) -> None:
    if not media_id and not image_url:
        return

    if not Config.WHATSAPP_TOKEN:
        print(f"[DEV IMAGE -> {to_phone}]: id={media_id} url={image_url} caption={caption}")
        return

    image_obj: Dict[str, Any] = {"id": media_id} if media_id else {"link": image_url}
    if caption:
        image_obj["caption"] = caption[:1024]

    url = f"https://graph.facebook.com/{Config.WHATSAPP_API_VERSION}/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {Config.WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": str(to_phone),
        "type": "image",
        "image": image_obj,
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=20)
    if not resp.ok:
        print(f"[WhatsApp Image Error {resp.status_code}]: {resp.text}")


def extract_incoming_message(payload: Dict[str, Any]) -> Optional[Dict[str, str]]:
    try:
        entry = payload["entry"][0]
        change = entry["changes"][0]
        value = change["value"]
        messages = value.get("messages")
        if not messages:
            return None
        msg = messages[0]
        if msg.get("type") != "text":
            return None
        return {
            "message_id": str(msg.get("id", "")),
            "phone_number_id": str(value["metadata"]["phone_number_id"]),
            "sender_phone": str(msg["from"]),
            "text": msg["text"]["body"].strip(),
        }
    except (KeyError, IndexError, TypeError):
        return None


def _process_webhook_payload(data: Dict[str, Any]) -> None:
    try:
        incoming = extract_incoming_message(data)
        if not incoming:
            return

        msg_id = incoming.get("message_id")
        if _is_duplicate_message(msg_id):
            print(f"[DEDUP SKIP] message_id={msg_id}")
            return

        business = get_business_by_phone_number_id(incoming["phone_number_id"])
        if not business:
            return

        sender_phone = incoming["sender_phone"]
        owner_phone = str(business.get("owner_phone", ""))
        text = incoming["text"]

        print(f"[WEBHOOK EXEC] message_id={msg_id} from={sender_phone} text={text!r}")

        if owner_phone and sender_phone == owner_phone:
            reply = handle_owner_command(
                text,
                business,
                on_trigger_pdf=run_report_for_business,
            )
        else:
            business_id = str(business.get("_id", incoming["phone_number_id"]))
            image_url = business.get("menu_image_url")
            media_id = business.get("menu_media_id")
            if (image_url or media_id) and _should_send_info_image(business_id, sender_phone, text):
                send_whatsapp_image(
                    incoming["phone_number_id"],
                    sender_phone,
                    caption=business.get("business_summary"),
                    media_id=media_id,
                    image_url=image_url,
                )
            reply = handle_customer_message(text, sender_phone, business)

        send_whatsapp_text(incoming["phone_number_id"], sender_phone, reply)
    except Exception as exc:
        print(f"[WEBHOOK ERROR]: {exc}")


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/webhook", methods=["GET"])
def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == Config.WHATSAPP_VERIFY_TOKEN:
        return challenge, 200
    return "Forbidden", 403


@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.get_json(silent=True) or {}
    threading.Thread(target=_process_webhook_payload, args=(data,), daemon=True).start()
    return jsonify({"status": "accepted"}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)