"""
Purewash Smart Locker - Backend (7-Compartment, Full Lifecycle)
---------------------------------------------------------------
Customer flow:  drop-off / pick-up  (via /locker/<id>)
Staff flow:     collect, mark washing/ready, return clean laundry  (via /staff)

Order lifecycle:
  DROPPED     - customer left dirty laundry (compartment occupied)
  COLLECTED   - staff took it for washing (compartment freed)
  WASHING     - being washed at the shop
  READY       - washed, ready to return
  RETURNED    - staff placed clean laundry back in a compartment (occupied)
  PICKED_UP   - customer collected clean laundry (compartment freed)

Compartments free up at every handoff, so 7 boxes serve many customers.

Hardware: ESP32 polls /api/check-unlock?device=locker1, opens the compartment
the flag names, then reports /api/door-latched.
"""

import sqlite3, time, os, threading, re, secrets, urllib.parse, hmac, json
from functools import wraps
from flask import (Flask, request, jsonify, render_template, render_template_string,
                   redirect, session, g, url_for)
import requests
from itsdangerous import URLSafeTimedSerializer, BadSignature

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "purewash-secret-change-me")
DB_PATH = os.environ.get("DB_PATH", "purewash.db")

# If DATABASE_URL is set (Neon Postgres), orders are stored there and survive
# every deploy/restart. Without it, the app falls back to the local SQLite file
# (fine for testing on your own computer, but wiped on every Render deploy).
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
if USE_PG:
    import psycopg
    from psycopg.rows import dict_row

# ---------------- CONFIG ----------------
TELEGRAM_BOT_TOKEN     = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_STAFF_CHAT_ID = os.environ.get("TELEGRAM_STAFF_CHAT_ID", "")
WHATSAPP_TOKEN         = os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_ID      = os.environ.get("WHATSAPP_PHONE_ID", "")
WHATSAPP_API_VERSION   = os.environ.get("WHATSAPP_API_VERSION", "v25.0")
WHATSAPP_TEMPLATE_LANG = os.environ.get("WHATSAPP_TEMPLATE_LANG", "en")  # template language "English" = en

# WhatsApp verification at the locker: the customer confirms by sending a
# short code from their own WhatsApp, so the order always gets their real
# number. Set REQUIRE_WA_VERIFY=0 in Render to switch it off instantly.
REQUIRE_WA_VERIFY  = os.environ.get("REQUIRE_WA_VERIFY", "1") != "0"
WA_API_NUMBER      = re.sub(r"\D", "", os.environ.get("WA_API_NUMBER", "918848639844"))     # automatic updates number
WA_SUPPORT_NUMBER  = re.sub(r"\D", "", os.environ.get("WA_SUPPORT_NUMBER", "918075316525")) # staff chat number
# Staff alerts go to this WhatsApp number (the shop's business WhatsApp). Telegram stays as a backup.
STAFF_WHATSAPP     = re.sub(r"\D", "", os.environ.get("STAFF_WHATSAPP", "918075316525"))
VERIFY_TTL         = 10 * 60          # a code is valid for 10 minutes
WA_OTP_TEMPLATE    = os.environ.get("WA_OTP_TEMPLATE", "locker_otp")   # Authentication template with "Copy code" button
DEVICE_DAYS        = 90               # a verified phone is remembered in that browser for 90 days
OTP_RESEND_GAP     = 30               # seconds between code requests for one number
OTP_MAX_PER_HOUR   = 5
OTP_MAX_TRIES      = 5
AUTO_REPLY_EVERY   = 10 * 60          # repeat the auto-reply to the same customer at most every 10 minutes

# How customers prove their number on the locker page:
#   "wa"  (default) - they send a WhatsApp message (from the locker QR or a button on the page)
#                     and get a one-tap link back. No forms, no codes.
#   "otp"           - name + number form, then a code on WhatsApp. Switch to this in Render
#                     (LOGIN_MODE=otp) once Meta lets us create the locker_otp template.
LOGIN_MODE         = os.environ.get("LOGIN_MODE", "wa").strip().lower()
PUBLIC_URL         = os.environ.get("PUBLIC_URL", "https://purewash-smart-locker.onrender.com").rstrip("/")
DEFAULT_LOCKER     = os.environ.get("DEFAULT_LOCKER", "locker1")
LINK_TTL           = 15 * 60          # the "open your locker" link in WhatsApp works for 15 minutes

# Razorpay: customers pay online before pickup; the door unlocks only after Razorpay confirms.
# Add these three in Render -> Environment. Payments switch on as soon as the key is there.
RAZORPAY_KEY_ID         = os.environ.get("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET     = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
# Free option (no gateway): customer pays your UPI ID, shares the payment screenshot on WhatsApp,
# staff check the bank app and tap Approve. Used when UPI_ID is set and Razorpay keys are not.
UPI_ID                  = os.environ.get("UPI_ID", "").strip()
UPI_NAME                = os.environ.get("UPI_NAME", "Purewash Laundry").strip()
# Set UPI_MERCHANT=1 only for a business/merchant UPI ID (PhonePe Business, Paytm for Business,
# GPay for Business, bank merchant QR). GPay/PhonePe refuse "tap to pay" links to personal UPI IDs,
# so for a personal ID the page offers Copy UPI ID + Save QR instead.
UPI_MERCHANT            = os.environ.get("UPI_MERCHANT", "0").strip() == "1"
# For a non-merchant ID, what the GPay/PhonePe/Paytm buttons do (the UPI ID is copied either way):
#   "payee" - open the app with our UPI ID already filled in, customer types the amount
#   "open"  - just open the app; customer picks "Pay UPI ID" and pastes
UPI_APP_MODE            = os.environ.get("UPI_APP_MODE", "payee").strip().lower()
# How the customer confirms a UPI payment: "button" (one tap "I've paid", approved under the
# AUTO_APPROVE rules, staff match it with the bank later) or "screenshot" (share it on WhatsApp)
PAY_CONFIRM             = os.environ.get("PAY_CONFIRM", "button").strip().lower()
AUTO_APPROVE_TRUSTED    = int(os.environ.get("AUTO_APPROVE_TRUSTED", "0") or 0)  # 0 = always ask staff
# 24/7 pickup without waiting for staff: approve a payment screenshot automatically, staff check
# the bank later (the order shows "verify"). AUTO_APPROVE = off | night | always.
# night = only during AUTO_APPROVE_HOURS (India time, e.g. "21-8" = 9 pm to 8 am).
AUTO_APPROVE            = os.environ.get("AUTO_APPROVE", "off").strip().lower()
AUTO_APPROVE_HOURS      = os.environ.get("AUTO_APPROVE_HOURS", "21-8").strip()
AUTO_APPROVE_MAX        = int(os.environ.get("AUTO_APPROVE_MAX", "500") or 500)   # rupees; bigger bills wait for staff
PAY_MODE                = "razorpay" if (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET) else ("upi" if UPI_ID else "")
PAYMENTS_ON             = bool(PAY_MODE) and os.environ.get("PAY_BEFORE_PICKUP", "1") != "0"

# ---------------- PRICES (edit here; the locker page and staff portal read these) ----------------
# Wash services: 2 kg or more -> charged per kg; under 2 kg -> charged per piece.
PRICES = {
    "WASH_FOLD": {"label": "Wash & Fold", "per_kg": 65,  "per_piece": 39},
    "WASH_IRON": {"label": "Wash & Iron", "per_kg": 110, "per_piece": 49},
    "DRY_CLEAN": {"label": "Dry Clean",   "per_kg": None, "per_piece": 70},
}
MIN_KG_FOR_KG_RATE = 2.0
SPECIAL_ITEMS_NOTE = ("Delicates (silk, chiffon, wool, embroidered or zari wear) and heavy items "
                      "(blazers, suits, sarees, blankets, quilts, curtains) are priced after we check the fabric.")

def calc_amount(service, pieces, weight_kg):
    """Standard price in rupees. Special items can be adjusted by staff on top of this."""
    p = PRICES.get(service)
    if not p:
        return None
    pieces = int(pieces or 0)
    if p["per_kg"] and weight_kg and float(weight_kg) >= MIN_KG_FOR_KG_RATE:
        return int(round(float(weight_kg) * p["per_kg"]))
    return pieces * p["per_piece"]

# Staff portal password (set STAFF_PASSWORD in Render; fallback works immediately)
STAFF_PASSWORD = os.environ.get("STAFF_PASSWORD", "purewash123")

UNLOCK_FLAG_TTL  = 120
NUM_COMPARTMENTS = 7

# ---------------- DB ----------------
class _PgDB:
    """Small wrapper so the rest of the code can keep using db.execute("... ?", params)."""
    def __init__(self):
        self.con = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=15)
    def execute(self, sql, params=()):
        return self.con.execute(sql.replace("?", "%s"), params)
    def commit(self):
        self.con.commit()
    def close(self):
        self.con.close()

def _connect():
    if USE_PG:
        return _PgDB()
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def get_db():
    db = getattr(g, "_db", None)
    if db is None:
        db = g._db = _connect()
    return db

@app.teardown_appcontext
def close_db(exc):
    db = g.pop("_db", None)
    if db is not None:
        db.close()

