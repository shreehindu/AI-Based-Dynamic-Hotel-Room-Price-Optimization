"""REZORA - hotel booking platform with AI price prediction (Flask + SQLite)."""
import json, os, re, secrets, smtplib, socket, sqlite3, ssl
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from flask import (Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import pricing as P

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env", override=True)
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "replace-this-with-a-long-random-secret-before-deployment")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=4 * 1024 * 1024)
DB = BASE / "instance" / "rezora.db"
DB.parent.mkdir(exist_ok=True)
UPLOADS = BASE / "static" / "uploads"
UPLOADS.mkdir(parents=True, exist_ok=True)

RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")
MAIL_HOST = os.getenv("MAIL_HOST", "smtp.gmail.com")
MAIL_PORT = int(os.getenv("MAIL_PORT", "587"))
MAIL_USER = os.getenv("MAIL_USER", "").strip().strip('"\'')
MAIL_APP_PASSWORD = os.getenv("MAIL_APP_PASSWORD", "").strip().strip('"\'')
MAIL_FROM = os.getenv("MAIL_FROM", "").strip().strip('"\'') or MAIL_USER


def _is_placeholder(v):
    v = (v or "").strip().lower()
    return (not v) or "yourgmail" in v or "your-16" in v or "xxxx" in v


MAIL_WEBHOOK_URL = os.getenv("MAIL_WEBHOOK_URL", "").strip().strip('"\'')
MAIL_WEBHOOK_SECRET = os.getenv("MAIL_WEBHOOK_SECRET", "").strip().strip('"\'')
WEBHOOK_READY = MAIL_WEBHOOK_URL.startswith("https://") and bool(MAIL_WEBHOOK_SECRET) and "your" not in MAIL_WEBHOOK_URL.lower()
SMTP_READY = not (_is_placeholder(MAIL_USER) or _is_placeholder(MAIL_APP_PASSWORD))
MAIL_READY = WEBHOOK_READY or SMTP_READY
RAZORPAY_READY = not (_is_placeholder(RAZORPAY_KEY_ID) or _is_placeholder(RAZORPAY_KEY_SECRET) or "your_" in RAZORPAY_KEY_SECRET)

# ------------------------------------------------------------------ database
def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def q(sql, args=(), one=False):
    with db() as c:
        rows = c.execute(sql, args).fetchall()
    return (rows[0] if rows else None) if one else rows


