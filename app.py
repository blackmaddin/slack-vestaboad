from flask import Flask, request, jsonify, render_template, redirect, abort, session, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
from werkzeug.middleware.proxy_fix import ProxyFix
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import os
import re
import threading
import requests
import logging
import hashlib
import hmac
import secrets
import time


def env_flag(name, default):
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


app = Flask(__name__)
app.config['TEMPLATES_AUTO_RELOAD'] = True  # damit Templates automatisch neu geladen werden
load_dotenv()
RATE_LIMIT_STORAGE_URI = os.environ.get("RATE_LIMIT_STORAGE_URI", "memory://")

# Only trust X-Forwarded-For when the app is known to sit behind a reverse proxy;
# otherwise clients could spoof their address and bypass the rate limit.
TRUSTED_PROXY_COUNT = int(os.environ.get("TRUSTED_PROXY_COUNT", "0"))
if TRUSTED_PROXY_COUNT > 0:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUSTED_PROXY_COUNT, x_proto=0, x_host=0)

# 🔐 Rate Limiter initialisieren
limiter = Limiter(key_func=get_remote_address, storage_uri=RATE_LIMIT_STORAGE_URI)
limiter.init_app(app)

# 🔑 API Keys aus Umgebungsvariablen
VB_API_KEY = os.environ.get("VESTABOARD_API_KEY")
VB_API_SECRET = os.environ.get("VESTABOARD_API_SECRET")
VB_SUBSCRIPTION_ID = os.environ.get("VESTABOARD_SUBSCRIPTION_ID")
SLACK_SIGNING_SECRET = os.environ.get("SLACK_SIGNING_SECRET")
SLACK_VERIFICATION_TOKEN = os.environ.get("SLACK_VERIFICATION_TOKEN")
WEB_SECRET_PATH = os.environ.get("WEB_SECRET_PATH")
WEB_FORM_TOKEN = os.environ.get("WEB_FORM_TOKEN")
FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY")
MAX_MESSAGE_LENGTH = int(os.environ.get("MAX_MESSAGE_LENGTH", "200"))
WEB_FORM_TOKEN_REQUIRED = env_flag("WEB_FORM_TOKEN_REQUIRED", "true")
# Optional comma-separated channel IDs; empty means every channel the app receives events for.
SLACK_ALLOWED_CHANNELS = frozenset(
    c.strip() for c in os.environ.get("SLACK_ALLOWED_CHANNELS", "").split(",") if c.strip()
)

if not (VB_API_KEY and VB_API_SECRET and VB_SUBSCRIPTION_ID):
    raise RuntimeError("Missing Vestaboard credentials in environment.")
if not WEB_SECRET_PATH:
    raise RuntimeError("Missing WEB_SECRET_PATH in environment.")
if WEB_FORM_TOKEN_REQUIRED and not WEB_FORM_TOKEN:
    raise RuntimeError("Missing WEB_FORM_TOKEN in environment.")
if not FLASK_SECRET_KEY:
    raise RuntimeError("Missing FLASK_SECRET_KEY in environment.")

# The placeholders in .env.example are public, so they must never act as secrets.
PLACEHOLDERS = ("replace_me", "replace_with_random_hex")
for _name, _value in {
    "VESTABOARD_API_KEY": VB_API_KEY,
    "VESTABOARD_API_SECRET": VB_API_SECRET,
    "VESTABOARD_SUBSCRIPTION_ID": VB_SUBSCRIPTION_ID,
    "SLACK_SIGNING_SECRET": SLACK_SIGNING_SECRET,
    "SLACK_VERIFICATION_TOKEN": SLACK_VERIFICATION_TOKEN,
    "WEB_SECRET_PATH": WEB_SECRET_PATH,
    "WEB_FORM_TOKEN": WEB_FORM_TOKEN if WEB_FORM_TOKEN_REQUIRED else None,
    "FLASK_SECRET_KEY": FLASK_SECRET_KEY,
}.items():
    if _value in PLACEHOLDERS:
        raise RuntimeError(f"{_name} still has the placeholder value from .env.example.")