def init_db():
    id_col = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    con = _connect()
    for stmt in (f"""
    CREATE TABLE IF NOT EXISTS orders (
        id {id_col},
        locker_id TEXT NOT NULL,
        drop_compartment INTEGER,
        return_compartment INTEGER,
        customer_name TEXT NOT NULL,
        customer_phone TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'DROPPED',
        created_at INTEGER NOT NULL,
        updated_at INTEGER
    )""", """
    CREATE TABLE IF NOT EXISTS compartments (
        locker_id TEXT NOT NULL,
        compartment INTEGER NOT NULL,
        occupied INTEGER NOT NULL DEFAULT 0,
        order_id INTEGER,
        kind TEXT,
        PRIMARY KEY (locker_id, compartment)
    )"""):
        con.execute(stmt)
    con.commit()
    # Columns added later (service, counts, price). Safe to run on every start.
    for col, typ in (("service", "TEXT"), ("item_count", "INTEGER"), ("special_items", "INTEGER"),
                     ("staff_count", "INTEGER"), ("weight_kg", "REAL"), ("amount", "INTEGER"),
                     ("price_note", "TEXT"), ("paid_at", "INTEGER"), ("paid_amount", "INTEGER"),
                     ("payment_ref", "TEXT"), ("pay_order_id", "TEXT"),
                     ("pay_claimed_at", "INTEGER"), ("pay_proof", "TEXT"), ("pay_check", "TEXT"),
                     ("pay_started_at", "INTEGER"), ("received_sent", "INTEGER"), ("ready_sent", "INTEGER")):
        try:
            if USE_PG:
                con.execute(f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {col} {typ}")
            else:
                con.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
            con.commit()
        except Exception:
            if USE_PG:
                con.con.rollback()
    con.close()
    print("Database:", "Postgres (DATABASE_URL)" if USE_PG else f"SQLite file {DB_PATH}")

def ensure_compartments(locker_id):
    db = get_db()
    for c in range(1, NUM_COMPARTMENTS + 1):
        db.execute("""INSERT INTO compartments (locker_id, compartment, occupied) VALUES (?,?,0)
                      ON CONFLICT (locker_id, compartment) DO NOTHING""",
                   (locker_id, c))
    db.commit()

init_db()

# ---------------- NOTIFICATIONS ----------------
# When did each WhatsApp number last message us? Free messages are only allowed for
# 24 hours after that (WhatsApp accepts them outside the window but fails them later).
_last_inbound = {}

def window_open(wa_id):
    return time.time() - _last_inbound.get(wa_id, 0) < 23.5 * 3600

def _telegram_staff(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_STAFF_CHAT_ID:
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                          json={"chat_id": TELEGRAM_STAFF_CHAT_ID, "text": text}, timeout=5)
        return r.ok
    except Exception as e:
        print("Telegram failed:", e)
        return False

def _clean_param(v):
    """WhatsApp template values can't contain new lines, tabs or long runs of spaces."""
    v = re.sub(r"[\r\n\t]+", " | ", str(v)).strip()
    v = re.sub(r" {4,}", "   ", v)
    return (v or "-")[:900]

def send_template(wa_id, template, params, buttons=None):
    """Send an approved template. Returns (ok, reason)."""
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_ID:
        print(f"[whatsapp -> {wa_id}] {template} {params}"); return True, ""
    components = [{"type": "body", "parameters": [{"type": "text", "text": _clean_param(v)} for v in params]}]
    if buttons:
        components += buttons
    payload = {"messaging_product": "whatsapp", "to": wa_id, "type": "template",
               "template": {"name": template, "language": {"code": WHATSAPP_TEMPLATE_LANG},
                            "components": components}}
    try:
        r = requests.post(f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_ID}/messages",
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"}, json=payload, timeout=8)
        if r.ok:
            return True, ""
        try:
            err = r.json().get("error", {})
            reason = err.get("error_user_msg") or err.get("message") or r.text[:200]
        except ValueError:
            reason = r.text[:200]
        print("WhatsApp send failed:", template, r.status_code, r.text[:500])
        return False, reason
    except Exception as e:
        print("WhatsApp send failed:", template, e)
        return False, str(e)

def notify_staff(text, template=None, params=None):
    """Alert staff on the business WhatsApp.

    1. Plain message first: free, and works whenever the staff phone has messaged the
       automatic number in the last 24 hours (send it "hi" each morning to keep it free).
    2. Otherwise the approved staff template (small per-message charge).
    3. Telegram always gets a copy as a backup log.
    """
    sent = False
    if STAFF_WHATSAPP:
        if window_open(STAFF_WHATSAPP):
            sent = send_text(STAFF_WHATSAPP, text)
        if not sent and template:
            sent, _ = send_template(STAFF_WHATSAPP, template, params or [])
    tg = _telegram_staff(text)
    if not sent and not tg:
        print("[staff]", text)

def notify_customer(phone, template, params, summary):
    """Send an approved WhatsApp template to a customer.

    template: template name in WhatsApp Manager (e.g. "laundry_ready")
    params:   values for {{1}}, {{2}}, ... in order
    summary:  plain-language version, used in the staff alert if sending fails
    """
    ok, reason = send_template(f"91{phone}", template, params)
    if ok:
        return
    # Customer did not get the message -> tell staff so they can inform them manually
    notify_staff(f"⚠️ WhatsApp '{template}' to {phone} FAILED: {reason}\n"
                 f"Please inform the customer manually: {summary}",
                 "staff_alert", ["-", f"WhatsApp to customer {phone} failed. Please inform them: {summary}"])

def send_text(wa_id, text):
    """Plain WhatsApp text. Only allowed within 24h after the customer messaged us (free)."""
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_ID:
        print(f"[whatsapp text -> {wa_id}] {text}"); return True
    try:
        r = requests.post(f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_ID}/messages",
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                          json={"messaging_product": "whatsapp", "to": wa_id, "type": "text",
                                "text": {"body": text, "preview_url": True}}, timeout=8)
        if not r.ok:
            print("WhatsApp text failed:", r.status_code, r.text[:300])
        return r.ok
    except Exception as e:
        print("WhatsApp text failed:", e)
        return False

def send_button(wa_id, body, button_text, url, footer=None):
    """WhatsApp message with one tappable button that opens a web page (only inside the
    24h window, free). Falls back to plain text with the link if WhatsApp refuses it."""
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_ID:
        print(f"[whatsapp button -> {wa_id}] {body} [{button_text}: {url}]"); return True
    inter = {"type": "cta_url", "body": {"text": body[:1024]},
             "action": {"name": "cta_url", "parameters": {"display_text": button_text[:20], "url": url}}}
    if footer:
        inter["footer"] = {"text": footer[:60]}
    try:
        r = requests.post(f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_ID}/messages",
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                          json={"messaging_product": "whatsapp", "recipient_type": "individual",
                                "to": wa_id, "type": "interactive", "interactive": inter}, timeout=8)
        if r.ok:
            return True
        print("WhatsApp button failed, sending text instead:", r.status_code, r.text[:300])
    except Exception as e:
        print("WhatsApp button failed, sending text instead:", e)
    return send_text(wa_id, f"{body}\n\n{button_text}: {url}")

# ---------------- HELPERS ----------------
# Pending "open this door" commands for the ESP32. Kept in memory, not in the
# database: the ESP32 polls every few seconds, and a command only lives 2 minutes,
# so there is nothing worth keeping across a restart. This also lets the free
# Postgres database sleep when nobody is using the locker.
_unlock_flags = {}
_unlock_lock = threading.Lock()

def set_unlock(locker_id, compartment, order_id):
    with _unlock_lock:
        _unlock_flags[locker_id] = {"compartment": compartment, "order_id": order_id,
                                    "set_at": int(time.time())}

def free_compartments(locker_id):
    db = get_db()
    rows = db.execute("SELECT compartment FROM compartments WHERE locker_id=? AND occupied=0 ORDER BY compartment",
                      (locker_id,)).fetchall()
    return [r["compartment"] for r in rows]

# ---------------- INPUT CLEANUP ----------------
def clean_locker_id(v):
    """'Locker1.', ' locker1/', 'LOCKER1' -> 'locker1' (links pasted into WhatsApp often pick up stray characters)."""
    return re.sub(r"[^a-z0-9_-]", "", (v or "").strip().lower())

def clean_phone(v):
    """'+91 98765 43210', '919876543210', '09876543210' -> '9876543210'."""
    digits = re.sub(r"\D", "", v or "")
    return digits[-10:] if len(digits) >= 10 else digits

# ---------------- CUSTOMER PAGES ----------------
@app.route("/")
def home():
    return redirect("/locker/locker1")

@app.route("/locker/<locker_id>")
def locker_page(locker_id):
    clean = clean_locker_id(locker_id)
    if not clean:
        return redirect("/locker/locker1")
    if clean != locker_id:
        return redirect(f"/locker/{clean}")
    ensure_compartments(locker_id)
    return render_template("locker.html", locker_id=locker_id, login_mode=LOGIN_MODE,
                           wa_number=WA_API_NUMBER)

@app.route("/start/<locker_id>")
def start_on_whatsapp(locker_id):
    """Opens WhatsApp with the 'open my locker' message ready to send (for buttons and links)."""
    return redirect(wa_start_link(clean_locker_id(locker_id) or DEFAULT_LOCKER))

def locker_label(locker_id):
    """'locker1' -> 'Locker 1'."""
    m = re.match(r"([a-z]+)(\d+)$", locker_id or "")
    return f"{m.group(1).capitalize()} {m.group(2)}" if m else (locker_id or "").capitalize()

def wa_start_link(locker_id, code=None):
    text = "Hi Purewash"
    if code:
        text += f" (code {code})"
    return f"https://wa.me/{WA_API_NUMBER}?text={urllib.parse.quote(text)}"

@app.route("/api/availability")
def availability():
    locker_id = clean_locker_id(request.args.get("locker_id",""))
    ensure_compartments(locker_id)
    db = get_db()
    rows = db.execute("SELECT compartment, occupied FROM compartments WHERE locker_id=? ORDER BY compartment",
                      (locker_id,)).fetchall()
    return jsonify([{"compartment":r["compartment"],"occupied":bool(r["occupied"])} for r in rows])

@app.route("/api/prices")
def prices():
    return jsonify(services=[dict(code=k, **v) for k, v in PRICES.items()],
                   min_kg=MIN_KG_FOR_KG_RATE, special_note=SPECIAL_ITEMS_NOTE)