def ex(sql, args=()):
    con = db()
    try:
        cur = con.execute(sql, args)
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, phone TEXT,
  password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'customer', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hotels(id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT NOT NULL, state TEXT NOT NULL,
  address TEXT, description TEXT, image_url TEXT, stars REAL DEFAULT 3, amenities TEXT DEFAULT '', active INTEGER DEFAULT 1,
  capacity INTEGER DEFAULT 30, airport_km REAL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rooms(id INTEGER PRIMARY KEY, hotel_id INTEGER NOT NULL REFERENCES hotels(id) ON DELETE CASCADE,
  room_name TEXT NOT NULL, price REAL NOT NULL, capacity INTEGER DEFAULT 2, quantity INTEGER DEFAULT 5, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS offers(id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, title TEXT NOT NULL, description TEXT,
  discount_percent REAL DEFAULT 0, active INTEGER DEFAULT 1, valid_until TEXT);
CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, booking_ref TEXT UNIQUE NOT NULL,
  user_id INTEGER NOT NULL REFERENCES users(id), hotel_id INTEGER NOT NULL REFERENCES hotels(id),
  room_id INTEGER NOT NULL REFERENCES rooms(id), checkin TEXT NOT NULL, checkout TEXT NOT NULL, guests INTEGER NOT NULL,
  rooms_count INTEGER NOT NULL, subtotal REAL NOT NULL, discount REAL DEFAULT 0, total REAL NOT NULL, offer_code TEXT,
  price_breakdown TEXT, status TEXT NOT NULL DEFAULT 'pending', payment_method TEXT, payment_id TEXT,
  payment_status TEXT DEFAULT 'unpaid', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS otp_codes(email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires_at TEXT NOT NULL,
  attempts INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""

STATE = {"Delhi": "Delhi", "Jaipur": "Rajasthan", "Mumbai": "Maharashtra", "Goa": "Goa", "Kochi": "Kerala",
         "Pune": "Maharashtra", "Hyderabad": "Telangana", "Kolkata": "West Bengal", "Udaipur": "Rajasthan",
         "Agra": "Uttar Pradesh", "Ahmedabad": "Gujarat", "Chennai": "Tamil Nadu", "Thiruvanthipuram": "Kerala",
         "Chandigarh": "Chandigarh", "Munnar": "Kerala", "Bangalore": "Karnataka", "Manali": "Himachal Pradesh",
         "Shimla": "Himachal Pradesh", "Varanasi": "Uttar Pradesh", "Jaisalmer": "Rajasthan", "Jodhpur": "Rajasthan",
         "Indore": "Madhya Pradesh", "Mysore": "Karnataka", "Nainital": "Uttarakhand", "Amritsar": "Punjab",
         "Darjeeling": "West Bengal", "Ooty": "Tamil Nadu", "Lucknow": "Uttar Pradesh", "Rajkot": "Gujarat",
         "Gangtok": "Sikkim", "Bhubaneswar": "Odisha", "Madurai": "Tamil Nadu", "Mangalore": "Karnataka",
         "Rishikesh": "Uttarakhand", "Surat": "Gujarat", "Panchkula": "Haryana", "Puri": "Odisha",
         "Guwahati": "Assam", "Haridwar": "Uttarakhand", "Srinagar": "Jammu & Kashmir", "Thrissur": "Kerala",
         "Kanpur": "Uttar Pradesh"}
KEYWORDS = {"spa": "Spa", "restaurant": "Restaurant", "bar": "Bar", "gym": "Gym", "fitness": "Gym", "lake": "Lake View",
            "beach": "Beach Access", "conference": "Conference Hall", "airport": "Airport Shuttle", "garden": "Garden",
            "heritage": "Heritage", "palace": "Heritage", "mountain": "Mountain View", "river": "River View"}
ROOM_TIERS = [("Standard Room", 1.0, 2, .6), ("Deluxe Room", 1.45, 3, .3), ("Premium Suite", 2.3, 4, .1)]
SEED_PER_CITY = 4


def seed_hotels(con):
    """Seed hotels using real hotel profiles from the StayRate dataset (illustrative, not live inventory)."""
    import pandas as pd
    df = P.load_data()
    df = df[df["HotelCapacity"] > 0]
    df = df[df["StarRating"] >= 2]
    agg = df.groupby(["CityName", "HotelName"]).agg(
        stars=("StarRating", "first"), cap=("HotelCapacity", "first"), airport=("Airport", "first"),
        desc=("HotelDescription", "first"), addr=("HotelAddress", "first"), rent=("RoomRent", "median"),
        wifi=("FreeWifi", "max"), brk=("FreeBreakfast", "max"), pool=("HasSwimmingPool", "max")).reset_index()
    agg = agg[(agg["rent"] >= 700) & (agg["rent"] <= 80000)]
    for city, g in agg.groupby("CityName"):
        g = g.sort_values(["stars", "rent"], ascending=False).reset_index(drop=True)
        n = min(SEED_PER_CITY, len(g))
        pick = sorted({int(round(i * (len(g) - 1) / max(n - 1, 1))) for i in range(n)})
        for i in pick:
            r = g.iloc[i]
            desc = str(r["desc"]) if isinstance(r["desc"], str) and len(r["desc"]) > 15 else \
                f"{r['stars']:g}-star stay in {city} with warm service and easy access to the city's highlights."
            am = []
            if r["wifi"]: am.append("Wi-Fi")
            if r["brk"]: am.append("Breakfast")
            if r["pool"]: am.append("Pool")
            low = desc.lower()
            for k, v in KEYWORDS.items():
                if k in low and v not in am: am.append(v)
            am.append("Air conditioning")
            cap = int(r["cap"])
            hid = con.execute(
                "INSERT INTO hotels(name,city,state,address,description,image_url,stars,amenities,capacity,airport_km,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (r["HotelName"], city, STATE.get(city, "India"), r["addr"], desc,
                 "https://picsum.photos/seed/" + re.sub(r"\W+", "", r["HotelName"])[:30] + "/1200/800",
                 float(r["stars"]), ",".join(am), cap, float(r["airport"]), datetime.utcnow().isoformat())).lastrowid
            for name, ratio, guests, share in ROOM_TIERS:
                con.execute("INSERT INTO rooms(hotel_id,room_name,price,capacity,quantity) VALUES(?,?,?,?,?)",
                            (hid, name, P.round_price(r["rent"] * ratio, 50), guests, max(1, round(cap * share))))


def init_db():
    con = db()
    con.executescript(SCHEMA)
    # Admin access is claimed by the first email address that successfully verifies
    # an OTP. Older demo installs seeded admin@rezora.in; demote that placeholder
    # so the owner can claim the first real admin account without fixed credentials.
    con.execute("UPDATE users SET role='customer' WHERE role='admin' AND lower(email)='admin@rezora.in'")
    if not con.execute("SELECT 1 FROM hotels").fetchone():
        seed_hotels(con)
    if not con.execute("SELECT 1 FROM offers").fetchone():
        for code, t, d, p in (("WELCOME10", "A warm welcome", "10% off your first REZORA stay.", 10),
                              ("LUXE15", "Luxury weekender", "15% off a stay at any 5-star hotel.", 15),
                              ("FESTIVE20", "Festive season", "20% off, for a limited time.", 20)):
            con.execute("INSERT INTO offers(code,title,description,discount_percent,valid_until) VALUES(?,?,?,?,?)",
                        (code, t, d, p, (date.today() + timedelta(days=365)).isoformat()))
    for k, v in (("upi_id", os.getenv("UPI_ID", "")), ("upi_name", os.getenv("UPI_NAME", "REZORA Hotels")),
                 ("upi_qr", ""), ("dynamic_pricing", "1")):
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    con.commit(); con.close()


def setting(key, default=""):
    r = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return r["value"] if r and r["value"] is not None else default


def set_setting(key, value):
    ex("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# ------------------------------------------------------------------ helpers
def money(v):
    return "₹{:,.0f}".format(v or 0)


def current_user():
    if "uid" not in session: return None
    return q("SELECT * FROM users WHERE id=?", (session["uid"],), one=True)


def login_required(fn):
    @wraps(fn)
    def w(*a, **kw):
        if not current_user():
            flash("Please sign in to continue.", "warning"); return redirect(url_for("login"))
        return fn(*a, **kw)
    return w


def customer_required(fn):
    @wraps(fn)
    def w(*a, **kw):
        u = current_user()
        if not u:
            flash("Please sign in to continue.", "warning"); return redirect(url_for("login"))
        if u["role"] != "customer": abort(403)
        return fn(*a, **kw)
    return w


def admin_required(fn):
    @wraps(fn)
    def w(*a, **kw):
        u = current_user()
        if not u or u["role"] != "admin": abort(403)
        return fn(*a, **kw)
    return w


@app.before_request
def same_origin_posts():
    """Basic CSRF defence: reject cross-site form posts (cookies are also SameSite=Lax)."""
    if request.method == "POST":
        src = request.headers.get("Origin") or request.headers.get("Referer")
        if src and re.sub(r"^https?://", "", src).split("/")[0] != request.host:
            abort(400, "Blocked a request from another site.")


@app.context_processor
def inject_globals():
    return {"site_user": current_user(), "money": money, "now_date": date.today().isoformat(),
            "razorpay_key_id": RAZORPAY_KEY_ID}


def parse_date(s):
    try: return datetime.strptime(s or "", "%Y-%m-%d").date()
    except ValueError: return None


def page_args(total, per, page):
    pages = max(1, -(-total // per)); page = min(max(page, 1), pages)
    return page, pages, (page - 1) * per


def available_rooms(room, ci, co):
    stale = (datetime.utcnow() - timedelta(minutes=30)).isoformat()
    used = q("""SELECT COALESCE(SUM(rooms_count),0) n FROM bookings WHERE room_id=? AND status!='cancelled'
                AND NOT (payment_status='unpaid' AND created_at<?) AND checkin<? AND checkout>?""",
             (room["id"], stale, co.isoformat(), ci.isoformat()), one=True)["n"]
    return max(room["quantity"] - used, 0)


def calc_offer(code, subtotal):
    if not code: return None, 0, ""
    o = q("SELECT * FROM offers WHERE code=? AND active=1", (code.strip().upper(),), one=True)
    if not o: return None, 0, "That offer code is not valid."
    if o["valid_until"] and o["valid_until"] < date.today().isoformat(): return None, 0, "That offer has expired."
    return o, round(subtotal * o["discount_percent"] / 100), ""


# ------------------------------------------------------------------ AI pricing helpers
def dynamic_on():
    return setting("dynamic_pricing", "1") == "1"


def day_multipliers(hotel, dates):
    """AI demand factor per date for this hotel (all 1.0 when dynamic pricing is switched off)."""
    if not dates: return []
    if not dynamic_on(): return [1.0] * len(dates)
    prof, _ = P.profile_from_hotel(hotel)
    return P.multipliers(prof, dates)


def nightly_prices(room, mults):
    return [P.round_price(room["price"] * m, 10) for m in mults]


# ------------------------------------------------------------------ login (Gmail OTP for customers)
def mail_setup_problem():
    """Say exactly what is wrong with the email settings."""
    env = BASE / ".env"
    if not env.exists():
        hint = " (you have '.env.txt': rename it to '.env')" if (BASE / ".env.txt").exists() else ""
        return f"No .env file found in {BASE}{hint}. Copy .env.example to .env there, fill in the email settings, then restart the app."
    if _is_placeholder(MAIL_USER):
        return "MAIL_USER in your .env is empty or still the example value. Put your real Gmail address there, save, and restart the app."
    return "MAIL_APP_PASSWORD in your .env is empty or still the example value. Put your 16-character Google App Password there, save, and restart the app."


def webhook_deliver(to, subject, text, html):
    """Send through your own Google Apps Script relay over HTTPS (port 443), which works even when the
    network blocks Gmail's mail ports."""
    import urllib.request
    body = json.dumps({"secret": MAIL_WEBHOOK_SECRET, "to": to, "subject": subject, "text": text, "html": html}).encode()
    req = urllib.request.Request(MAIL_WEBHOOK_URL, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        result = json.loads(raw)
    except ValueError:
        raise RuntimeError("The email relay did not answer correctly. Check that the Apps Script is deployed as a Web app with access set to 'Anyone'.")
    if not result.get("ok"):
        if "secret" in str(result.get("error", "")):
            raise RuntimeError("The email relay rejected the secret. MAIL_WEBHOOK_SECRET in .env must match the SECRET in your Apps Script.")
        raise RuntimeError(f"The email relay could not send the email: {result.get('error', 'unknown error')}")


def send_otp(email, code):
    """Email the sign-in code (Apps Script relay if configured, otherwise Gmail SMTP)."""
    if not MAIL_READY:
        raise RuntimeError(mail_setup_problem())
    subject = f"{code} is your REZORA sign-in code"
    text = (f"Your REZORA sign-in code is {code}.\n\nIt expires in 10 minutes. Never share this code with anyone.\n"
            "If you did not try to sign in, you can ignore this email.")
    html = f"""<div style="font-family:Arial,sans-serif;max-width:460px;margin:auto;padding:28px;background:#f7f4ee;border:1px solid #e3dccb">
<div style="font-family:Georgia,serif;font-size:22px;letter-spacing:3px;color:#09221b">REZORA</div>
<p style="color:#4b5a52;margin:22px 0 8px">Your sign-in code is</p>
<div style="font-size:34px;font-weight:700;letter-spacing:10px;color:#09221b;background:#fff;border:1px solid #c9a66b;padding:14px 0;text-align:center">{code}</div>
<p style="color:#4b5a52;font-size:13px;margin-top:20px">It expires in 10 minutes. Never share this code with anyone. If you did not try to sign in, ignore this email.</p></div>"""
    try:
        if WEBHOOK_READY:
            webhook_deliver(email, subject, text, html)
            return
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, f"REZORA <{MAIL_FROM or MAIL_USER}>", email
        msg.set_content(text); msg.add_alternative(html, subtype="html")
        smtp_deliver(msg)
    except RuntimeError:
        raise
    except smtplib.SMTPAuthenticationError:
        raise RuntimeError("Gmail rejected the login. Check MAIL_USER and use a Google App Password (not your normal password).")
    except smtplib.SMTPRecipientsRefused:
        raise RuntimeError("That email address was refused. Please check it and try again.")
    except smtplib.SMTPSenderRefused:
        raise RuntimeError(f"Gmail refused to send from {MAIL_USER}. Check MAIL_USER and MAIL_FROM in .env.")
    except socket.gaierror:
        raise RuntimeError("Cannot find the mail server. Check that this computer is online and DNS works.")
    except ssl.SSLError as e:
        print(f"[REZORA] Email SSL error: {e}")
        raise RuntimeError("A secure connection could not be made. An antivirus or proxy may be intercepting it; try turning off its email/web shield.")
    except (TimeoutError, ConnectionError, socket.timeout, OSError) as e:
        print(f"[REZORA] Email network error: {type(e).__name__}: {e}")
        if WEBHOOK_READY:
            raise RuntimeError("Could not reach the email relay (script.google.com). Check the internet connection and that MAIL_WEBHOOK_URL is the full Web app URL.")
        raise RuntimeError("This network is blocking the connection to Gmail's mail server (ports 587 and 465). Use the HTTPS email relay described in the README (email_relay.gs), try a mobile hotspot, or turn off VPN / antivirus email protection.")
    except Exception as e:
        print(f"[REZORA] Email failed: {type(e).__name__}: {e}")
        raise RuntimeError(f"Email could not be sent ({type(e).__name__}). See the terminal window for details.")


def smtp_deliver(msg):
    """Try Gmail on port 587 (STARTTLS) and then 465 (SSL); some networks block one of them."""
    ctx = ssl.create_default_context()
    pw = MAIL_APP_PASSWORD.replace(" ", "")
    attempts = [("ssl", 465), ("starttls", MAIL_PORT)] if MAIL_PORT == 465 else [("starttls", MAIL_PORT), ("ssl", 465)]
    last = None
    for mode, port in attempts:
        try:
            if mode == "ssl":
                with smtplib.SMTP_SSL(MAIL_HOST, port, timeout=15, context=ctx) as srv:
                    srv.login(MAIL_USER, pw); srv.send_message(msg)
            else:
                with smtplib.SMTP(MAIL_HOST, port, timeout=15) as srv:
                    srv.starttls(context=ctx); srv.login(MAIL_USER, pw); srv.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError:
            raise                      # wrong password: trying another port will not help
        except (OSError, smtplib.SMTPException) as e:
            print(f"[REZORA] Gmail via {mode}:{port} failed: {type(e).__name__}: {e}")
            last = e
    raise last


def issue_otp(email):
    """Create a 6-digit code, store its hash and email it. Returns None, or an error message."""
    code = f"{secrets.randbelow(1000000):06d}"
    ex("INSERT INTO otp_codes(email,code_hash,expires_at,attempts) VALUES(?,?,?,0) ON CONFLICT(email) DO UPDATE SET code_hash=excluded.code_hash,expires_at=excluded.expires_at,attempts=0",
       (email, generate_password_hash(code), (datetime.utcnow() + timedelta(minutes=10)).isoformat()))
    try: send_otp(email, code)
    except Exception as e:
        ex("DELETE FROM otp_codes WHERE email=?", (email,))
        return str(e)
    return None


def check_otp_code(email, code):
    """Returns None when the code is right, otherwise an error message."""
    row = q("SELECT * FROM otp_codes WHERE email=?", (email,), one=True)
    if not row: return "Request a new code first."
    if (row["attempts"] or 0) >= 5: return "Too many wrong attempts. Please request a new code."
    ex("UPDATE otp_codes SET attempts=attempts+1 WHERE email=?", (email,))
    if datetime.fromisoformat(row["expires_at"]) < datetime.utcnow(): return 'That code has expired. Tap "Send a new code".'
    if not check_password_hash(row["code_hash"], code): return "That code is not correct."
    ex("DELETE FROM otp_codes WHERE email=?", (email,))
    return None


def start_customer_otp(email):
    if "@" not in email or "." not in email.split("@")[-1]: return "Enter a valid email address."
    u = q("SELECT role FROM users WHERE email=?", (email,), one=True)
    if u and u["role"] == "admin": return "This email belongs to an administrator. Choose Admin to sign in."
    err = issue_otp(email)
    if err: return err
    session["verify_email"] = email
    flash(f"We emailed a six-digit code to {email}. It expires in 10 minutes. Check your spam folder if you cannot see it.", "success")
    return None


def start_admin_otp(email, first_admin=False):
    err = issue_otp(email)
    if err: return err
    session.pop("verify_email", None)
    session["admin_pending_email"] = email
    session["admin_first_setup"] = bool(first_admin)
    flash(f"We emailed a six-digit administrator verification code to {email}. It expires in 10 minutes.", "success")
    return None


@app.route("/")
def index():
    u = current_user()
    if not u: return redirect(url_for("login"))
    return redirect(url_for("admin_dashboard") if u["role"] == "admin" else url_for("hotels"))


@app.route("/login", methods=["GET", "POST"])
def login():
    u = current_user()
    if u: return redirect(url_for("admin_dashboard") if u["role"] == "admin" else url_for("hotels"))
    if request.method == "POST":
        email = request.form.get("email", "").lower().strip()
        role = request.form.get("role", "customer")
        if role == "customer":
            err = start_customer_otp(email)
            if err: flash(err, "danger"); return redirect(url_for("login"))
            return redirect(url_for("verify_otp"))
        if role == "admin":
            if "@" not in email or "." not in email.split("@")[-1]:
                flash("Enter a valid email address.", "danger"); return redirect(url_for("login") + "?role=admin")
            admins = q("SELECT id FROM users WHERE role='admin' LIMIT 1", one=True)
            admin = q("SELECT * FROM users WHERE email=? AND role='admin'", (email,), one=True)
            if admins and not admin:
                flash("This email is not an approved administrator account. Ask the existing administrator to grant access.", "danger")
                return redirect(url_for("login") + "?role=admin")
            if not admins:
                # First verified email claims the administrator role.
                existing = q("SELECT * FROM users WHERE email=?", (email,), one=True)
                if existing and existing["role"] == "customer":
                    flash("This email is already registered as a customer. Use another email for the first administrator account.", "danger")
                    return redirect(url_for("login") + "?role=admin")
                first_admin = True
            else:
                first_admin = False
            err = start_admin_otp(email, first_admin=first_admin)
            if err: flash(err, "danger"); return redirect(url_for("login") + "?role=admin")
            return redirect(url_for("admin_verify"))
        flash("Choose Customer or Admin.", "danger")
    return render_template("login.html", role=request.args.get("role", "customer"))


@app.route("/admin-verify", methods=["GET", "POST"])
def admin_verify():
    email = session.get("admin_pending_email")
    first_admin = bool(session.get("admin_first_setup"))
    if not email: return redirect(url_for("login") + "?role=admin")
    if request.method == "POST":
        err = check_otp_code(email, request.form.get("otp", "").strip())
        if err:
            flash(err, "danger"); return render_template("verify_admin.html", email=email, first_admin=first_admin)
        admin = q("SELECT * FROM users WHERE email=? AND role='admin'", (email,), one=True)
        if first_admin:
            # Re-check atomically at completion so two simultaneous first claims cannot both win.
            with db() as con:
                if con.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone():
                    flash("An administrator account has already been registered. Please sign in with its email.", "danger")
                    session.pop("admin_pending_email", None); session.pop("admin_first_setup", None)
                    return redirect(url_for("login") + "?role=admin")
                uid = con.execute(
                    "INSERT INTO users(name,email,phone,password_hash,role,created_at) VALUES(?,?,?,?,?,?)",
                    ("REZORA Administrator", email, None, generate_password_hash(secrets.token_urlsafe(32)), "admin", datetime.utcnow().isoformat())
                ).lastrowid
        elif not admin:
            session.pop("admin_pending_email", None); session.pop("admin_first_setup", None)
            flash("This email is not an approved administrator account.", "danger")
            return redirect(url_for("login") + "?role=admin")
        else:
            uid = admin["id"]
        session.clear(); session["uid"] = uid
        flash("Administrator email verified. Welcome to REZORA.", "success"); return redirect(url_for("admin_dashboard"))
    return render_template("verify_admin.html", email=email, first_admin=first_admin)


@app.route("/admin-resend", methods=["POST"])
def admin_resend():
    email = session.get("admin_pending_email")
    if not email: return redirect(url_for("login") + "?role=admin")
    err = start_admin_otp(email, first_admin=bool(session.get("admin_first_setup")))
    if err: flash(err, "danger")
    return redirect(url_for("admin_verify"))


@app.route("/register")
def register():
    return redirect(url_for("login"))


@app.route("/resend-otp", methods=["POST"])
def resend_otp():
    email = session.get("verify_email")
    if not email: return redirect(url_for("login"))
    err = start_customer_otp(email)
    if err: flash(err, "danger")
    return redirect(url_for("verify_otp"))


@app.route("/verify-otp", methods=["GET", "POST"])
def verify_otp():
    email = session.get("verify_email")
    if not email: return redirect(url_for("login"))
    existing = q("SELECT * FROM users WHERE email=?", (email,), one=True)
    if request.method == "POST":
        code = request.form.get("otp", "").strip(); name = request.form.get("name", "").strip()
        phone = re.sub(r"[^\d+]", "", request.form.get("phone", ""))[:15]
        if not existing and len(name) < 2:
            flash("Please tell us your name to create your account.", "danger")
            return render_template("verify.html", email=email, existing=existing)
        row = q("SELECT * FROM otp_codes WHERE email=?", (email,), one=True)
        if not row: flash("Request a new code first.", "danger"); return redirect(url_for("login"))
        if (row["attempts"] or 0) >= 5:
            flash("Too many wrong attempts. Please request a new code.", "danger")
            return render_template("verify.html", email=email, existing=existing)
        ex("UPDATE otp_codes SET attempts=attempts+1 WHERE email=?", (email,))
        if datetime.fromisoformat(row["expires_at"]) < datetime.utcnow():
            flash('That code has expired. Tap "Send a new code".', "danger")
            return render_template("verify.html", email=email, existing=existing)
        if not check_password_hash(row["code_hash"], code):
            flash("That code is not correct.", "danger")
            return render_template("verify.html", email=email, existing=existing)
        ex("DELETE FROM otp_codes WHERE email=?", (email,))
        uid = existing["id"] if existing else ex(
            "INSERT INTO users(name,email,phone,password_hash,role,created_at) VALUES(?,?,?,?,?,?)",
            (name, email, phone, generate_password_hash(secrets.token_urlsafe(24)), "customer", datetime.utcnow().isoformat()))
        session.clear(); session["uid"] = uid
        flash("Welcome to REZORA.", "success"); return redirect(url_for("hotels"))
    return render_template("verify.html", email=email, existing=existing)


@app.route("/logout")
def logout():
    session.clear(); flash("You have been signed out.", "success"); return redirect(url_for("login"))


# ------------------------------------------------------------------ customer: hotels
PER_PAGE = 24


@app.route("/hotels")
@customer_required
def hotels():
    city = request.args.get("city", "").strip(); qs = request.args.get("q", "").strip()
    stars = request.args.get("stars", ""); maxp = request.args.get("max_price", "").strip()
    sort = request.args.get("sort", ""); page = request.args.get("page", 1, type=int)
    where, args = "h.active=1", []
    if city: where += " AND (h.city LIKE ? OR h.state LIKE ?)"; args += [f"%{city}%"] * 2
    if qs: where += " AND (h.name LIKE ? OR h.description LIKE ? OR h.amenities LIKE ?)"; args += [f"%{qs}%"] * 3
    if stars.replace(".", "").isdigit(): where += " AND h.stars>=?"; args.append(float(stars))
    having = ""
    if maxp.isdigit(): having = " HAVING from_price<=?"; args.append(int(maxp))
    base = f"""SELECT h.*, MIN(r.price) from_price FROM hotels h JOIN rooms r ON r.hotel_id=h.id AND r.active=1
               WHERE {where} GROUP BY h.id{having}"""
    total = len(q(base, args))
    page, pages, off = page_args(total, PER_PAGE, page)
    order = {"price_asc": "from_price ASC", "price_desc": "from_price DESC", "stars": "h.stars DESC, from_price"}.get(sort, "h.id")
    rows = q(f"{base} ORDER BY {order} LIMIT {PER_PAGE} OFFSET {off}", args)
    offers = q("SELECT * FROM offers WHERE active=1 AND (valid_until IS NULL OR valid_until>=?)", (date.today().isoformat(),))
    cities = [r["city"] for r in q("SELECT DISTINCT city FROM hotels WHERE active=1 ORDER BY city")]
    return render_template("hotels.html", hotels=rows, offers=offers, cities=cities, total=total, page=page, pages=pages,
                           f=dict(city=city, q=qs, stars=stars, max_price=maxp, sort=sort))


# ------------------------------------------------------------------ admin: complete AI pricing workspace
def price_rows(search=""):
    """Current vs AI-recommended standard-room price for every active hotel."""
    sql = "SELECT h.*, (SELECT MIN(price) FROM rooms WHERE hotel_id=h.id AND active=1) cur FROM hotels h WHERE h.active=1"
    args = []
    if search:
        sql += " AND (h.name LIKE ? OR h.city LIKE ?)"; args = [f"%{search}%"] * 2
    hs = [h for h in q(sql + " ORDER BY h.city, h.name", args) if h["cur"]]
    if not hs: return []
    profs = [P.profile_from_hotel(h) for h in hs]
    recs = P.predict_profiles([prof for prof, _ in profs])
    out = []
    for h, (_, known), rec in zip(hs, profs, recs):
        rec = P.round_price(rec, 50)
        out.append(dict(id=h["id"], name=h["name"], city=h["city"], stars=h["stars"], cur=h["cur"], rec=rec, known=known,
                        gap_pct=round((rec - h["cur"]) / h["cur"] * 100, 1)))
    return out


def apply_recommendation(hid):
    h = q("SELECT * FROM hotels WHERE id=?", (hid,), one=True)
    cur = q("SELECT MIN(price) n FROM rooms WHERE hotel_id=? AND active=1", (hid,), one=True)["n"]
    if not h or not cur: return False
    rec = P.round_price(P.recommended_base(P.profile_from_hotel(h)[0]), 50)
    ratio = rec / cur
    for r in q("SELECT id,price FROM rooms WHERE hotel_id=? AND active=1", (hid,)):
        ex("UPDATE rooms SET price=? WHERE id=?", (max(P.round_price(r["price"] * ratio, 50), 300), r["id"]))
    return True


@app.route("/admin/ai-price-prediction", methods=["GET"])
@admin_required
def admin_ai_prediction():
    search = request.args.get("q", "").strip(); page = request.args.get("page", 1, type=int); flt = request.args.get("flt", "")
    rows = price_rows(search)
    if flt == "over": rows = [r for r in rows if r["gap_pct"] > 10]
    elif flt == "under": rows = [r for r in rows if r["gap_pct"] < -10]
    total = len(rows); page, pages, off = page_args(total, 20, page)
    sim = None; sim_hotels = q("SELECT id,name,city FROM hotels WHERE active=1 ORDER BY city,name")
    sid = request.args.get("sim_hotel", type=int); sd = parse_date(request.args.get("sim_date")) or date.today() + timedelta(days=14)
    if sid:
        h = q("SELECT * FROM hotels WHERE id=? AND active=1", (sid,), one=True)
        if h:
            prof, known = P.profile_from_hotel(h)
            rent = P.predict_rent(prof, sd); mult = P.multipliers(prof, [sd])[0]; rec = P.recommended_base(prof)
            cur = q("SELECT MIN(price) n FROM rooms WHERE hotel_id=? AND active=1", (sid,), one=True)["n"]
            sim = dict(h=h, date=sd, market=P.round_price(rent, 10), mult=round(mult, 2), rec=P.round_price(rec, 50), cur=cur,
                       final=P.round_price((cur or rec) * mult, 10), known=known)
    meta = P.meta()
    return render_template("admin_ai_pricing.html", rows=rows[off:off + 20], total=total, page=page, pages=pages, q=search, flt=flt,
                           meta=meta, dynamic=dynamic_on(), sim=sim, sim_hotels=sim_hotels, sim_hotel=sid, sim_date=sd)


@app.route("/admin/ai-price-prediction/apply/<int:hid>", methods=["POST"])
@admin_required
def admin_pricing_apply(hid):
    flash("AI price applied to all room types of this hotel." if apply_recommendation(hid) else "Hotel not found.", "success")
    return redirect(url_for("admin_ai_prediction", **request.args))


@app.route("/admin/ai-price-prediction/apply-all", methods=["POST"])
@admin_required
def admin_pricing_apply_all():
    n = sum(1 for r in price_rows() if apply_recommendation(r["id"]))
    flash(f"AI prices applied to {n} hotels.", "success")
    return redirect(url_for("admin_ai_prediction"))


@app.route("/admin/ai-price-prediction/dynamic", methods=["POST"])
@admin_required
def admin_pricing_dynamic():
    set_setting("dynamic_pricing", "0" if dynamic_on() else "1")
    flash("Dynamic pricing is now " + ("ON: nightly prices follow AI demand." if dynamic_on() else "OFF: customers pay the listed price."), "info")
    return redirect(url_for("admin_ai_prediction"))


@app.route("/admin/ai-price-prediction/retrain", methods=["POST"])
@admin_required
def admin_pricing_retrain():
    m = P.ensure_model(force=True)
    flash(f"Model retrained on {m['rows']:,} rows. Median error on unseen hotels: {m['holdout']['median_error_pct']}%.", "success")
    return redirect(url_for("admin_ai_prediction"))


@app.route("/hotel/<int:hotel_id>")
@customer_required
def hotel_detail(hotel_id):
    h = q("SELECT * FROM hotels WHERE id=? AND active=1", (hotel_id,), one=True) or abort(404)
    today = date.today()
    ci = parse_date(request.args.get("checkin")) or today + timedelta(days=7)
    co = parse_date(request.args.get("checkout")) or ci + timedelta(days=1)
    if ci < today: ci = today
    if co <= ci: co = ci + timedelta(days=1)
    if (co - ci).days > 30: co = ci + timedelta(days=30)
    stay = [ci + timedelta(i) for i in range((co - ci).days)]
    strip = [today + timedelta(i) for i in range(14)]
    allm = day_multipliers(h, stay + strip)
    sm, tm = allm[:len(stay)], allm[len(stay):]
    rooms = []
    for r in q("SELECT * FROM rooms WHERE hotel_id=? AND active=1 ORDER BY price", (hotel_id,)):
        pr = nightly_prices(r, sm)
        rooms.append(dict(r, free=available_rooms(r, ci, co), nightly=pr, per_night=round(sum(pr) / len(pr)), stay_total=sum(pr)))
    std = rooms[0] if rooms else None
    trend = []
    if std:
        vals = nightly_prices(std, tm); lo, hi = min(vals), max(vals)
        trend = [dict(d=d, next=d + timedelta(1), price=p, h=30 + (0 if hi == lo else 60 * (p - lo) / (hi - lo)), best=(p == lo)) for d, p in zip(strip, vals)]
    prof, known = P.profile_from_hotel(h)
    return render_template("hotel.html", hotel=h, rooms=rooms, ci=ci, co=co, stay=stay, mults=sm, trend=trend,
                           nights=len(stay), dynamic=dynamic_on(), known_city=known,
                           offers=q("SELECT * FROM offers WHERE active=1 AND (valid_until IS NULL OR valid_until>=?)", (today.isoformat(),)))


@app.route("/book/<int:room_id>", methods=["POST"])
@customer_required
def book(room_id):
    room = q("SELECT r.*, h.id hid FROM rooms r JOIN hotels h ON h.id=r.hotel_id WHERE r.id=? AND r.active=1 AND h.active=1",
             (room_id,), one=True) or abort(404)
    hotel = q("SELECT * FROM hotels WHERE id=?", (room["hid"],), one=True)
    ci, co = parse_date(request.form.get("checkin")), parse_date(request.form.get("checkout"))
    n_rooms = max(request.form.get("rooms_count", 1, type=int), 1); guests = max(request.form.get("guests", 1, type=int), 1)
    back = url_for("hotel_detail", hotel_id=hotel["id"], checkin=request.form.get("checkin"), checkout=request.form.get("checkout"))
    if not ci or not co or ci < date.today() or co <= ci or (co - ci).days > 30:
        flash("Choose valid dates: check-out after check-in, not in the past, at most 30 nights.", "danger"); return redirect(back)
    if guests > room["capacity"] * n_rooms:
        flash(f"This room sleeps {room['capacity']} guests. Add rooms or choose a larger room.", "danger"); return redirect(back)
    if n_rooms > available_rooms(room, ci, co):
        flash("Not enough rooms available for those dates.", "danger"); return redirect(back)
    stay = [ci + timedelta(i) for i in range((co - ci).days)]
    mults = day_multipliers(hotel, stay)               # priced on the server, never trusted from the browser
    prices = nightly_prices(room, mults)
    subtotal = sum(prices) * n_rooms
    offer, disc, err = calc_offer(request.form.get("offer", ""), subtotal)
    if err: flash(err, "danger"); return redirect(back)
    ref = "RZ" + datetime.utcnow().strftime("%y%m%d") + secrets.token_hex(3).upper()
    ex("""INSERT INTO bookings(booking_ref,user_id,hotel_id,room_id,checkin,checkout,guests,rooms_count,subtotal,discount,total,
          offer_code,price_breakdown,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
       (ref, current_user()["id"], hotel["id"], room["id"], ci.isoformat(), co.isoformat(), guests, n_rooms, subtotal, disc,
        subtotal - disc, offer["code"] if offer else None,
        json.dumps([[d.isoformat(), p, round(m, 2)] for d, p, m in zip(stay, prices, mults)]), datetime.utcnow().isoformat()))
    return redirect(url_for("checkout", ref=ref))


def my_booking(ref):
    u = current_user()
    b = q("""SELECT b.*, h.name hotel_name, h.city, h.state, r.room_name FROM bookings b JOIN hotels h ON h.id=b.hotel_id
             JOIN rooms r ON r.id=b.room_id WHERE b.booking_ref=? AND (b.user_id=? OR ?='admin')""",
          (ref, u["id"], u["role"]), one=True)
    return b or abort(404)


# ------------------------------------------------------------------ payments
@app.route("/checkout/<ref>")
@customer_required
def checkout(ref):
    b = my_booking(ref)
    if b["payment_status"] in ("paid", "submitted") or b["status"] == "cancelled":
        return redirect(url_for("booking_view", ref=ref))
    upi_id, upi_name, qr_file = setting("upi_id"), setting("upi_name", "REZORA Hotels"), setting("upi_qr")
    qr_uri = None
    if upi_id and not qr_file:
        import segno
        uri = f"upi://pay?pa={upi_id}&pn={upi_name.replace(' ', '%20')}&am={b['total']:.2f}&cu=INR&tn={b['booking_ref']}"
        qr_uri = segno.make(uri, error="m").svg_data_uri(scale=5, dark="#09221b")
    breakdown = json.loads(b["price_breakdown"] or "[]")
    return render_template("checkout.html", b=b, upi_id=upi_id, qr_file=qr_file, qr_uri=qr_uri, rzp=RAZORPAY_READY,
                           breakdown=breakdown, dynamic_days=[x for x in breakdown if x[2] > 1.0])


def luhn(num):
    s, alt = 0, False
    for ch in reversed(num):
        d = int(ch)
        if alt: d = d * 2 - 9 if d * 2 > 9 else d * 2
        s += d; alt = not alt
    return s % 10 == 0


@app.route("/checkout/<ref>/card", methods=["POST"])
@customer_required
def pay_card(ref):
    b = my_booking(ref)
    if b["payment_status"] != "unpaid": return redirect(url_for("booking_view", ref=ref))
    num = re.sub(r"\D", "", request.form.get("number", "")); cvv = re.sub(r"\D", "", request.form.get("cvv", ""))
    kind = "debit" if request.form.get("card_type") == "debit" else "credit"
    m = re.match(r"^(\d{1,2})\s*/\s*(\d{2,4})$", request.form.get("expiry", "").strip()); err = None
    if not (13 <= len(num) <= 19 and luhn(num)): err = "That card number is not valid."
    elif not m: err = "Enter the expiry as MM/YY."
    else:
        mm, yy = int(m.group(1)), int(m.group(2)); yy += 2000 if yy < 100 else 0
        if not 1 <= mm <= 12 or (yy, mm) < (date.today().year, date.today().month): err = "That card has expired or the date is invalid."
    if not err and len(cvv) not in (3, 4): err = "Enter the 3 or 4 digit security code."
    if not err and len(request.form.get("holder", "").strip()) < 2: err = "Enter the name on the card."
    if err: flash(err, "danger"); return redirect(url_for("checkout", ref=ref) + "#card")
    # DEMO GATEWAY: nothing is charged and only the last 4 digits are kept. Use Razorpay for real charges.
    ex("UPDATE bookings SET payment_status='paid', status='confirmed', payment_method=?, payment_id=? WHERE booking_ref=?",
       (f"{kind} card ****{num[-4:]}", "DEMO-" + secrets.token_hex(5).upper(), ref))
    flash("Payment received. Your booking is confirmed.", "success")
    return redirect(url_for("booking_view", ref=ref))


@app.route("/checkout/<ref>/upi", methods=["POST"])
@customer_required
def pay_upi(ref):
    b = my_booking(ref); utr = re.sub(r"\W", "", request.form.get("utr", ""))
    if b["payment_status"] != "unpaid": return redirect(url_for("booking_view", ref=ref))
    if not (8 <= len(utr) <= 24):
        flash("Enter the UPI reference / UTR number from your payment app (12 digits in most apps).", "danger")
        return redirect(url_for("checkout", ref=ref) + "#upi")
    if q("SELECT 1 FROM bookings WHERE payment_id=?", (utr,), one=True):
        flash("That reference number was already used.", "danger"); return redirect(url_for("checkout", ref=ref) + "#upi")
    ex("UPDATE bookings SET payment_status='submitted', payment_method='UPI', payment_id=? WHERE booking_ref=?", (utr, ref))
    flash("Reference received. Your booking is confirmed once the hotel verifies the payment.", "info")
    return redirect(url_for("booking_view", ref=ref))


@app.route("/checkout/<ref>/razorpay-order", methods=["POST"])
@customer_required
def rzp_order(ref):
    if not RAZORPAY_READY: abort(404)
    import razorpay
    b = my_booking(ref)
    c = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
    o = c.order.create({"amount": int(round(b["total"] * 100)), "currency": "INR", "receipt": ref})
    return jsonify(order_id=o["id"], amount=o["amount"])


@app.route("/checkout/<ref>/razorpay", methods=["POST"])
@customer_required
def pay_razorpay(ref):
    b = my_booking(ref)
    try:
        import razorpay
        c = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
        c.utility.verify_payment_signature({k: request.form[k] for k in ("razorpay_order_id", "razorpay_payment_id", "razorpay_signature")})
        p = c.payment.fetch(request.form["razorpay_payment_id"])
        if p.get("status") not in ("captured", "authorized") or int(p["amount"]) != int(round(b["total"] * 100)): raise ValueError
        ex("UPDATE bookings SET payment_status='paid',status='confirmed',payment_method=?,payment_id=? WHERE booking_ref=?",
           ("Razorpay " + p.get("method", ""), p["id"], ref))
        flash("Payment verified. Your booking is confirmed.", "success")
    except Exception:
        flash("We could not verify that payment.", "danger")
    return redirect(url_for("booking_view", ref=ref))


@app.route("/booking/<ref>")
@login_required
def booking_view(ref):
    b = my_booking(ref)
    return render_template("success.html", b=b, breakdown=json.loads(b["price_breakdown"] or "[]"))


@app.route("/my-bookings")
@customer_required
def my_bookings():
    rows = q("""SELECT b.*, h.name hotel_name, h.city, r.room_name FROM bookings b JOIN hotels h ON h.id=b.hotel_id
                JOIN rooms r ON r.id=b.room_id WHERE b.user_id=? ORDER BY b.id DESC""", (current_user()["id"],))
    return render_template("my_bookings.html", bookings=rows)


@app.route("/booking/<ref>/cancel", methods=["POST"])
@customer_required
def cancel_booking(ref):
    b = my_booking(ref)
    if b["status"] == "cancelled" or b["checkin"] <= date.today().isoformat():
        flash("This booking can no longer be cancelled.", "danger")
    else:
        ps = "refund_pending" if b["payment_status"] in ("paid", "submitted") else b["payment_status"]
        ex("UPDATE bookings SET status='cancelled', payment_status=? WHERE booking_ref=?", (ps, ref))
        flash("Booking cancelled." + (" The hotel will process your refund." if ps == "refund_pending" else ""), "success")
    return redirect(url_for("booking_view", ref=ref))


# ------------------------------------------------------------------ admin: dashboard
@app.route("/admin")
@admin_required
def admin_dashboard():
    one = lambda s: q(s, one=True)["n"]
    stats = dict(hotels=one("SELECT COUNT(*) n FROM hotels"), customers=one("SELECT COUNT(*) n FROM users WHERE role='customer'"),
                 bookings=one("SELECT COUNT(*) n FROM bookings"),
                 revenue=one("SELECT COALESCE(SUM(total),0) n FROM bookings WHERE payment_status='paid' AND status!='cancelled'"),
                 verify=one("SELECT COUNT(*) n FROM bookings WHERE payment_status='submitted' AND status!='cancelled'"))
    recent = q("""SELECT b.*, u.name customer, h.name hotel_name FROM bookings b JOIN users u ON u.id=b.user_id
                  JOIN hotels h ON h.id=b.hotel_id ORDER BY b.id DESC LIMIT 6""")
    return render_template("admin.html", stats=stats, bookings=recent)


# ------------------------------------------------------------------ admin: hotels / rooms
@app.route("/admin/hotels", methods=["GET", "POST"])
@admin_required
def admin_hotels():
    if request.method == "POST":
        f = request.form
        try:
            name, city = f["name"].strip(), f["city"].strip()
            stars = min(max(float(f.get("stars", 4)), 1), 5); qty = int(f.get("quantity", 10))
            assert name and city and qty > 0
        except Exception:
            flash("Hotel name, city and a valid number of rooms are required.", "danger"); return redirect(url_for("admin_hotels"))
        cap = int(f.get("capacity") or qty)
        hid = ex("""INSERT INTO hotels(name,city,state,address,description,image_url,stars,amenities,capacity,airport_km,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                 (name, city, f.get("state", "").strip() or STATE.get(city, "India"), f.get("address", "").strip(),
                  f.get("description", "").strip() or f"{stars:g}-star stay in {city}.",
                  f.get("image_url", "").strip() or "https://picsum.photos/seed/" + secrets.token_hex(3) + "/1200/800", stars,
                  f.get("amenities", "").strip(), cap, float(f["airport_km"]) if f.get("airport_km") else None,
                  datetime.utcnow().isoformat()))
        price = float(f["price"]) if f.get("price") else 0
        note = ""
        if price <= 0:   # no price typed: let the AI set it
            h = q("SELECT * FROM hotels WHERE id=?", (hid,), one=True)
            prof, known = P.profile_from_hotel(h)
            price = P.round_price(P.recommended_base(prof), 50); note = " Price set by the AI model" + ("" if known else " (city not in training data, so approximate)") + "."
        ex("INSERT INTO rooms(hotel_id,room_name,price,capacity,quantity) VALUES(?,?,?,?,?)",
           (hid, f.get("room_name", "").strip() or "Standard Room", price, int(f.get("room_capacity") or 2), qty))
        flash("Hotel added." + note, "success"); return redirect(url_for("admin_hotel_edit", hid=hid))
    search = request.args.get("q", "").strip(); page = request.args.get("page", 1, type=int)
    w, a = "1=1", []
    if search: w, a = "(h.name LIKE ? OR h.city LIKE ?)", [f"%{search}%"] * 2
    total = q(f"SELECT COUNT(*) n FROM hotels h WHERE {w}", a, one=True)["n"]
    page, pages, off = page_args(total, 25, page)
    rows = q(f"""SELECT h.*, (SELECT COUNT(*) FROM rooms WHERE hotel_id=h.id) rooms, (SELECT MIN(price) FROM rooms WHERE hotel_id=h.id) from_price
                 FROM hotels h WHERE {w} ORDER BY h.id DESC LIMIT 25 OFFSET {off}""", a)
    return render_template("admin_hotels.html", hotels=rows, total=total, page=page, pages=pages, q=search)


@app.route("/admin/hotels/<int:hid>")
@admin_required
def admin_hotel_edit(hid):
    h = q("SELECT * FROM hotels WHERE id=?", (hid,), one=True) or abort(404)
    return render_template("admin_hotel_edit.html", h=h, rooms=q("SELECT * FROM rooms WHERE hotel_id=? ORDER BY price", (hid,)))


@app.route("/admin/hotels/<int:hid>/update", methods=["POST"])
@admin_required
def admin_hotel_update(hid):
    f = request.form
    try:
        ex("UPDATE hotels SET name=?,city=?,state=?,address=?,description=?,image_url=?,stars=?,amenities=?,capacity=?,airport_km=? WHERE id=?",
           (f["name"].strip(), f["city"].strip(), f.get("state", "").strip(), f.get("address", ""), f.get("description", ""),
            f.get("image_url", ""), min(max(float(f.get("stars", 4)), 1), 5), f.get("amenities", ""), int(f.get("capacity") or 30),
            float(f["airport_km"]) if f.get("airport_km") else None, hid))
        flash("Hotel updated.", "success")
    except Exception:
        flash("Please check the hotel details.", "danger")
    return redirect(url_for("admin_hotel_edit", hid=hid))


@app.route("/admin/hotels/<int:hid>/toggle", methods=["POST"])
@admin_required
def admin_hotel_toggle(hid):
    ex("UPDATE hotels SET active=1-active WHERE id=?", (hid,))
    return redirect(request.referrer or url_for("admin_hotels"))


@app.route("/admin/hotels/<int:hid>/rooms", methods=["POST"])
@admin_required
def admin_room_add(hid):
    f = request.form
    try:
        ex("INSERT INTO rooms(hotel_id,room_name,price,capacity,quantity) VALUES(?,?,?,?,?)",
           (hid, f["room_name"].strip(), float(f["price"]), int(f["capacity"]), int(f["quantity"])))
        flash("Room type added.", "success")
    except Exception:
        flash("Please check the room details.", "danger")
    return redirect(url_for("admin_hotel_edit", hid=hid))


@app.route("/admin/rooms/<int:rid>/update", methods=["POST"])
@admin_required
def admin_room_update(rid):
    r = q("SELECT hotel_id FROM rooms WHERE id=?", (rid,), one=True) or abort(404)
    f = request.form
    try:
        ex("UPDATE rooms SET price=?,capacity=?,quantity=?,active=? WHERE id=?",
           (float(f["price"]), int(f["capacity"]), int(f["quantity"]), 1 if f.get("active") else 0, rid))
        flash("Room updated.", "success")
    except Exception:
        flash("Please check the room values.", "danger")
    return redirect(url_for("admin_hotel_edit", hid=r["hotel_id"]))


# ------------------------------------------------------------------ admin: offers / bookings / payment settings
@app.route("/admin/offers", methods=["GET", "POST"])
@admin_required
def admin_offers():
    if request.method == "POST":
        f = request.form
        try:
            pct = float(f["discount_percent"]); assert 0 < pct <= 90
            ex("INSERT INTO offers(code,title,description,discount_percent,valid_until) VALUES(?,?,?,?,?)",
               (re.sub(r"\W", "", f["code"]).upper(), f["title"].strip(), f.get("description", "").strip(), pct, f.get("valid_until") or None))
            flash("Offer created.", "success")
        except sqlite3.IntegrityError: flash("That offer code already exists.", "danger")
        except Exception: flash("Enter a code, a title and a discount between 1 and 90%.", "danger")
        return redirect(url_for("admin_offers"))
    return render_template("admin_offers.html", offers=q("SELECT * FROM offers ORDER BY id DESC"))


@app.route("/admin/offers/<int:oid>/<action>", methods=["POST"])
@admin_required
def admin_offer_action(oid, action):
    if action == "toggle": ex("UPDATE offers SET active=1-active WHERE id=?", (oid,))
    elif action == "delete": ex("DELETE FROM offers WHERE id=?", (oid,))
    return redirect(url_for("admin_offers"))


@app.route("/admin/bookings")
@admin_required
def admin_bookings():
    st = request.args.get("status", ""); page = request.args.get("page", 1, type=int)
    w, a = "1=1", []
    if st == "verify": w = "b.payment_status='submitted' AND b.status!='cancelled'"
    elif st: w, a = "b.status=?", [st]
    total = q(f"SELECT COUNT(*) n FROM bookings b WHERE {w}", a, one=True)["n"]
    page, pages, off = page_args(total, 25, page)
    rows = q(f"""SELECT b.*, u.name customer, u.email, h.name hotel_name, r.room_name FROM bookings b JOIN users u ON u.id=b.user_id
                 JOIN hotels h ON h.id=b.hotel_id JOIN rooms r ON r.id=b.room_id WHERE {w} ORDER BY b.id DESC LIMIT 25 OFFSET {off}""", a)
    return render_template("admin_bookings.html", bookings=rows, st=st, page=page, pages=pages)


@app.route("/admin/bookings/<ref>/<action>", methods=["POST"])
@admin_required
def booking_action(ref, action):
    b = q("SELECT * FROM bookings WHERE booking_ref=?", (ref,), one=True) or abort(404)
    if action == "approve_upi" and b["payment_status"] == "submitted":
        ex("UPDATE bookings SET payment_status='paid', status='confirmed' WHERE booking_ref=?", (ref,)); flash(f"{ref}: UPI payment approved, booking confirmed.", "success")
    elif action == "reject_upi" and b["payment_status"] == "submitted":
        ex("UPDATE bookings SET payment_status='unpaid', payment_id=NULL, payment_method=NULL WHERE booking_ref=?", (ref,)); flash(f"{ref}: UPI payment rejected. The customer can submit again.", "info")
    elif action == "cancel" and b["status"] != "cancelled":
        ps = "refund_pending" if b["payment_status"] in ("paid", "submitted") else b["payment_status"]
        ex("UPDATE bookings SET status='cancelled', payment_status=? WHERE booking_ref=?", (ps, ref)); flash(f"{ref} cancelled.", "info")
    elif action == "refunded" and b["payment_status"] == "refund_pending":
        ex("UPDATE bookings SET payment_status='refunded' WHERE booking_ref=?", (ref,)); flash(f"{ref} marked as refunded.", "success")
    else:
        flash("That action is not allowed for this booking.", "danger")
    return redirect(request.referrer or url_for("admin_bookings"))


@app.route("/admin/payments", methods=["GET", "POST"])
@admin_required
def admin_payments():
    if request.method == "POST":
        set_setting("upi_id", request.form.get("upi_id", "").strip())
        set_setting("upi_name", request.form.get("upi_name", "").strip() or "REZORA Hotels")
        if request.form.get("remove_qr"): set_setting("upi_qr", "")
        f = request.files.get("upi_qr")
        if f and f.filename:
            ext = os.path.splitext(f.filename)[1].lower()
            if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                flash("The QR image must be PNG, JPG or WEBP.", "danger"); return redirect(url_for("admin_payments"))
            f.save(UPLOADS / ("upi_qr" + ext)); set_setting("upi_qr", "upi_qr" + ext)
        flash("Payment settings saved.", "success"); return redirect(url_for("admin_payments"))
    return render_template("admin_payments.html", upi_id=setting("upi_id"), upi_name=setting("upi_name"), qr=setting("upi_qr"))


# ------------------------------------------------------------------ errors
@app.errorhandler(403)
def e403(_): return render_template("error.html", code=403, message="You do not have access to this page."), 403


@app.errorhandler(404)
def e404(_): return render_template("error.html", code=404, message="We could not find that page."), 404


@app.errorhandler(400)
def e400(e): return render_template("error.html", code=400, message=getattr(e, "description", "Bad request")), 400


init_db()
P.ensure_model()

if __name__ == "__main__":
    app.run(debug=False, port=5000)