app.secret_key = FLASK_SECRET_KEY
app.config.update(
    SESSION_COOKIE_SECURE=env_flag("SESSION_COOKIE_SECURE", "true"),
    SESSION_COOKIE_SAMESITE="Strict",
    MAX_CONTENT_LENGTH=1024 * 1024,
)

# 📦 Logging
logging.basicConfig(level=logging.INFO)
app.logger.setLevel(logging.INFO)

vesta_session = requests.Session()
retry_strategy = Retry(
    total=3,
    connect=3,
    read=3,
    backoff_factor=0.5,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=frozenset(["POST"]),
)
adapter = HTTPAdapter(max_retries=retry_strategy)
vesta_session.mount("https://", adapter)

# Slack expects an answer within 3 seconds, so sending happens in the background.
# A single thread keeps messages in order.
slack_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vestaboard")

MAX_SEEN_EVENTS = 1000
_seen_events = OrderedDict()
_seen_events_lock = threading.Lock()


def is_duplicate_event(event_id):
    """Remember event_id and report whether it was already accepted (Slack retry)."""
    if not event_id:
        return False
    with _seen_events_lock:
        if event_id in _seen_events:
            return True
        _seen_events[event_id] = True
        if len(_seen_events) > MAX_SEEN_EVENTS:
            _seen_events.popitem(last=False)
        return False


def safe_equals(a, b):
    # compare_digest raises TypeError on non-ASCII str, so compare bytes.
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


def has_valid_slack_auth(raw_body, parsed_json):
    ts = request.headers.get("X-Slack-Request-Timestamp", "")
    sig = request.headers.get("X-Slack-Signature", "")

    if SLACK_SIGNING_SECRET:
        try:
            ts_int = int(ts)
        except ValueError:
            return False

        # Protect against replay attacks.
        if abs(int(time.time()) - ts_int) > 300:
            return False

        base = b"v0:" + ts.encode("utf-8") + b":" + raw_body
        expected = "v0=" + hmac.new(
            SLACK_SIGNING_SECRET.encode("utf-8"),
            base,
            hashlib.sha256,
        ).hexdigest()
        return safe_equals(expected, sig)

    if SLACK_VERIFICATION_TOKEN:
        return safe_equals(
            str(parsed_json.get("token", "")),
            SLACK_VERIFICATION_TOKEN,
        )

    app.logger.error("Slack auth misconfigured: no signing secret or verification token set.")
    return False


def _format_slack_token(match):
    target, _, label = match.group(1).partition("|")
    if target.startswith("@"):
        # Without a label only the user ID is known, which is meaningless on the board.
        return f"@{label}" if label else ""
    if target.startswith("#"):
        return f"#{label}" if label else ""
    if target.startswith("!"):
        return label or "@" + target[1:].split("^")[0]
    return label or target.removeprefix("mailto:")