@app.route("/api/my-compartment")
def my_compartment():
    locker_id = clean_locker_id(request.args.get("locker_id",""))
    phone = clean_phone(request.args.get("phone"))
    if REQUIRE_WA_VERIFY and LOGIN_MODE == "wa" and _verified_phone() != phone:
        return jsonify(found=False)          # only the verified owner of a number can see its order
    db = get_db()
    # Customer pickup = a RETURNED order (clean laundry waiting) for this phone
    row = db.execute("""SELECT id, return_compartment, amount, service, staff_count, paid_at, pay_claimed_at FROM orders
                        WHERE locker_id=? AND customer_phone=? AND status='RETURNED'
                        ORDER BY id DESC LIMIT 1""", (locker_id, phone)).fetchone()
    if row and row["return_compartment"]:
        svc = PRICES.get(row["service"] or "", {}).get("label")
        return jsonify(found=True, compartment=row["return_compartment"], amount=row["amount"],
                       service=svc, items=row["staff_count"], order_id=row["id"],
                       paid=bool(row["paid_at"]), pay_due=payment_due(row) > 0, pay_mode=PAY_MODE,
                       claimed=bool(row["pay_claimed_at"]))
    return jsonify(found=False)

# ---------------- CUSTOMER: open (dropoff / pickup) ----------------
def do_dropoff(locker_id, compartment, name, phone, service=None, item_count=None, special=0):
    """Create the order and open the door. Returns (order_id, error)."""
    ensure_compartments(locker_id)
    db = get_db()
    comp = db.execute("SELECT occupied FROM compartments WHERE locker_id=? AND compartment=?",
                      (locker_id, compartment)).fetchone()
    if not comp:
        return None, "That compartment does not exist."
    if comp["occupied"] == 1:
        return None, "That compartment was just taken. Please pick another."
    cur = db.execute("""INSERT INTO orders (locker_id, drop_compartment, customer_name, customer_phone,
                        status, created_at, service, item_count, special_items)
                        VALUES (?,?,?,?, 'DROPPED', ?, ?, ?, ?) RETURNING id""",
                     (locker_id, compartment, name, phone, int(time.time()),
                      service, item_count, 1 if special else 0))
    order_id = cur.fetchone()["id"]
    db.commit()
    set_unlock(locker_id, compartment, order_id)
    return order_id, None

def find_ready_order(locker_id, phone, compartment):
    return get_db().execute("""SELECT * FROM orders WHERE locker_id=? AND customer_phone=?
                               AND status='RETURNED' AND return_compartment=?
                               ORDER BY id DESC LIMIT 1""",
                            (locker_id, phone, compartment)).fetchone()

def do_pickup(locker_id, compartment, order):
    """Open the door, close the order, free the compartment."""
    db = get_db()
    set_unlock(locker_id, compartment, order["id"])
    db.execute("UPDATE orders SET status='PICKED_UP', updated_at=? WHERE id=?",
               (int(time.time()), order["id"]))
    db.execute("UPDATE compartments SET occupied=0, order_id=NULL, kind=NULL WHERE locker_id=? AND compartment=?",
               (locker_id, compartment))
    db.commit()
    notify_staff(f"PICKED UP · Locker {locker_id} · Compartment {compartment}\n"
                 f"{order['customer_name']} · Order #{order['id']} complete.",
                 "staff_alert", [order["id"], f"collected by {order['customer_name']} from compartment {compartment}. Order complete."])

# ---------------- WhatsApp verification (pending codes, kept in memory) ----------------
_pending = {}            # token -> dict(code, action, locker_id, compartment, name, phone, order_id, created, state, error)
_pending_lock = threading.Lock()
_auto_replied = {}       # wa_id -> last auto-reply time

def _new_pending(action, locker_id, compartment, name, phone, order_id=None, extra=None):
    now = time.time()
    with _pending_lock:
        for t in [t for t, p in _pending.items() if now - p["created"] > VERIFY_TTL * 3]:
            del _pending[t]                                  # tidy old entries
        live = {p["code"] for p in _pending.values() if p["state"] == "pending"}
        code = f"{secrets.randbelow(9000) + 1000}"
        while code in live:
            code = f"{secrets.randbelow(9000) + 1000}"
        token = secrets.token_urlsafe(16)
        _pending[token] = dict(code=code, action=action, locker_id=locker_id, compartment=compartment,
                               name=name, phone=phone, order_id=order_id, created=now,
                               state="pending", error=None, extra=extra or {})
    word = "DROP" if action == "DROPOFF" else "PICK"
    text = f"{word} {code}"
    link = f"https://wa.me/{WA_API_NUMBER}?text={urllib.parse.quote(text)}"
    return token, text, link

# ---------------- OTP on WhatsApp + "remember this phone" ----------------
_device_signer = URLSafeTimedSerializer(app.secret_key, salt="pw-device")
_otps = {}                 # phone -> dict(code, created, tries, sends=[timestamps])
_otp_lock = threading.Lock()

def device_phone():
    """The phone number this browser has verified before (or None)."""
    tok = request.cookies.get("pw_dev")
    if not tok:
        return None
    try:
        data = _device_signer.loads(tok, max_age=DEVICE_DAYS * 86400)
        return data.get("p"), data.get("n", "")
    except BadSignature:
        return None
    except Exception:
        return None

def _verified_phone():
    d = device_phone()
    return d[0] if d else None

def send_otp_template(phone, code):
    """Send the code with the Authentication template. Returns True if WhatsApp accepted it."""
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_ID:
        print(f"[whatsapp OTP -> {phone}] {code}"); return True
    payload = {"messaging_product": "whatsapp", "to": f"91{phone}", "type": "template",
               "template": {"name": WA_OTP_TEMPLATE, "language": {"code": WHATSAPP_TEMPLATE_LANG},
                            "components": [
                                {"type": "body", "parameters": [{"type": "text", "text": code}]},
                                {"type": "button", "sub_type": "url", "index": "0",
                                 "parameters": [{"type": "text", "text": code}]}]}}
    try:
        r = requests.post(f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_ID}/messages",
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"}, json=payload, timeout=8)
        if not r.ok:
            print("OTP send failed:", r.status_code, r.text[:300])
        return r.ok
    except Exception as e:
        print("OTP send failed:", e)
        return False

@app.route("/api/me")
def api_me():
    d = device_phone()
    if not d:
        return jsonify(known=False)
    return jsonify(known=True, phone=d[0], name=d[1])

@app.route("/api/otp/send", methods=["POST"])
def otp_send():
    data = request.get_json(force=True)
    phone = clean_phone(data.get("phone"))
    if len(phone) != 10:
        return jsonify(ok=False, error="Enter a valid 10-digit mobile number."), 400
    now = time.time()
    with _otp_lock:
        rec = _otps.get(phone) or {"sends": []}
        rec["sends"] = [t for t in rec["sends"] if now - t < 3600]
        if rec["sends"] and now - rec["sends"][-1] < OTP_RESEND_GAP:
            wait = int(OTP_RESEND_GAP - (now - rec["sends"][-1])) + 1
            return jsonify(ok=False, error=f"Please wait {wait} seconds before asking for a new code.", wait=wait), 429
        if len(rec["sends"]) >= OTP_MAX_PER_HOUR:
            return jsonify(ok=False, error="Too many codes requested. Please try again in an hour, "
                                            "or WhatsApp us at +91 80753 16525."), 429
        code = f"{secrets.randbelow(900000) + 100000}"
        rec.update(code=code, created=now, tries=0)
        rec["sends"].append(now)
        _otps[phone] = rec
    if not send_otp_template(phone, code):
        with _otp_lock:
            _otps.get(phone, {}).pop("code", None)
        # The page then falls back to "send a message to confirm"
        return jsonify(ok=False, fallback=True, error="Could not send the code on WhatsApp."), 502
    return jsonify(ok=True, resend_after=OTP_RESEND_GAP)

@app.route("/api/otp/verify", methods=["POST"])
def otp_verify():
    data = request.get_json(force=True)
    phone = clean_phone(data.get("phone"))
    code = re.sub(r"\D", "", data.get("code") or "")
    name = (data.get("name") or "").strip()[:60]
    with _otp_lock:
        rec = _otps.get(phone)
        if not rec or not rec.get("code") or time.time() - rec["created"] > VERIFY_TTL:
            return jsonify(ok=False, error="This code has expired. Tap \"Resend code\"."), 400
        if rec["tries"] >= OTP_MAX_TRIES:
            return jsonify(ok=False, error="Too many wrong tries. Tap \"Resend code\" for a new one."), 400
        rec["tries"] += 1
        if not hmac.compare_digest(code, rec["code"]):
            left = OTP_MAX_TRIES - rec["tries"]
            return jsonify(ok=False, error=f"That code is not right. {left} tries left." if left else
                                           "Too many wrong tries. Tap \"Resend code\" for a new one."), 400
        _otps.pop(phone, None)
    return _remember(jsonify(ok=True), phone, name)

def _remember(resp, phone, name):
    """Remember this verified phone in this browser for DEVICE_DAYS."""
    resp.set_cookie("pw_dev", _device_signer.dumps({"p": phone, "n": name}),
                    max_age=DEVICE_DAYS * 86400, httponly=True, samesite="Lax",
                    secure=request.is_secure or request.headers.get("X-Forwarded-Proto") == "https")
    return resp

@app.route("/api/forget-me", methods=["POST"])
def forget_me():
    resp = jsonify(ok=True)
    resp.delete_cookie("pw_dev")
    return resp

# ---------------- "Continue with WhatsApp" login (LOGIN_MODE=wa) ----------------
# Two ways in, both prove the number because the message comes from the customer's own WhatsApp:
#  1. Locker QR -> WhatsApp opens with "Hi Purewash, open Locker 1" -> we reply with a one-tap link.
#  2. Locker page -> "Continue with WhatsApp" -> message carries a 4-digit code -> the page that is
#     waiting notices it within 2 seconds and carries on (and they also get the one-tap link).
_link_signer = URLSafeTimedSerializer(app.secret_key, salt="pw-link")
_logins = {}               # token -> dict(code, locker_id, created, state, phone, name)
_used_links = {}           # link nonce -> time used (each link works once)
_link_sent = {}            # wa_id -> last time we sent a link (stops accidental floods)
_login_lock = threading.Lock()

def _clean_name(n):
    n = re.sub(r"[\x00-\x1f<>]", "", (n or "")).strip()[:60]
    return n or "Customer"

def make_locker_link(locker_id, phone, name):
    tok = _link_signer.dumps({"p": phone, "n": name, "l": locker_id, "j": secrets.token_urlsafe(6)})
    return f"{PUBLIC_URL}/locker/{locker_id}?k={tok}"

