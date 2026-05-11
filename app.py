import os
import json
import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, request, abort
from twilio.request_validator import RequestValidator
from twilio.twiml.messaging_response import MessagingResponse
import requests
import openai
from dotenv import load_dotenv

import drive_client

load_dotenv()

# ---------------------------------------------------------------------------
# Config — all values from .env, never hardcoded
# ---------------------------------------------------------------------------
ACCOUNT_SID     = os.environ["TWILIO_ACCOUNT_SID"]
AUTH_TOKEN      = os.environ["TWILIO_AUTH_TOKEN"]
DRIVE_FOLDER_ID = os.environ.get("DRIVE_TEAM_INBOX_FOLDER_ID")
TEAM_INBOX      = Path(os.environ["TEAM_INBOX_PATH"]) if os.environ.get("TEAM_INBOX_PATH") else None
SIDS_FILE       = Path(os.environ.get("PROCESSED_SIDS_PATH", "processed_sids.json"))

if not DRIVE_FOLDER_ID and not TEAM_INBOX:
    raise RuntimeError("Set DRIVE_TEAM_INBOX_FOLDER_ID or TEAM_INBOX_PATH — at least one delivery method required")

openai_client = openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"])

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def public_url() -> str:
    """Reconstruct the public HTTPS URL Twilio signed — works behind ngrok/Railway."""
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    host  = request.headers.get("X-Forwarded-Host", request.host)
    return f"{proto}://{host}{request.path}"


def signature_valid() -> bool:
    return RequestValidator(AUTH_TOKEN).validate(
        public_url(),
        request.form.to_dict(),
        request.headers.get("X-Twilio-Signature", ""),
    )


def load_sids() -> set:
    if SIDS_FILE.exists():
        return set(json.loads(SIDS_FILE.read_text(encoding="utf-8")))
    return set()


def mark_sid(sid: str) -> None:
    sids = load_sids()
    sids.add(sid)
    SIDS_FILE.write_text(json.dumps(sorted(sids), indent=2), encoding="utf-8")


def sender_slug(sender: str) -> str:
    # "whatsapp:+19048941380" → "19048941380"
    return sender.replace("whatsapp:", "").replace("+", "").strip()


def inbox_filename(sender: str) -> str:
    ts   = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M")
    slug = sender_slug(sender)
    return f"{ts}_whatsapp_{slug}.md"


def write_md(filename: str, frontmatter: dict, body: str) -> None:
    fm      = "\n".join(f"{k}: {v}" for k, v in frontmatter.items())
    content = f"---\n{fm}\n---\n\n{body}\n"
    if DRIVE_FOLDER_ID:
        drive_client.write_file(filename, content, DRIVE_FOLDER_ID)
    else:
        (TEAM_INBOX / filename).write_text(content, encoding="utf-8")


def transcribe_voice(media_url: str) -> str:
    resp = requests.get(media_url, auth=(ACCOUNT_SID, AUTH_TOKEN), timeout=60)
    resp.raise_for_status()
    ct  = resp.headers.get("Content-Type", "audio/ogg").split(";")[0]
    ext = {"audio/ogg": ".ogg", "audio/mpeg": ".mp3",
           "audio/mp4": ".mp4", "audio/wav": ".wav"}.get(ct, ".ogg")
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as f:
        f.write(resp.content)
        tmp = Path(f.name)
    try:
        with tmp.open("rb") as audio:
            return openai_client.audio.transcriptions.create(
                model="whisper-1", file=audio
            ).text
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------

@app.route("/webhook", methods=["POST"])
def webhook():
    if not signature_valid():
        log.warning("Rejected unsigned request from %s", request.remote_addr)
        abort(403)

    sid       = request.form.get("MessageSid", "")
    sender    = request.form.get("From", "unknown")
    body      = request.form.get("Body", "").strip()
    num_media = int(request.form.get("NumMedia", 0))
    ts        = datetime.now(timezone.utc).isoformat()

    log.info("Inbound  sid=%s  from=%s  media=%d", sid, sender, num_media)

    if sid in load_sids():
        log.info("Duplicate sid=%s — skipped", sid)
        return str(MessagingResponse()), 200

    try:
        is_audio = (
            num_media > 0
            and request.form.get("MediaContentType0", "").startswith("audio/")
        )

        if is_audio:
            transcript = transcribe_voice(request.form["MediaUrl0"])
            filename = inbox_filename(sender)
            write_md(filename, {
                "source": "whatsapp",
                "type": "voice-note",
                "from": sender,
                "timestamp": ts,
                "twilio_sid": sid,
            }, transcript)
            log.info("Voice note transcribed → %s", filename)

        else:
            text = body if body else f"[{request.form.get('MediaContentType0', 'attachment')}]"
            filename = inbox_filename(sender)
            write_md(filename, {
                "source": "whatsapp",
                "type": "text",
                "from": sender,
                "timestamp": ts,
                "twilio_sid": sid,
            }, text)
            log.info("Text message → %s", filename)

        mark_sid(sid)

    except Exception:
        # Return 200 to prevent Twilio retries — failure is already in the log
        log.exception("Failed to process sid=%s", sid)

    return str(MessagingResponse()), 200


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.route("/health")
def health():
    return {"status": "ok"}, 200


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if TEAM_INBOX:
        TEAM_INBOX.mkdir(parents=True, exist_ok=True)
    port = int(os.environ.get("PORT", 5000))
    log.info("WhatsApp webhook listening on port %d", port)
    delivery = f"Drive folder {DRIVE_FOLDER_ID}" if DRIVE_FOLDER_ID else str(TEAM_INBOX)
    log.info("Delivery → %s", delivery)
    app.run(host="0.0.0.0", port=port, debug=False)