def slack_to_plain_text(text):
    """Convert Slack markup (<@U1>, <url|label>, &amp;) to readable text."""
    text = re.sub(r"<([^<>]+)>", _format_slack_token, text or "")
    text = re.sub(r" {2,}", " ", text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def normalize_message(value):
    message = (value or "").strip()
    if not message:
        return None
    if len(message) > MAX_MESSAGE_LENGTH:
        return None
    return message


def post_to_vestaboard(message):
    url = f"https://subscriptions.vestaboard.com/subscriptions/{VB_SUBSCRIPTION_ID}/message"
    headers = {
        "x-vestaboard-api-key": VB_API_KEY,
        "x-vestaboard-api-secret": VB_API_SECRET,
        "Content-Type": "application/json",
    }
    payload = {"text": message}
    response = vesta_session.post(url, json=payload, headers=headers, timeout=(3.05, 10))
    response.raise_for_status()
    return response


def send_slack_message(message, event_id, channel):
    try:
        post_to_vestaboard(message)
        app.logger.info(
            "Slack message forwarded event_id=%s channel=%s len=%d", event_id, channel, len(message)
        )
    except Exception as e:
        app.logger.error("Vestaboard send failed for Slack event_id=%s: %s", event_id, e)


def ensure_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


@app.after_request
def add_security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp

@app.route("/slack/events", methods=["POST"])
@limiter.limit("30 per minute")
def slack_events():
    raw_body = request.get_data(cache=True)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}

    if not has_valid_slack_auth(raw_body, data):
        app.logger.warning("Rejected unauthenticated Slack request from %s", request.remote_addr)
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    if data.get("type") == "url_verification":
        return str(data.get("challenge", "")), 200, {'Content-Type': 'text/plain'}

    event = data.get("event")
    if not isinstance(event, dict):
        event = {}
    if (
        event.get("type") == "message"
        and not event.get("bot_id")
        and not event.get("subtype")
    ):
        event_id = data.get("event_id")
        channel = event.get("channel")
        if SLACK_ALLOWED_CHANNELS and channel not in SLACK_ALLOWED_CHANNELS:
            app.logger.info("Slack message ignored (channel not allowed) channel=%s", channel)
            return jsonify({"ok": True}), 200

        if is_duplicate_event(event_id):
            app.logger.info("Slack retry ignored event_id=%s", event_id)
            return jsonify({"ok": True}), 200

        message = normalize_message(slack_to_plain_text(event.get("text")))
        if not message:
            app.logger.info(
                "Slack message ignored (invalid length/content) event_id=%s channel=%s",
                event_id,
                channel,
            )
            return jsonify({"ok": True}), 200

        slack_executor.submit(send_slack_message, message, event_id, channel)

    return jsonify({"ok": True}), 200

@app.route("/")
def index():
    return "Bot running", 200


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200

# 📄 Formular anzeigen
@app.route(f"/p/{WEB_SECRET_PATH}", methods=["GET"])
def post_form():
    csrf_token = ensure_csrf_token()
    return render_template(
        "post.html",
        csrf_token=csrf_token,
        action_url=url_for("post_submit"),
        require_access_token=WEB_FORM_TOKEN_REQUIRED,
        error=None,
    )

# 📤 Formular absenden
@app.route(f"/p/{WEB_SECRET_PATH}/submit", methods=["POST"])
@limiter.limit("5 per minute")
def post_submit():
    csrf_in = request.form.get("csrf_token", "")
    csrf_expected = session.get("csrf_token", "")
    if not csrf_expected or not safe_equals(csrf_in, csrf_expected):
        abort(403)

    if WEB_FORM_TOKEN_REQUIRED:
        form_token = request.form.get("access_token", "")
        if not safe_equals(form_token, WEB_FORM_TOKEN):
            csrf_token = ensure_csrf_token()
            return (
                render_template(
                    "post.html",
                    csrf_token=csrf_token,
                    action_url=url_for("post_submit"),
                    require_access_token=WEB_FORM_TOKEN_REQUIRED,
                    error="Access code invalid.",
                ),
                403,
            )

    message = normalize_message(request.form.get("message", ""))
    if not message:
        csrf_token = ensure_csrf_token()
        return (
            render_template(
                "post.html",
                csrf_token=csrf_token,
                action_url=url_for("post_submit"),
                require_access_token=WEB_FORM_TOKEN_REQUIRED,
                error=f"Message required and must be <= {MAX_MESSAGE_LENGTH} characters.",
            ),
            400,
        )

    try:
        post_to_vestaboard(message)
        app.logger.info("Web message forwarded ip=%s len=%d", request.remote_addr, len(message))
    except Exception as e:
        app.logger.error("Vestaboard send failed for web request ip=%s: %s", request.remote_addr, e)
        csrf_token = ensure_csrf_token()
        return (
            render_template(
                "post.html",
                csrf_token=csrf_token,
                action_url=url_for("post_submit"),
                require_access_token=WEB_FORM_TOKEN_REQUIRED,
                error="Send failed. Please try again.",
            ),
            502,
        )

    return redirect(f"/p/{WEB_SECRET_PATH}")

# 🧪 Nur lokal starten – bei Deployment über Gunicorn NICHT nötig
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