@app.route("/api/wa-login/start", methods=["POST"])
def wa_login_start():
    data = request.get_json(silent=True) or {}
    locker_id = clean_locker_id(data.get("locker_id")) or DEFAULT_LOCKER
    now = time.time()
    with _login_lock:
        for t in [t for t, p in _logins.items() if now - p["created"] > VERIFY_TTL * 2]:
            del _logins[t]
        live = {p["code"] for p in _logins.values() if p["state"] == "pending"}
        code = f"{secrets.randbelow(9000) + 1000}"
        while code in live:
            code = f"{secrets.randbelow(9000) + 1000}"
        token = secrets.token_urlsafe(16)
        _logins[token] = dict(code=code, locker_id=locker_id, created=now, state="pending", phone=None, name=None)
    return jsonify(ok=True, token=token, code=code, wa_link=wa_start_link(locker_id, code),
                   expires_in=VERIFY_TTL)

@app.route("/api/wa-login/status")
def wa_login_status():
    token = request.args.get("token", "")
    with _login_lock:
        p = _logins.get(token)
        if not p or (p["state"] == "pending" and time.time() - p["created"] > VERIFY_TTL):
            return jsonify(state="expired")
        if p["state"] != "done":
            return jsonify(state="pending")
        _logins.pop(token, None)
    return _remember(jsonify(state="done", phone=p["phone"], name=p["name"]), p["phone"], p["name"])

@app.route("/api/magic", methods=["POST"])
def magic_login():
    """The page calls this with the ?k= link from WhatsApp. (Done by the page, not on page load,
    so WhatsApp's link preview or a phone's link scanner can't use up the one-time link.)"""
    data = request.get_json(silent=True) or {}
    try:
        info = _link_signer.loads(data.get("k") or "", max_age=LINK_TTL)
    except Exception:
        return jsonify(ok=False, error="This link has expired. Send any message to our WhatsApp to get a new one.")
    now = time.time()
    with _login_lock:
        for j in [j for j, t in _used_links.items() if now - t > LINK_TTL * 2]:
            del _used_links[j]
        if info.get("j") in _used_links:
            d = device_phone()
            if d and d[0] == info["p"]:          # same phone opening it again: fine
                return jsonify(ok=True, phone=d[0], name=d[1])
            return jsonify(ok=False, error="This link was already used. Send any message to our WhatsApp to get a new one.")
        _used_links[info.get("j")] = now
    return _remember(jsonify(ok=True, phone=info["p"], name=info["n"]), info["p"], info["n"])

def _send_locker_link(wa_id, wa_name, locker_id, verified_page=False, gap=10):
    phone, name = clean_phone(wa_id), _clean_name(wa_name)
    now = time.time()
    if now - _link_sent.get(wa_id, 0) < gap:
        return
    _link_sent[wa_id] = now
    first = name.split()[0] if name != "Customer" else "there"
    link = make_locker_link(locker_id, phone, name)
    if verified_page:
        send_button(wa_id, f"✅ Hi {first}, you're verified! Go back to the locker page, it carries on by itself. "
                           f"Or tap below.", "Open Locker", link)
    else:
        send_button(wa_id,
                    f"Hi {first}! 👋 Welcome to the Purewash Smart Locker. Tap the button below to open it, "
                    f"no forms or codes needed.\n\n"
                    f"Questions or need help? This is an automatic number, so please message our team "
                    f"anytime: https://wa.me/{WA_SUPPORT_NUMBER}",
                    "Open Locker", link, footer="Button works for 15 minutes")

@app.route("/api/open", methods=["POST"])
def open_compartment():
    data = request.get_json(force=True)
    locker_id = clean_locker_id(data.get("locker_id"))
    name  = (data.get("name") or "").strip()
    phone = clean_phone(data.get("phone"))
    action = (data.get("action") or "").strip().upper()
    compartment = data.get("compartment")

    if not locker_id or not name or len(phone)!=10 or not phone.isdigit():
        return jsonify(ok=False, error="Enter a valid name and 10-digit phone."), 400
    try: compartment = int(compartment)
    except: return jsonify(ok=False, error="Pick a compartment."), 400

    ensure_compartments(locker_id)
    db = get_db()
    needs_verify = REQUIRE_WA_VERIFY and _verified_phone() != phone

    if action == "DROPOFF":
        service = (data.get("service") or "").strip().upper()
        if service not in PRICES:
            return jsonify(ok=False, error="Please choose a service."), 400
        try:
            item_count = int(data.get("item_count"))
            assert 1 <= item_count <= 500
        except Exception:
            return jsonify(ok=False, error="Please enter how many clothes you are dropping."), 400
        special = 1 if data.get("special_items") else 0
        extra = dict(service=service, item_count=item_count, special=special)
        comp = db.execute("SELECT occupied FROM compartments WHERE locker_id=? AND compartment=?",
                          (locker_id, compartment)).fetchone()
        if not comp or comp["occupied"] == 1:
            return jsonify(ok=False, error="That compartment was just taken. Pick another."), 409
        if needs_verify:
            token, text, link = _new_pending("DROPOFF", locker_id, compartment, name, phone, extra=extra)
            return jsonify(ok=True, verify=True, token=token, text=text, wa_link=link, compartment=compartment)
        order_id, err = do_dropoff(locker_id, compartment, name, phone, **extra)
        if err:
            return jsonify(ok=False, error=err), 409
        return jsonify(ok=True, order_id=order_id, compartment=compartment)

    elif action == "PICKUP":
        order = find_ready_order(locker_id, phone, compartment)
        if not order:
            return jsonify(ok=False, error="No ready laundry found for you in that compartment."), 403
        if payment_due(order):
            return jsonify(ok=False, pay=True, error="Please pay for your order first, then the door will open."), 402
        if needs_verify:
            token, text, link = _new_pending("PICKUP", locker_id, compartment, name, phone, order["id"])
            return jsonify(ok=True, verify=True, token=token, text=text, wa_link=link, compartment=compartment)
        do_pickup(locker_id, compartment, order)
        return jsonify(ok=True, order_id=order["id"], compartment=compartment)

    return jsonify(ok=False, error="Invalid action."), 400

@app.route("/api/verify-status")
def verify_status():
    token = request.args.get("token", "")
    with _pending_lock:
        p = _pending.get(token)
        if not p:
            return jsonify(state="expired")
        if p["state"] == "pending" and time.time() - p["created"] > VERIFY_TTL:
            p["state"] = "expired"
        return jsonify(state=p["state"], compartment=p["compartment"], error=p["error"])

def handle_incoming_whatsapp(wa_id, wa_name, text):
    """Called by whatsapp_webhook.py for every customer message. True = handled."""
    _last_inbound[wa_id] = time.time()
    if STAFF_WHATSAPP and wa_id == STAFF_WHATSAPP:
        send_text(wa_id, "✅ Staff alerts are on. For the next 24 hours they come here as free messages. "
                         "Send any message here each morning to keep it that way.")
        return True
    # Payment screenshot / "I've paid" from a customer whose laundry is waiting
    if _claim_payment(wa_id, wa_name, text):
        return True
    m = re.search(r"\b(DROP|PICK)\s*-?\s*(\d{4})\b", text or "", re.IGNORECASE)
    if m:
        word, code = m.group(1).upper(), m.group(2)
        action = "DROPOFF" if word == "DROP" else "PICKUP"
        sender_phone = clean_phone(wa_id)
        with _pending_lock:
            match = None
            for p in _pending.values():
                if p["code"] == code and p["action"] == action and p["state"] == "pending" \
                        and time.time() - p["created"] <= VERIFY_TTL:
                    match = p; break
            if match:
                match["state"] = "working"
        if not match:
            with _pending_lock:
                seen = any(p["code"] == code and p["action"] == action and p["state"] != "pending"
                           and time.time() - p["created"] <= VERIFY_TTL for p in _pending.values())
            if not seen:   # (a repeat delivery of a code we already used is ignored quietly)
                send_text(wa_id, "This code has expired or is not valid. Please start again on the locker page.")
            return True

        if action == "DROPOFF":
            # Use the number WhatsApp tells us, not what was typed
            order_id, err = do_dropoff(match["locker_id"], match["compartment"], match["name"], sender_phone,
                                       **match.get("extra", {}))
            if err:
                match.update(state="failed", error=err)
                send_text(wa_id, f"Sorry, {err}")
                return True
            match.update(state="done")
            if sender_phone != match["phone"]:
                notify_staff(f"ℹ️ Order #{order_id}: customer typed {match['phone']} but verified from "
                             f"{sender_phone}. Saved the verified number.",
                             "staff_alert", [order_id, f"customer typed {match['phone']} but verified from {sender_phone}. Saved the verified number."])
            send_text(wa_id, f"✅ Verified. Compartment {match['compartment']} is opening now. "
                             f"Place your laundry inside and close the door.")
        else:
            order = get_db().execute("SELECT * FROM orders WHERE id=?", (match["order_id"],)).fetchone()
            if not order or order["status"] != "RETURNED":
                match.update(state="failed", error="This laundry has already been collected.")
                send_text(wa_id, "This laundry has already been collected.")
                return True
            if clean_phone(order["customer_phone"]) != sender_phone:
                match.update(state="failed",
                             error="Please send the code from the WhatsApp number this order belongs to.")
                send_text(wa_id, "This WhatsApp number does not match the order, so the locker was not opened. "
                                 "Please send the code from the number you used at drop-off.")
                return True
            do_pickup(match["locker_id"], match["compartment"], order)
            match.update(state="done")
            send_text(wa_id, f"✅ Verified. Compartment {match['compartment']} is opening now. "
                             f"Please collect your laundry and close the door. Thank you!")
        return True

    # "Continue with WhatsApp" from the locker page: "... (code 4821)"
    mc = re.search(r"\bcode\s*:?\s*(\d{4})\b", text or "", re.IGNORECASE)
    if mc:
        hit = None
        with _login_lock:
            for p in _logins.values():
                if p["code"] == mc.group(1) and p["state"] == "pending" \
                        and time.time() - p["created"] <= VERIFY_TTL:
                    p.update(state="done", phone=clean_phone(wa_id), name=_clean_name(wa_name))
                    hit = p; break
        if hit:
            _send_locker_link(wa_id, wa_name, hit["locker_id"], verified_page=True)
            return True
        # an old/unknown code: fall through and just send a fresh link below

    # From the locker QR ("Hi Purewash"), or anyone typing "locker": reply with a one-tap link
    ml = re.search(r"\blocker\s*-?\s*(\d+)?", text or "", re.IGNORECASE)
    if ml or re.fullmatch(r"\s*(hi|hello|hey)?\s*,?\s*pure\s*wash[\s.!]*", text or "", re.IGNORECASE):
        _send_locker_link(wa_id, wa_name, f"locker{ml.group(1)}" if ml and ml.group(1) else DEFAULT_LOCKER)
        return True

    # Any other message: the same one reply (locker link + team number), at most every 10 minutes
    # while they keep typing, and the message is forwarded to staff.
    _send_locker_link(wa_id, wa_name, DEFAULT_LOCKER, gap=AUTO_REPLY_EVERY)
    who = wa_name or wa_id
    notify_staff(f"📩 WhatsApp from {who} (+{wa_id}):\n{text}\nReply to them here: https://wa.me/{wa_id}",
                 "staff_customer_message", [who, wa_id, text])
    return True

