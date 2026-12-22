import os
import sys
import json
import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / 'tools'))
from audio_transcription import transcribe_cloud

from flask import Flask, request, abort
from twilio.request_validator import RequestValidator
from twilio.twiml.messaging_response import MessagingResponse
import requests
from dotenv import load_dotenv

import drive_client

load_dotenv()

# ---------------------------------------------------------------------------
# Config — all values from .env, never hardcoded
# ---------------------------------------------------------------------------
ACCOUNT_SID     = os.environ["TWILIO_ACCOUNT_SID"]
AUTH_TOKEN      = os.environ["TWILIO_AUTH_TOKEN"]
OPENAI_API_KEY  = os.environ["OPENAI_API_KEY"]
DRIVE_FOLDER_ID = os.environ.get("DRIVE_TEAM_INBOX_FOLDER_ID")
TEAM_INBOX      = Path(os.environ["TEAM_INBOX_PATH"]) if os.environ.get("TEAM_INBOX_PATH") else None
SIDS_FILE       = Path(os.environ.get("PROCESSED_SIDS_PATH", "processed_sids.json"))

if not DRIVE_FOLDER_ID and not TEAM_INBOX:
    raise RuntimeError("Set DRIVE_TEAM_INBOX_FOLDER_ID or TEAM_INBOX_PATH — at least one delivery method required")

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


def inbox_filename(sender: str, sid: str) -> str:
    # The sid suffix keeps messages received in the same minute from sharing a name.
    ts   = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M")
    slug = sender_slug(sender)
    return f"{ts}_whatsapp_{slug}_{sid[-8:]}.md"


def write_md(filename: str, frontmatter: dict, body: str) -> None:
    fm      = "\n".join(f"{k}: {v}" for k, v in frontmatter.items())
    content = f"---\n{fm}\n---\n\n{body}\n"
    if DRIVE_FOLDER_ID:
        drive_client.write_file(filename, content, DRIVE_FOLDER_ID)
    else:
        (TEAM_INBOX / filename).write_text(content, encoding="utf-8")


def transcribe_voice(media_url: str) -> str:
    log.info("voice_download_start media_url_prefix=%s", media_url[:40])
    try:
        resp = requests.get(media_url, auth=(ACCOUNT_SID, AUTH_TOKEN), timeout=60)
    except requests.exceptions.RequestException as exc:
        log.error("voice_download_network_error exc=%s", exc)
        raise
    if not resp.ok:
        log.error(
            "voice_download_failed status=%s reason=%s body_prefix=%s",
            resp.status_code, resp.reason, resp.text[:200],
        )
    resp.raise_for_status()
    ct  = resp.headers.get("Content-Type", "audio/ogg").split(";")[0].strip()
    log.info("voice_download_ok content_type=%s bytes=%d", ct, len(resp.content))
    ext = {"audio/ogg": ".ogg", "audio/mpeg": ".mp3",
           "audio/mp4": ".mp4", "audio/wav": ".wav"}.get(ct, ".ogg")
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as f:
        f.write(resp.content)
        tmp = Path(f.name)
    try:
        transcript = transcribe_cloud(tmp, OPENAI_API_KEY)
        if transcript is None:
            raise RuntimeError("Whisper transcription returned no result")
        log.info("whisper_ok chars=%d", len(transcript))
        return transcript
    finally:
        tmp.unlink(missing_ok=True)


def _download_media(media_url: str, md_filename: str, content_type: str) -> str | None:
    """
    Download a Twilio media attachment (image or PDF) using Basic auth.
    Saves as a companion file alongside the .md — same base name, appropriate extension.
    Returns the companion filename or None if download/save fails. Never raises.
    """
    ct = content_type.split(";")[0].strip()
    ext_map = {
        "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
        "image/gif": ".gif", "image/webp": ".webp",
        "application/pdf": ".pdf",
    }
    ext = ext_map.get(ct, ".bin")
    companion = md_filename.replace(".md", "") + ext
    try:
        resp = requests.get(media_url, auth=(ACCOUNT_SID, AUTH_TOKEN), timeout=60)
        if not resp.ok:
            log.error(
                "media_download_failed ct=%s status=%s reason=%s",
                ct, resp.status_code, resp.reason,
            )
            resp.raise_for_status()
        log.info("media_download_ok ct=%s bytes=%d companion=%s", ct, len(resp.content), companion)
        if DRIVE_FOLDER_ID:
            drive_client.write_binary_file(companion, resp.content, ct, DRIVE_FOLDER_ID)
        elif TEAM_INBOX:
            (TEAM_INBOX / companion).write_bytes(resp.content)
        return companion
    except Exception as exc:
        log.error("media_download_error companion=%s exc=%s", companion, exc)
        return None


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
            filename = inbox_filename(sender, sid)
            write_md(filename, {
                "source": "whatsapp",
                "type": "voice-note",
                "from": sender,
                "timestamp": ts,
                "twilio_sid": sid,
            }, transcript)
            log.info("Voice note transcribed → %s", filename)

        else:
            media_ct  = request.form.get("MediaContentType0", "") if num_media > 0 else ""
            media_url0 = request.form.get("MediaUrl0", "")          if num_media > 0 else ""
            is_image  = media_ct.startswith("image/")
            is_pdf    = media_ct == "application/pdf"

            text = body if body else (f"[{media_ct}]" if media_ct else "[attachment]")
            msg_type = "image" if is_image else ("document" if is_pdf else "text")
            filename = inbox_filename(sender, sid)

            fm: dict = {
                "source":    "whatsapp",
                "type":      msg_type,
                "from":      sender,
                "timestamp": ts,
                "twilio_sid": sid,
            }
            if (is_image or is_pdf) and media_url0:
                fm["media_url"] = media_url0
                companion = _download_media(media_url0, filename, media_ct)
                if companion:
                    fm["media_companion"] = companion
                    log.info("media_companion_saved companion=%s", companion)

            write_md(filename, fm, text)
            log.info("%s message → %s", msg_type.title(), filename)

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