# ---------------- ESP32 polling ----------------
@app.route("/api/check-unlock")
def check_unlock():
    locker_id = request.args.get("device","")
    with _unlock_lock:
        row = _unlock_flags.pop(locker_id, None)
    if row and (int(time.time()) - row["set_at"]) <= UNLOCK_FLAG_TTL:
        # The locker is online and opening the door now: message the customer straight away
        # (before, this waited for the locker's separate "door latched" report, which could take a minute)
        _in_background(_door_notifications, locker_id, row["compartment"])
        return jsonify(unlock=True, compartment=row["compartment"], order_id=row["order_id"])
    return jsonify(unlock=False)

def _in_background(fn, *args):
    """Run fn after replying, so the locker and the customer never wait for WhatsApp."""
    def run():
        with app.app_context():
            try:
                fn(*args)
            except Exception as e:
                print("Background task failed:", e)
    threading.Thread(target=run, daemon=True).start()

def _claim_flag(order_id, column):
    """Mark a one-time message as sent; True only for the first caller (no duplicates)."""
    db = get_db()
    cur = db.execute(f"UPDATE orders SET {column}=? WHERE id=? AND {column} IS NULL", (int(time.time()), order_id))
    db.commit()
    return cur.rowcount == 1

def _door_notifications(locker_id, comp):
    """A drop-off or return door just opened: mark the compartment and send the WhatsApp messages once."""
    db = get_db()
    comp = int(comp)
    dropped = db.execute("""SELECT * FROM orders WHERE locker_id=? AND status='DROPPED' AND drop_compartment=?
                           ORDER BY id DESC LIMIT 1""", (locker_id, comp)).fetchone()
    if dropped:
        db.execute("UPDATE compartments SET occupied=1, order_id=?, kind='DIRTY' WHERE locker_id=? AND compartment=?",
                   (dropped["id"], locker_id, comp))
        db.commit()
        if not _claim_flag(dropped["id"], "received_sent"):
            return
        # customer first, staff second
        notify_customer(dropped["customer_phone"], "laundry_received",
                        [dropped["customer_name"], comp],
                        f"laundry received in compartment {comp} (order #{dropped['id']})")
        svc = PRICES.get(dropped["service"] or "", {}).get("label", "—")
        extra = f"\n{svc} · customer says {dropped['item_count'] or '?'} items"
        if dropped["special_items"]:
            extra += " · ⚠️ includes delicate/heavy items"
        notify_staff(f"NEW DROP-OFF · Locker {locker_id} · Compartment {comp}\n"
                     f"{dropped['customer_name']} · {dropped['customer_phone']}{extra}\n"
                     f"Order #{dropped['id']} — please collect for washing.",
                     "staff_new_dropoff",
                     [comp, dropped["customer_name"], dropped["customer_phone"], extra.strip(), dropped["id"]])
        return
    returning = db.execute("""SELECT * FROM orders WHERE locker_id=? AND status='RETURNED' AND return_compartment=?
                             ORDER BY id DESC LIMIT 1""", (locker_id, comp)).fetchone()
    if returning:
        db.execute("UPDATE compartments SET occupied=1, order_id=?, kind='CLEAN' WHERE locker_id=? AND compartment=?",
                   (returning["id"], locker_id, comp))
        db.commit()
        if _claim_flag(returning["id"], "ready_sent"):
            notify_customer(returning["customer_phone"], "laundry_ready",
                            [returning["customer_name"], returning["id"]],
                            f"order #{returning['id']} is ready for pickup in compartment {comp}")

@app.route("/api/door-latched", methods=["POST"])
def door_latched():
    """The locker reports it fired a lock. Messages usually went out already when it picked up the
    command (check-unlock); this is the backup and never sends twice."""
    data = request.get_json(force=True)
    locker_id = (data.get("device") or "").strip()
    if data.get("compartment") is None:
        return jsonify(ok=True, note="no compartment")
    _in_background(_door_notifications, locker_id, int(data.get("compartment")))
    return jsonify(ok=True)

# =====================================================================
# STAFF PORTAL
# =====================================================================
def staff_required(f):
    @wraps(f)
    def wrap(*a, **k):
        if not session.get("staff"):
            session["after_login"] = request.path
            return redirect(url_for("staff_login"))
        return f(*a, **k)
    return wrap

@app.route("/staff/login", methods=["GET","POST"])
def staff_login():
    error = ""
    if request.method == "POST":
        if request.form.get("password") == STAFF_PASSWORD:
            session["staff"] = True
            nxt = session.pop("after_login", "") or ""
            return redirect(nxt if nxt.startswith("/staff/") and "/api/" not in nxt else url_for("staff_home"))
        error = "Wrong password."
    return render_template("staff_login.html", error=error)

@app.route("/staff/logout")
def staff_logout():
    session.clear()
    return redirect(url_for("staff_login"))

@app.route("/staff")
@staff_required
def staff_home():
    return render_template("staff.html")

@app.route("/staff/api/orders")
@staff_required
def staff_orders():
    db = get_db()
    rows = db.execute("""SELECT * FROM orders WHERE status IN
                        ('DROPPED','COLLECTED','WASHING','READY','RETURNED')
                        ORDER BY id DESC LIMIT 100""").fetchall()
    return jsonify([dict(r) for r in rows])

@app.route("/staff/api/compartments")
@staff_required
def staff_comps():
    locker_id = request.args.get("locker_id","locker1")
    ensure_compartments(locker_id)
    db = get_db()
    rows = db.execute("SELECT compartment, occupied, kind FROM compartments WHERE locker_id=? ORDER BY compartment",
                      (locker_id,)).fetchall()
    return jsonify([{"compartment":r["compartment"],"occupied":bool(r["occupied"]),"kind":r["kind"]} for r in rows])

@app.route("/staff/api/collect", methods=["POST"])
@staff_required
def staff_collect():
    """Staff opens the drop-off compartment to take dirty laundry for washing.
    Frees that compartment. Notifies customer."""
    data = request.get_json(force=True)
    order_id = data.get("order_id")
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order or order["status"] != "DROPPED":
        return jsonify(ok=False, error="Order not ready to collect."), 400

    comp = order["drop_compartment"]
    set_unlock(order["locker_id"], comp, order["id"])            # open the door
    db.execute("UPDATE orders SET status='COLLECTED', updated_at=? WHERE id=?", (int(time.time()), order_id))
    db.execute("UPDATE compartments SET occupied=0, order_id=NULL, kind=NULL WHERE locker_id=? AND compartment=?",
               (order["locker_id"], comp))
    db.commit()
    notify_customer(order["customer_phone"], "laundry_collected",
                    [order["customer_name"], comp],
                    f"laundry collected from compartment {comp} for washing (order #{order['id']})")
    return jsonify(ok=True, opened=comp)

@app.route("/staff/api/assess", methods=["POST"])
@staff_required
def staff_assess():
    """Staff enter their own count (and weight), the price is worked out, and the customer
    gets a WhatsApp message with the count and amount (flagging any count difference)."""
    data = request.get_json(force=True)
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=?", (data.get("order_id"),)).fetchone()
    if not order or order["status"] not in ("COLLECTED", "WASHING", "READY"):
        return jsonify(ok=False, error="Collect the laundry first."), 400
    service = (data.get("service") or order["service"] or "").upper()
    if service not in PRICES:
        return jsonify(ok=False, error="Choose a service."), 400
    try:
        staff_count = int(data.get("staff_count"))
        assert staff_count >= 1
    except Exception:
        return jsonify(ok=False, error="Enter the number of items you counted."), 400
    weight = data.get("weight_kg")
    try:
        weight = float(weight) if weight not in (None, "") else None
        assert weight is None or 0 < weight < 200
    except Exception:
        return jsonify(ok=False, error="Weight must be a number in kg, e.g. 2.5"), 400
    standard = calc_amount(service, staff_count, weight)
    extra_amt = data.get("extra_amount") or 0
    try:
        extra_amt = int(round(float(extra_amt)))
        assert extra_amt >= 0
    except Exception:
        return jsonify(ok=False, error="Extra charge must be a number."), 400
    amount = standard + extra_amt
    note = (data.get("price_note") or "").strip()[:200]
    db.execute("""UPDATE orders SET service=?, staff_count=?, weight_kg=?, amount=?, price_note=?, updated_at=?
                  WHERE id=?""", (service, staff_count, weight, amount, note, int(time.time()), order["id"]))
    db.commit()

    # Tell the customer (free if within 24h of their WhatsApp confirmation)
    label = PRICES[service]["label"]
    if weight and weight >= MIN_KG_FOR_KG_RATE and PRICES[service]["per_kg"]:
        basis = f"{weight:g} kg × ₹{PRICES[service]['per_kg']}/kg"
    else:
        basis = f"{staff_count} pcs × ₹{PRICES[service]['per_piece']}"
    lines = [f"Hi {order['customer_name']}, we've checked your Purewash order #{order['id']}.",
             f"Items counted: {staff_count}"]
    mismatch = order["item_count"] and order["item_count"] != staff_count
    if mismatch:
        lines[-1] += f" (you entered {order['item_count']})"
    lines += [f"Service: {label} ({basis})"]
    if extra_amt:
        lines += [f"Special care: ₹{extra_amt}" + (f" ({note})" if note else "")]
    lines += [f"Amount: ₹{amount}"]
    if mismatch:
        lines += ["If the count looks wrong, please reply within 2 hours so we can check before washing."]
    cust = "91" + clean_phone(order["customer_phone"])
    sent = window_open(cust) and send_text(cust, "\n".join(lines))
    if not sent:
        notify_staff(f"⚠️ Could not WhatsApp the bill for order #{order['id']} to {order['customer_phone']} "
                     f"(they haven't messaged us in the last 24h). Please call them: {staff_count} items, ₹{amount}.",
                     "staff_alert", [order["id"], f"bill could not be sent to {order['customer_phone']}. Please call them: {staff_count} items, Rs {amount}."])
    if mismatch:
        notify_staff(f"⚠️ Order #{order['id']}: customer entered {order['item_count']} items, staff counted {staff_count}.",
                     "staff_alert", [order["id"], f"customer entered {order['item_count']} items, staff counted {staff_count}."])
    return jsonify(ok=True, amount=amount, standard=standard, mismatch=bool(mismatch), sent=sent)

@app.route("/staff/api/status", methods=["POST"])
@staff_required
def staff_status():
    """Move an order between WASHING / READY (no door action)."""
    data = request.get_json(force=True)
    order_id = data.get("order_id"); new = (data.get("status") or "").upper()
    if new not in ("WASHING","READY"):
        return jsonify(ok=False, error="Invalid status."), 400
    db = get_db()
    row = db.execute("SELECT amount FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row:
        return jsonify(ok=False, error="Order not found."), 404
    if new == "WASHING" and row["amount"] is None:
        return jsonify(ok=False, error="Count & price the order first."), 400
    db.execute("UPDATE orders SET status=?, updated_at=? WHERE id=?", (new, int(time.time()), order_id))
    db.commit()
    return jsonify(ok=True)

@app.route("/staff/api/return", methods=["POST"])
@staff_required
def staff_return():
    """Staff returns clean laundry: picks a free compartment, opens it.
    On door-latched it becomes occupied(clean) and the customer is told which box."""
    data = request.get_json(force=True)
    order_id = data.get("order_id"); comp = data.get("compartment")
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order or order["status"] not in ("READY","WASHING","COLLECTED"):
        return jsonify(ok=False, error="Order not ready to return."), 400
    try: comp = int(comp)
    except: return jsonify(ok=False, error="Pick a free compartment."), 400

    c = db.execute("SELECT occupied FROM compartments WHERE locker_id=? AND compartment=?",
                   (order["locker_id"], comp)).fetchone()
    if not c or c["occupied"] == 1:
        return jsonify(ok=False, error="That compartment is not free."), 409

    set_unlock(order["locker_id"], comp, order["id"])            # open the door
    db.execute("UPDATE orders SET status='RETURNED', return_compartment=?, updated_at=? WHERE id=?",
               (comp, int(time.time()), order_id))
    db.commit()
    # (compartment marked occupied+customer notified when door-latched fires)
    return jsonify(ok=True, opened=comp)

@app.route("/staff/api/open-comp", methods=["POST"])
@staff_required
def staff_open_comp():
    """Manual override: open any compartment (maintenance)."""
    data = request.get_json(force=True)
    locker_id = data.get("locker_id","locker1"); comp = int(data.get("compartment"))
    set_unlock(locker_id, comp, -1)
    return jsonify(ok=True, opened=comp)

# ---------------- Payments (Razorpay) ----------------
# Flow: pickup page -> "Pay ₹X" -> Razorpay checkout (UPI/cards) -> Razorpay confirms to us
# (instantly via the page, and again via the webhook in case the customer closes the page)
# -> order marked paid -> customer gets "Open Locker" and staff get a WhatsApp alert.
def payment_due(order):
    """Amount still to pay before pickup (0 = free to open)."""
    if not PAYMENTS_ON or not order:
        return 0
    keys = order.keys() if hasattr(order, "keys") else order
    if "paid_at" in keys and order["paid_at"]:
        return 0
    return int(order["amount"] or 0)

def _rzp(method, path, **kw):
    return requests.request(method, f"https://api.razorpay.com/v1{path}",
                            auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET), timeout=10, **kw)

def _hmac_ok(message, secret, signature):
    import hashlib, hmac
    if not secret or not signature:
        return False
    good = hmac.new(secret.encode(), message if isinstance(message, bytes) else message.encode(),
                    hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, signature)

def mark_paid(order_id, amount_paise, payment_ref, how="Razorpay"):
    """Record the payment once (safe to call twice: page + webhook) and tell everyone."""
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order or order["paid_at"]:
        return False
    rupees = int(round((amount_paise or 0) / 100)) if how == "Razorpay" else int(order["amount"] or 0)
    if how == "Razorpay" and rupees < int(order["amount"] or 0):
        notify_staff(f"⚠️ Order #{order_id}: Razorpay payment {payment_ref} was ₹{rupees}, "
                     f"but the bill is ₹{order['amount']}. Door NOT unlocked. Please check.",
                     "staff_alert", [order_id, f"paid Rs {rupees} but bill is Rs {order['amount']}. Please check."])
        return False
    db.execute("UPDATE orders SET paid_at=?, paid_amount=?, payment_ref=?, updated_at=? WHERE id=? AND paid_at IS NULL",
               (int(time.time()), rupees, payment_ref, int(time.time()), order_id))
    db.commit()
    notify_staff(f"💰 PAID · Order #{order_id} · ₹{rupees} via {how}\n"
                 f"{order['customer_name']} (+91 {order['customer_phone']}) can now open "
                 f"compartment {order['return_compartment']}. Ref: {payment_ref}",
                 "staff_alert", [order_id, f"paid Rs {rupees} via {how}. Customer can now open compartment {order['return_compartment']}."])
    wa_id = "91" + order["customer_phone"]
    if window_open(wa_id):          # free message only inside the 24h window
        link = make_locker_link(order["locker_id"], order["customer_phone"], order["customer_name"])
        send_button(wa_id, f"✅ Payment of ₹{rupees} received for order #{order_id}. Thank you!\n\n"
                           f"Your laundry is in compartment {order['return_compartment']}. Tap below to open it.",
                    "Open Locker", link, footer="Button works for 15 minutes")
    return True

@app.route("/api/pay/create", methods=["POST"])
def pay_create():
    """Start a Razorpay payment for the customer's ready order."""
    if not PAYMENTS_ON:
        return jsonify(ok=False, error="Online payment is not set up yet."), 400
    data = request.get_json(silent=True) or {}
    phone = _verified_phone()
    if not phone:
        return jsonify(ok=False, error="Please verify your number first."), 403
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=? AND customer_phone=? AND status='RETURNED'",
                       (data.get("order_id"), phone)).fetchone()
    if not order:
        return jsonify(ok=False, error="We couldn't find a ready order for your number."), 404
    due = payment_due(order)
    if not due:
        return jsonify(ok=True, paid=True)
    try:
        r = _rzp("POST", "/orders", json={"amount": due * 100, "currency": "INR",
                                          "receipt": f"PW-{order['id']}",
                                          "notes": {"order_id": str(order["id"]), "locker": order["locker_id"],
                                                    "phone": phone}})
        if not r.ok:
            print("Razorpay order failed:", r.status_code, r.text[:300])
            return jsonify(ok=False, error="Payment couldn't start. Please try again."), 502
        rz = r.json()
    except Exception as e:
        print("Razorpay order failed:", e)
        return jsonify(ok=False, error="Payment couldn't start. Please try again."), 502
    db.execute("UPDATE orders SET pay_order_id=? WHERE id=?", (rz["id"], order["id"]))
    db.commit()
    return jsonify(ok=True, key=RAZORPAY_KEY_ID, rzp_order_id=rz["id"], amount=due * 100,
                   name=order["customer_name"], phone=phone, order_id=order["id"])

@app.route("/api/pay/verify", methods=["POST"])
def pay_verify():
    """Razorpay checkout finished on the page: check its signature and mark the order paid."""
    data = request.get_json(silent=True) or {}
    rz_order, rz_pay, sig = data.get("razorpay_order_id"), data.get("razorpay_payment_id"), data.get("razorpay_signature")
    if not _hmac_ok(f"{rz_order}|{rz_pay}", RAZORPAY_KEY_SECRET, sig):
        return jsonify(ok=False, error="We couldn't confirm this payment. If money was taken, contact us."), 400
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE pay_order_id=?", (rz_order,)).fetchone()
    if not order:
        return jsonify(ok=False, error="Order not found."), 404
    if not order["paid_at"]:
        mark_paid(order["id"], int(order["amount"] or 0) * 100, rz_pay)
    order = db.execute("SELECT paid_at FROM orders WHERE id=?", (order["id"],)).fetchone()
    return jsonify(ok=bool(order["paid_at"]))

@app.route("/razorpay/webhook", methods=["POST"])
def razorpay_webhook():
    """Razorpay calls this when a payment succeeds, even if the customer closed the page."""
    raw = request.get_data()
    if not _hmac_ok(raw, RAZORPAY_WEBHOOK_SECRET, request.headers.get("X-Razorpay-Signature")):
        return "bad signature", 400
    try:
        ev = json.loads(raw.decode("utf-8"))
    except Exception:
        return "bad body", 400
    if ev.get("event") in ("payment.captured", "order.paid"):
        pay = ((ev.get("payload") or {}).get("payment") or {}).get("entity") or {}
        rz_order = pay.get("order_id")
        if rz_order:
            order = get_db().execute("SELECT id FROM orders WHERE pay_order_id=?", (rz_order,)).fetchone()
            if order:
                mark_paid(order["id"], pay.get("amount"), pay.get("id"))
    return "ok", 200

@app.route("/api/pay/status")
def pay_status():
    phone = _verified_phone()
    row = get_db().execute("SELECT paid_at FROM orders WHERE id=? AND customer_phone=?",
                           (request.args.get("order_id"), phone or "-")).fetchone()
    return jsonify(paid=bool(row and row["paid_at"]))

@app.route("/staff/api/mark-paid", methods=["POST"])
@staff_required
def staff_mark_paid():
    """Customer paid by cash or direct UPI: staff unlock pickup by hand."""
    data = request.get_json(force=True)
    ok = mark_paid(data.get("order_id"), 0, f"staff:{(data.get('how') or 'cash/UPI')[:20]}",
                   how=(data.get("how") or "cash/UPI")[:20])
    return jsonify(ok=ok)

# ---------------- Payments without a gateway (PAY_MODE = "upi") ----------------
# Customer pays our UPI ID from their own app -> shares the payment screenshot on WhatsApp ->
# staff get an alert with the screenshot and a one-tap Approve -> the pickup page unlocks.
# A screenshot alone is NOT proof (fake-payment apps exist), so a person checks the bank app.
def upi_link(order, with_amount=None):
    """UPI payment link/QR. UPI apps block website-made payment requests that carry an amount
    unless a bank or gateway has signed them ("UPI risk policy"), so unless UPI_MERCHANT=1 we
    leave the amount out: the QR then works like a shop's printed QR and the customer types it."""
    with_amount = UPI_MERCHANT if with_amount is None else with_amount
    p = {"pa": UPI_ID, "pn": UPI_NAME, "cu": "INR"}
    if with_amount:
        p.update(am=f"{int(order['amount'] or 0)}.00", tn=f"Purewash order {order['id']}")
    q = urllib.parse.urlencode(p, quote_via=lambda v, safe, enc, err: urllib.parse.quote(v, safe="@"))
    return f"upi://pay?{q}"

@app.route("/api/pay/upi")
def pay_upi():
    phone = _verified_phone()
    order = get_db().execute("SELECT * FROM orders WHERE id=? AND customer_phone=? AND status='RETURNED'",
                             (request.args.get("order_id"), phone or "-")).fetchone()
    if PAY_MODE != "upi" or not order:
        return jsonify(ok=False, error="Order not found."), 404
    import segno, io
    link = upi_link(order)
    buf = io.BytesIO()
    segno.make(link, error="m").save(buf, kind="svg", scale=6, border=2, dark="#04405a", light="#ffffff",
                                         omitsize=True, xmldecl=False)
    text = (f"Hi Purewash, I've paid ₹{order['amount']} for order #{order['id']}. "
            f"Sending the payment screenshot now.")
    return jsonify(ok=True, upi_link=link, upi_id=UPI_ID, amount=order["amount"], order_id=order["id"],
                   merchant=UPI_MERCHANT, upi_name=UPI_NAME, app_mode=UPI_APP_MODE, confirm=PAY_CONFIRM,
                   qr_svg=buf.getvalue().decode(),
                   share_link=f"https://wa.me/{WA_API_NUMBER}?text={urllib.parse.quote(text)}")

@app.route("/api/pay/upi-qr.png")
def pay_upi_qr_png():
    """The payment QR as an image the customer can save and scan from their gallery."""
    phone = _verified_phone()
    order = get_db().execute("SELECT * FROM orders WHERE id=? AND customer_phone=? AND status='RETURNED'",
                             (request.args.get("order_id"), phone or "-")).fetchone()
    if PAY_MODE != "upi" or not order:
        return "Not found", 404
    import segno, io
    buf = io.BytesIO()
    segno.make(upi_link(order), error="m").save(buf, kind="png", scale=12, border=4, dark="#04405a", light="#ffffff")
    return buf.getvalue(), 200, {"Content-Type": "image/png",
                                 "Content-Disposition": f'attachment; filename="purewash-pay-{order["id"]}.png"'}

MIN_PAY_SECONDS = 8      # "I've paid" only counts if they left for their UPI app at least this long

@app.route("/api/pay/started", methods=["POST"])
def pay_started():
    """The customer tapped a UPI app / copied the ID / saved the QR (sent just before they leave)."""
    data = request.get_json(silent=True, force=True) or {}
    db = get_db()
    db.execute("UPDATE orders SET pay_started_at=? WHERE id=? AND customer_phone=? AND paid_at IS NULL",
               (int(time.time()), data.get("order_id"), _verified_phone() or "-"))
    db.commit()
    return "", 204

@app.route("/api/pay/claim", methods=["POST"])
def pay_claim():
    """Customer tapped "I've paid" on the pickup page."""
    phone = _verified_phone()
    db = get_db()
    order = db.execute("""SELECT * FROM orders WHERE id=? AND customer_phone=? AND status='RETURNED'""",
                       ((request.get_json(silent=True) or {}).get("order_id"), phone or "-")).fetchone()
    if PAY_MODE != "upi" or not order:
        return jsonify(ok=False, error="Order not found."), 404
    if order["paid_at"]:
        return jsonify(ok=True, paid=True)
    started = order["pay_started_at"]
    if not started or time.time() - started < MIN_PAY_SECONDS:
        return jsonify(ok=False, need_pay=True,
                       error="Please pay first: tap Google Pay, PhonePe, Paytm or BHIM above, pay, then come back.")
    db.execute("UPDATE orders SET pay_claimed_at=COALESCE(pay_claimed_at, ?) WHERE id=?", (int(time.time()), order["id"]))
    db.commit()
    review = f"{PUBLIC_URL}/staff/pay/{order['id']}"
    why = _auto_approve_reason(order)
    if why:
        db.execute("UPDATE orders SET pay_check='PENDING' WHERE id=?", (order["id"],))
        db.commit()
        mark_paid(order["id"], 0, "customer-confirmed", how=f"UPI, customer tapped I've paid ({why})")
        return jsonify(ok=True, paid=True)
    notify_staff(f"💳 CHECK PAYMENT · Order #{order['id']} · ₹{order['amount']}\n"
                 f"{order['customer_name']} (+91 {order['customer_phone']}) tapped \"I've paid\" and is waiting at the locker.\n"
                 f"Check the bank app, then approve here: {review}",
                 "staff_alert", [order["id"], f"says paid Rs {order['amount']} and is waiting at the locker. Check bank, then approve: {review}"])
    return jsonify(ok=True, paid=False)

def _ist_hour():
    return time.gmtime(time.time() + 5.5 * 3600).tm_hour

def _auto_approve_reason(order):
    """Why this screenshot can be approved without staff, or None if staff must check first."""
    phone = order["customer_phone"]
    db = get_db()
    if db.execute("SELECT 1 FROM orders WHERE customer_phone=? AND pay_check='UNPAID' LIMIT 1", (phone,)).fetchone():
        return None                                   # never paid a previous one: always check
    if int(order["amount"] or 0) > AUTO_APPROVE_MAX:
        return None
    if AUTO_APPROVE_TRUSTED:
        n = db.execute("SELECT COUNT(*) AS n FROM orders WHERE customer_phone=? AND paid_at IS NOT NULL",
                       (phone,)).fetchone()["n"]
        if n >= AUTO_APPROVE_TRUSTED:
            return "regular customer"
    if AUTO_APPROVE == "always":
        return "24/7 auto-approve"
    if AUTO_APPROVE == "night":
        try:
            start, end = (int(x) for x in AUTO_APPROVE_HOURS.split("-"))
        except ValueError:
            start, end = 21, 8
        h = _ist_hour()
        if (start <= h or h < end) if start > end else (start <= h < end):
            return "night hours"
    return None

def _claim_payment(wa_id, wa_name, text):
    """A customer with an unpaid ready order sent a screenshot / 'paid' message. True = handled."""
    if not (PAYMENTS_ON and PAY_MODE == "upi"):
        return False
    is_media = bool(re.match(r"\[(image|document):", text or ""))
    says_paid = bool(re.search(r"\b(paid|payment|pay(ed)?|sent|transferred|upi)\b", text or "", re.I))
    if not (is_media or says_paid):
        return False
    db = get_db()
    order = db.execute("""SELECT * FROM orders WHERE customer_phone=? AND status='RETURNED' AND paid_at IS NULL
                          AND amount IS NOT NULL AND amount > 0 ORDER BY id DESC LIMIT 1""",
                       (clean_phone(wa_id),)).fetchone()
    if not order:
        return False
    media_id = re.match(r"\[(?:image|document):([^\]]*)\]", text).group(1) if is_media else None
    first_claim = not order["pay_claimed_at"]
    db.execute("UPDATE orders SET pay_claimed_at=COALESCE(pay_claimed_at, ?), pay_proof=COALESCE(?, pay_proof) WHERE id=?",
               (int(time.time()), media_id, order["id"]))
    db.commit()
    # Automatic approval so customers can collect 24/7. Staff confirm against the bank later.
    if media_id:
        why = _auto_approve_reason(order)
        if why:
            db.execute("UPDATE orders SET pay_check='PENDING' WHERE id=?", (order["id"],))
            db.commit()
            mark_paid(order["id"], 0, f"auto:{media_id[:16]}", how=f"UPI, auto-approved ({why})")
            review = f"{PUBLIC_URL}/staff/pay/{order['id']}"
            notify_staff(f"🔎 VERIFY LATER · Order #{order['id']} · ₹{order['amount']} was auto-approved ({why}).\n"
                         f"Check the bank app for this payment, then confirm here: {review}",
                         "staff_alert", [order["id"], f"Rs {order['amount']} auto-approved ({why}). Check bank, then confirm: {review}"])
            return True
    if media_id or first_claim:
        review = f"{PUBLIC_URL}/staff/pay/{order['id']}"
        notify_staff(f"💳 CHECK PAYMENT · Order #{order['id']} · ₹{order['amount']}\n"
                     f"{order['customer_name']} (+91 {order['customer_phone']}) says they paid by UPI"
                     f"{' and sent a screenshot' if media_id else ''}.\n"
                     f"Check your bank / PhonePe Business app, then approve here: {review}",
                     "staff_alert", [order["id"], f"says paid Rs {order['amount']} by UPI. Check bank app, then approve: {review}"])
    if media_id:
        send_text(wa_id, f"Thanks {_clean_name(wa_name).split()[0]}! 🙏 We've got your payment screenshot for "
                         f"order #{order['id']}. We're confirming it now, the locker page will unlock as soon as it's "
                         f"done (usually a few minutes).")
    elif first_claim:
        send_text(wa_id, f"Thanks! Please send the payment screenshot here for order #{order['id']} "
                         f"(₹{order['amount']}) so we can confirm it.")
    return True

@app.route("/staff/media/<int:order_id>")
@staff_required
def staff_media(order_id):
    """Shows the customer's payment screenshot (fetched from WhatsApp)."""
    row = get_db().execute("SELECT pay_proof FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row or not row["pay_proof"] or not WHATSAPP_TOKEN:
        return "No screenshot", 404
    h = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        meta = requests.get(f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{row['pay_proof']}", headers=h, timeout=8).json()
        img = requests.get(meta["url"], headers=h, timeout=15)
        return img.content, 200, {"Content-Type": meta.get("mime_type", "image/jpeg"), "Cache-Control": "private, max-age=600"}
    except Exception as e:
        print("Screenshot fetch failed:", e)
        return "Screenshot not available", 502

@app.route("/staff/pay/<int:order_id>")
@staff_required
def staff_pay_page(order_id):
    o = get_db().execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not o:
        return "Order not found", 404
    return render_template_string(STAFF_PAY_HTML, o=o)

@app.route("/staff/verify")
@staff_required
def staff_verify_list():
    """Daily check: every auto-approved payment still to be matched against the bank."""
    rows = get_db().execute("""SELECT id, customer_name, customer_phone, amount, paid_at, pay_check FROM orders
                               WHERE pay_check IN ('PENDING','UNPAID') ORDER BY pay_check, paid_at""").fetchall()
    return render_template_string(STAFF_VERIFY_HTML, rows=rows,
                                  when=lambda t: time.strftime("%d %b, %I:%M %p", time.gmtime((t or 0) + 5.5 * 3600)))

STAFF_VERIFY_HTML = """<!doctype html><html><head><meta name=viewport content="width=device-width,initial-scale=1">
<title>Payments to check</title><style>
body{font-family:system-ui,sans-serif;background:#04405a;color:#fff;margin:0;padding:18px}
.card{background:#fff;color:#0f1729;border-radius:16px;padding:18px;max-width:520px;margin:auto}
h1{font-size:20px;margin:0 0 6px}.muted{color:#5b6475;font-size:14px}
a.row{display:flex;justify-content:space-between;gap:10px;padding:12px;border:1px solid #e5e7eb;border-radius:12px;margin-top:10px;color:inherit;text-decoration:none}
.amt{font-weight:800;color:#0a8a7e}.bad{border-color:#f5b5ae;background:#fdf1ef}.bad .amt{color:#b42318}
</style></head><body><div class=card>
<h1>Payments to check</h1>
<div class=muted>Auto-approved payments. Match each one in your bank / business app, then tap it to confirm.</div>
{% for r in rows %}<a class="row {{'bad' if r.pay_check=='UNPAID'}}" href="/staff/pay/{{r.id}}">
<span><b>#{{r.id}}</b> {{r.customer_name}}<br><span class=muted>+91 {{r.customer_phone}} · {{when(r.paid_at)}}{% if r.pay_check=='UNPAID' %} · NOT RECEIVED, follow up{% endif %}</span></span>
<span class=amt>₹{{r.amount}}</span></a>
{% else %}<p class=muted style="margin-top:14px">✅ Nothing to check. All payments are confirmed.</p>{% endfor %}
<p class=muted style="margin-top:16px"><a href="/staff">Back to all orders</a></p></div></body></html>"""

@app.route("/staff/api/verify-pay", methods=["POST"])
@staff_required
def staff_verify_pay():
    """After an auto-approval: staff found the money (OK) or not (UNPAID)."""
    data = request.get_json(force=True)
    result = "OK" if data.get("found") else "UNPAID"
    db = get_db()
    o = db.execute("SELECT * FROM orders WHERE id=?", (data.get("order_id"),)).fetchone()
    if not o:
        return jsonify(ok=False)
    db.execute("UPDATE orders SET pay_check=? WHERE id=?", (result, o["id"]))
    db.commit()
    if result == "UNPAID":
        wa_id = "91" + o["customer_phone"]
        msg = (f"Hi {o['customer_name'].split()[0]}, we couldn't find your payment of ₹{o['amount']} for order "
               f"#{o['id']}. Please pay to UPI ID {UPI_ID} and send the screenshot here, or message our team: "
               f"https://wa.me/{WA_SUPPORT_NUMBER}")
        if not (window_open(wa_id) and send_text(wa_id, msg)):
            notify_staff(f"Please call {o['customer_name']} (+91 {o['customer_phone']}) about unpaid order #{o['id']} (₹{o['amount']}).")
    return jsonify(ok=True)

@app.route("/staff/api/reject-pay", methods=["POST"])
@staff_required
def staff_reject_pay():
    data = request.get_json(force=True)
    db = get_db()
    o = db.execute("SELECT * FROM orders WHERE id=?", (data.get("order_id"),)).fetchone()
    if not o or o["paid_at"]:
        return jsonify(ok=False)
    db.execute("UPDATE orders SET pay_claimed_at=NULL, pay_proof=NULL WHERE id=?", (o["id"],))
    db.commit()
    wa_id = "91" + o["customer_phone"]
    if window_open(wa_id):
        send_text(wa_id, f"Sorry, we couldn't find your payment of ₹{o['amount']} for order #{o['id']} yet. "
                         f"Please check it went through, or message our team: https://wa.me/{WA_SUPPORT_NUMBER}")
    return jsonify(ok=True)

STAFF_PAY_HTML = """<!doctype html><html><head><meta name=viewport content="width=device-width,initial-scale=1">
<title>Check payment #{{o.id}}</title><style>
body{font-family:system-ui,sans-serif;background:#04405a;color:#fff;margin:0;padding:18px}
.card{background:#fff;color:#0f1729;border-radius:16px;padding:18px;max-width:480px;margin:auto}
h1{font-size:20px;margin:0 0 4px}.amt{font-size:34px;font-weight:800;color:#0a8a7e;margin:10px 0}
img{width:100%;border-radius:12px;border:1px solid #ddd;margin:12px 0}.muted{color:#5b6475;font-size:14px}
button{width:100%;padding:15px;border:0;border-radius:12px;font-size:16px;font-weight:700;margin-top:10px}
.ok{background:#22d3b4;color:#04202a}.no{background:#fde8e6;color:#b42318}.done{background:#e9f9ef;color:#1a7a4a;padding:12px;border-radius:12px;font-weight:700}
</style></head><body><div class=card>
<h1>Order #{{o.id}} · {{o.customer_name}}</h1><div class=muted>+91 {{o.customer_phone}} · Compartment {{o.return_compartment or '-'}}</div>
<div class=amt>₹{{o.amount}}</div>
{% if o.paid_at and o.pay_check == 'PENDING' %}
<div class=muted><b>Auto-approved</b>, the customer has collected. Check your bank / business app for ₹{{o.amount}}{% if o.customer_name %} from {{o.customer_name}}{% endif %}.</div>
{% if o.pay_proof %}<img src="/staff/media/{{o.id}}" alt="Payment screenshot">{% endif %}
<button class=ok onclick="act('/staff/api/verify-pay',{order_id:{{o.id}},found:true},'The money is in the bank?')">✅ Money is there</button>
<button class=no onclick="act('/staff/api/verify-pay',{order_id:{{o.id}},found:false},'Mark as NOT paid? The customer gets a reminder and is never auto-approved again until settled.')">❌ Not received</button>
{% elif o.paid_at and o.pay_check == 'UNPAID' %}<div class=done style="background:#fde8e6;color:#b42318">❌ Marked NOT received. Follow up with the customer. Their next screenshots need staff approval.</div>
<button class=ok onclick="act('/staff/api/verify-pay',{order_id:{{o.id}},found:true},'The customer has now paid ₹{{o.amount}}?')">✅ They've paid now</button>
{% elif o.paid_at %}<div class=done>✅ Paid ({{o.payment_ref}})</div>
{% else %}
<div class=muted>1. Open your bank / PhonePe Business app and find ₹{{o.amount}}{% if o.customer_name %} from {{o.customer_name}}{% endif %}.<br>2. Only approve if the money is really there.</div>
{% if o.pay_proof %}<img src="/staff/media/{{o.id}}" alt="Payment screenshot">{% else %}<p class=muted>No screenshot sent yet.</p>{% endif %}
<button class=ok onclick="act('/staff/api/mark-paid',{order_id:{{o.id}},how:'UPI'},'Approve payment of ₹{{o.amount}}? The customer can then open the locker.')">✅ Money received, approve</button>
<button class=no onclick="act('/staff/api/reject-pay',{order_id:{{o.id}}},'Tell the customer we could not find the payment?')">Not received</button>
{% endif %}
<p class=muted style="margin-top:16px"><a href="/staff/verify">All payments to check</a> · <a href="/staff">All orders</a></p></div>
<script>async function act(u,b,q){if(!confirm(q))return;const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});const d=await r.json();alert(d.ok?'Done.':'Could not update (maybe already done).');location.reload()}</script>
</body></html>"""

# ---------------- WhatsApp webhook (whatsapp_webhook.py) ----------------
from whatsapp_webhook import wa_bp, register_message_handler
app.register_blueprint(wa_bp)
register_message_handler(handle_incoming_whatsapp)

# ---------------- run ----------------
if __name__ == "__main__":
    init_db()
    # Debug mode exposes Flask's interactive debugger to the internet; keep it off on Render.
    # Set FLASK_DEBUG=1 only when testing on your own computer.
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT",5000)),
            debug=os.environ.get("FLASK_DEBUG") == "1")
