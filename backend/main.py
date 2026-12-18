"""Cinema - FastAPI backend: REST API + serves the built React frontend."""
import os, re, random, datetime, smtplib, threading, secrets, time, collections
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Dict, List, Optional

from . import db

app = FastAPI(title="Cinema API", version="2.2.0")
app.add_middleware(GZipMiddleware, minimum_size=1000)

@app.middleware("http")
async def cache_static(request: Request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if request.method == "GET" and (p.startswith("/assets/") or p.startswith("/img/")):
        resp.headers["Cache-Control"] = "public, max-age=86400" if p.startswith("/img/") else "public, max-age=604800, immutable"
    return resp

# ---------- rate limiting (per client IP, in-memory sliding window) ----------
# One deque of timestamps per address and per bucket. The lock is there because the
# server runs a few workers, and the cleanup keeps the dict from growing for ever.
_hits = collections.defaultdict(collections.deque)
_hits_lock = threading.Lock()

def client_ip(request: Request) -> str:
    """The caller's address as the proxy in front of the app saw it.

    The app runs behind one proxy (Vercel), which appends the real address to
    x-forwarded-for. Anything the caller typed into that header sits in front of it,
    so only the last entry is used and the header is never trusted further back.
    """
    fwd = request.headers.get("x-forwarded-for") or ""
    parts = [p.strip() for p in fwd.split(",") if p.strip()]
    if parts: return parts[-1]
    return request.client.host if request.client else "?"

def rate_limit(request: Request, bucket: str, max_hits: int, window: int):
    ip = client_ip(request)
    key = f"{bucket}:{ip}"
    now = time.monotonic()
    with _hits_lock:
        dq = _hits[key]
        while dq and now - dq[0] > window: dq.popleft()
        if len(dq) >= max_hits:
            raise HTTPException(429, "Too many requests. Wait a minute and try again.")
        dq.append(now)
        if len(_hits) > 5000:  # bound memory
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > window][:1000]:
                _hits.pop(k, None)

ROWS = ["A", "B", "C", "D", "E", "F"]
COLS = 10
PREMIUM_ROWS = {"E", "F"}
PRICE_STD, PRICE_PRE = 150, 280
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"[\d+\-\s]{8,20}")

@app.on_event("startup")
def startup():
    db.init_and_seed()

# ---------- alert email ----------
def _send_via_resend(subject, body, to):
    """Resend HTTP API (works from serverless hosts that block outbound SMTP)."""
    import json, urllib.request
    key = os.environ.get("RESEND_API_KEY")
    if not key:
        return False
    payload = json.dumps({
        "from": "Cinema Alerts <onboarding@resend.dev>",
        "to": [to],
        "subject": subject,
        "text": body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails", data=payload,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "cinema-app/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True
    except Exception as e:
        print("alert email resend failed:", e)
        return False

def _send_via_gmail(subject, body, to):
    sender = os.environ.get("GMAIL_USER")
    pw = os.environ.get("GMAIL_APP_PASSWORD")
    if not (sender and pw):
        return
    msg = ("From: %s\r\nTo: %s\r\nSubject: %s\r\n"
           "Content-Type: text/plain; charset=utf-8\r\n\r\n%s" % (sender, to, subject, body)).encode("utf-8")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as s:
            s.login(sender, pw)
            s.sendmail(sender, [to], msg)
    except Exception as e:
        print("alert email 465 failed:", e)
        try:
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
                s.starttls()
                s.login(sender, pw)
                s.sendmail(sender, [to], msg)
        except Exception as e2:
            print("alert email failed:", e2)

def send_alert(subject, body):
    """Fire-and-forget alert; Resend API first, Gmail SMTP fallback; silently off until configured."""
    to = os.environ.get("NOTIFY_EMAIL")
    if not to:
        return
    def _send():
        if not _send_via_resend(subject, body, to):
            _send_via_gmail(subject, body, to)
    if os.environ.get("VERCEL"):
        _send()  # serverless: threads die after the response, so send inline
    else:
        threading.Thread(target=_send, daemon=True).start()

# ---------- admin ----------
ADMIN_COOKIE = "cinema_admin"
ADMIN_STATUSES = ("received", "done", "cancelled")

def _get_setting(cur, key):
    cur.execute(db.q("SELECT value FROM settings WHERE key = %s"), (key,))
    r = cur.fetchone()
    return r[0] if r else None

def _set_setting(cur, key, value):
    cur.execute(db.q("INSERT INTO settings (key, value) VALUES (%s, %s) "
                     "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"), (key, value))

def admin_ok(request: Request):
    # The cookie is compared with the session value stored in the database, so signing
    # out on one device and rotating the token invalidates it everywhere.
    tok = request.cookies.get(ADMIN_COOKIE, "")
    if not tok: return False
    con = db.connect(); cur = con.cursor()
    saved = _get_setting(cur, "admin_session")
    con.close()
    return bool(saved) and secrets.compare_digest(saved, tok)

def _is_loopback(host: str) -> bool:
    """True when the request comes from this machine itself."""
    return host in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

def first_admin_allowed(request: Request, setup_token: str = "") -> bool:
    """May this request create the very first admin password?

    From the machine itself: yes, so a fresh clone works out of the box. From anywhere
    else: only with the deployment's ADMIN_SETUP_TOKEN.
    """
    host = request.client.host if request.client else ""
    if _is_loopback(host):
        return True
    expected = os.environ.get("ADMIN_SETUP_TOKEN", "")
    given = (setup_token or "").strip()
    return bool(expected) and secrets.compare_digest(expected.encode(), given.encode())

class AdminLoginIn(BaseModel):
    password: str = Field(min_length=6, max_length=100)
    setup_token: str = Field(default="", max_length=200)

@app.get("/api/admin/me")
def admin_me(request: Request):
    con = db.connect(); cur = con.cursor()
    has_pw = bool(_get_setting(cur, "admin_password_hash"))
    con.close()
    return {"logged_in": admin_ok(request), "password_set": has_pw}

@app.post("/api/admin/login")
def admin_login(inp: AdminLoginIn, response: Response, request: Request):
    rate_limit(request, "login", 10, 300)
    con = db.connect(); cur = con.cursor()
    saved = _get_setting(cur, "admin_password_hash")
    first_run = not saved
    if saved:
        if not db.verify_password(inp.password, saved):
            con.close()
            raise HTTPException(401, "wrong password")
    else:
        # Nobody becomes the admin just by being the first visitor from the internet. A
        # request from this machine (a clone run on a laptop for a demo) may create the
        # first password; anything else has to present the deployment's ADMIN_SETUP_TOKEN.
        if not first_admin_allowed(request, inp.setup_token):
            con.close()
            raise HTTPException(403, "This deployment has no admin yet. Set ADMIN_SETUP_TOKEN and enter it here to create the first admin.")
        _set_setting(cur, "admin_password_hash", db.hash_password(inp.password))
    token = secrets.token_urlsafe(32)
    _set_setting(cur, "admin_session", token)
    con.commit(); con.close()
    response.set_cookie(ADMIN_COOKIE, token, httponly=True, samesite="lax", secure=True, max_age=7*24*3600)
    return {"ok": True, "first_run": first_run}

@app.post("/api/admin/logout")
def admin_logout(request: Request, response: Response):
    con = db.connect(); cur = con.cursor()
    _set_setting(cur, "admin_session", "")
    con.commit(); con.close()
    response.delete_cookie(ADMIN_COOKIE)
    return {"ok": True}

class AdminPasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=100)
    new_password: str = Field(min_length=6, max_length=100)

@app.post("/api/admin/change-password")
def admin_change_password(inp: AdminPasswordIn, request: Request, response: Response):
    if not admin_ok(request): raise HTTPException(401, "not signed in")
    rate_limit(request, "change-password", 10, 300)
    con = db.connect(); cur = con.cursor()
    saved = _get_setting(cur, "admin_password_hash")
    if not saved or not db.verify_password(inp.current_password, saved):
        con.close()
        raise HTTPException(401, "current password is wrong")
    _set_setting(cur, "admin_password_hash", db.hash_password(inp.new_password))
    # Every session ends with the old password, including this one; the browser is asked
    # to sign in again rather than being left holding a cookie nobody can revoke.
    _set_setting(cur, "admin_session", "")
    con.commit(); con.close()
    response.delete_cookie(ADMIN_COOKIE)
    return {"ok": True}

@app.get("/api/admin/summary")
def admin_summary(request: Request):
    if not admin_ok(request): raise HTTPException(401, "not signed in")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("""SELECT b.ref, b.name, b.phone, b.total, b.status, b.created_at,
                            s.show_date, s.show_time, m.title
                        FROM bookings b JOIN showtimes s ON s.id = b.showtime_id
                        JOIN movies m ON m.id = s.movie_id ORDER BY b.id DESC LIMIT 200"""))
    bookings = db.rows(cur)
    for b in bookings:
        cur.execute(db.q("""SELECT bs.seat FROM booking_seats bs JOIN bookings b2 ON b2.id = bs.booking_id
                            WHERE b2.ref = %s ORDER BY bs.seat"""), (b["ref"],))
        b["seats"] = [x[0] for x in cur.fetchall()]
        cur.execute(db.q("""SELECT c.name, bc.qty FROM booking_combos bc JOIN combos c ON c.id = bc.combo_id
                            JOIN bookings b2 ON b2.id = bc.booking_id WHERE b2.ref = %s"""), (b["ref"],))
        b["combos"] = [{"name": n, "qty": qq} for n, qq in cur.fetchall()]
    cur.execute(db.q("SELECT ref, name, phone, booking_ref, total, status, created_at FROM orders ORDER BY id DESC LIMIT 200"))
    orders = db.rows(cur)
    for o in orders:
        cur.execute(db.q("""SELECT c.name, oi.qty FROM order_items oi JOIN combos c ON c.id = oi.combo_id
                            JOIN orders o2 ON o2.id = oi.order_id WHERE o2.ref = %s"""), (o["ref"],))
        o["items"] = [{"name": n, "qty": qq} for n, qq in cur.fetchall()]
    con.close()
    return {"bookings": bookings, "orders": orders}

class AdminStatusIn(BaseModel):
    kind: str
    ref: str
    status: str

@app.post("/api/admin/status")
def admin_status(inp: AdminStatusIn, request: Request):
    if not admin_ok(request): raise HTTPException(401, "not signed in")
    if inp.kind not in ("booking", "order"): raise HTTPException(400, "bad kind")
    if inp.status not in ADMIN_STATUSES: raise HTTPException(400, "bad status")
    tbl = "bookings" if inp.kind == "booking" else "orders"
    con = db.connect(); cur = con.cursor()
    if inp.kind == "booking" and inp.status != "cancelled":
        # Cancelling gives the seats back, so a cancelled booking can be put back to
        # received or done only while its seats are still free. If someone booked one
        # of them in the meantime, restoring this booking would hold the same seat twice.
        cur.execute(db.q("SELECT id, showtime_id, status FROM bookings WHERE ref = %s"), (inp.ref,))
        current = cur.fetchone()
        if current and current[2] == "cancelled":
            # Hold the showtime row a new booking also locks, so a booking cannot slip
            # in between this check and the status change.
            cur.execute(db.q("SELECT id FROM showtimes WHERE id = %s" + (" FOR UPDATE" if db.USE_PG else "")), (current[1],))
            cur.execute(db.q("""SELECT bs.seat FROM booking_seats bs
                                JOIN bookings b ON b.id = bs.booking_id
                                WHERE b.showtime_id = %s AND b.status <> 'cancelled' AND b.id <> %s
                                AND bs.seat IN (SELECT seat FROM booking_seats WHERE booking_id = %s)"""),
                        (current[1], current[0], current[0]))
            resold = sorted({r[0] for r in cur.fetchall()})
            if resold:
                con.close()
                raise HTTPException(409, f"Seat {', '.join(resold)} has been booked again since this booking was cancelled. Cancel the newer booking first, or leave this one cancelled.")
    cur.execute(db.q(f"UPDATE {tbl} SET status = %s WHERE ref = %s"), (inp.status, inp.ref))
    if cur.rowcount == 0:
        con.close(); raise HTTPException(404, "not found")
    con.commit(); con.close()
    return {"ok": True}

@app.delete("/api/admin/bookings/{ref}")
def admin_delete_booking(ref: str, request: Request):
    """Removes a booking and its seats. Admin only, and it is the only way to erase a
    test or duplicate row from the dashboard - cancelling keeps the record."""
    if not admin_ok(request): raise HTTPException(401, "not signed in")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT id FROM bookings WHERE ref = %s"), (ref,))
    row = cur.fetchone()
    if not row:
        con.close(); raise HTTPException(404, "not found")
    bid = row[0]
    cur.execute(db.q("DELETE FROM booking_seats WHERE booking_id = %s"), (bid,))
    cur.execute(db.q("DELETE FROM booking_combos WHERE booking_id = %s"), (bid,))
    cur.execute(db.q("DELETE FROM bookings WHERE id = %s"), (bid,))
    con.commit(); con.close()
    return {"ok": True, "deleted": ref}

@app.delete("/api/admin/orders/{ref}")
def admin_delete_order(ref: str, request: Request):
    """Removes a snack order and its lines. Admin only."""
    if not admin_ok(request): raise HTTPException(401, "not signed in")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT id FROM orders WHERE ref = %s"), (ref,))
    row = cur.fetchone()
    if not row:
        con.close(); raise HTTPException(404, "not found")
    oid = row[0]
    cur.execute(db.q("DELETE FROM order_items WHERE order_id = %s"), (oid,))
    cur.execute(db.q("DELETE FROM orders WHERE id = %s"), (oid,))
    con.commit(); con.close()
    return {"ok": True, "deleted": ref}

@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, request: Request):
    """Removes a customer account (test and spam cleanup). Their bookings and orders are
    kept for the books and detached from the person."""
    if not admin_ok(request): raise HTTPException(401, "not signed in")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT id FROM users WHERE id = %s"), (user_id,))
    if not cur.fetchone():
        con.close(); raise HTTPException(404, "not found")
    cur.execute(db.q("UPDATE bookings SET user_id = NULL WHERE user_id = %s"), (user_id,))
    cur.execute(db.q("DELETE FROM sessions WHERE user_id = %s"), (user_id,))
    cur.execute(db.q("DELETE FROM users WHERE id = %s"), (user_id,))
    con.commit(); con.close()
    return {"ok": True, "deleted": user_id}

# ---------- helpers ----------
def current_user(request: Request):
    con = db.connect(); cur = con.cursor()
    u = db.user_for_token(cur, request.cookies.get("cinema_session"))
    con.close()
    return u

def combo_prices(cur, ids):
    if not ids: return {}
    marks = ",".join(["%s"] * len(ids)) if db.USE_PG else ",".join(["?"] * len(ids))
    cur.execute(f"SELECT id, price FROM combos WHERE id IN ({marks})", ids)
    return {r[0]: r[1] for r in cur.fetchall()}

def make_ref(cur, prefix):
    for _ in range(20):
        cand = prefix + "-" + "".join(random.choices("0123456789", k=6))
        cur.execute(db.q("SELECT 1 FROM {} WHERE ref = %s".format("bookings" if prefix=="CIN" else "orders")), (cand,))
        if not cur.fetchone(): return cand
    raise HTTPException(500, "could not allocate reference")

# ---------- catalog ----------
@app.get("/api/health")
def health():
    return {"status": "ok", "db": "postgresql" if db.USE_PG else "sqlite"}

@app.get("/api/movies")
def movies(category: Optional[str] = None):
    con = db.connect(); cur = con.cursor()
    if category:
        cur.execute(db.q("SELECT slug, title, category, genre, duration, rating, score, description, poster FROM movies WHERE category = %s ORDER BY title"), (category,))
    else:
        cur.execute("SELECT slug, title, category, genre, duration, rating, score, description, poster FROM movies ORDER BY category, title")
    out = db.rows(cur); con.close()
    return out

@app.get("/api/genres")
def genres():
    con = db.connect(); cur = con.cursor()
    cur.execute("SELECT category, COUNT(*) FROM movies GROUP BY category ORDER BY category")
    out = [{"category": r[0], "count": r[1]} for r in cur.fetchall()]
    con.close()
    return out

@app.get("/api/combos")
def combos():
    con = db.connect(); cur = con.cursor()
    cur.execute("SELECT id, name, description, price FROM combos ORDER BY id")
    out = db.rows(cur); con.close()
    return out

@app.get("/api/showtimes")
def showtimes(movie: str, date: str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(400, "bad date")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("""SELECT s.id, s.show_time FROM showtimes s JOIN movies m ON m.id = s.movie_id
                        WHERE m.slug = %s AND s.show_date = %s ORDER BY s.show_time"""), (movie, date))
    sts = db.rows(cur); con.close()
    now = datetime.datetime.now(db.CAIRO)
    today, now_min = now.date().isoformat(), now.hour * 60 + now.minute
    for s in sts:
        h, m = map(int, s["show_time"].split(":"))
        s["available"] = not (date == today and h * 60 + m <= now_min)
    return sts

@app.get("/api/seats")
def seats(showtime_id: int):
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT id FROM showtimes WHERE id = %s"), (showtime_id,))
    if not cur.fetchone():
        con.close(); raise HTTPException(404, "showtime not found")
    # A cancelled booking no longer holds its seats, so only live bookings count.
    cur.execute(db.q("""SELECT bs.seat FROM booking_seats bs
                        JOIN bookings b ON b.id = bs.booking_id
                        WHERE b.showtime_id = %s AND b.status <> 'cancelled'"""), (showtime_id,))
    taken = [r["seat"] for r in db.rows(cur)]
    con.close()
    return {"rows": ROWS, "cols": COLS, "premium_rows": sorted(PREMIUM_ROWS),
            "prices": {"standard": PRICE_STD, "recliner": PRICE_PRE}, "taken": taken}

# ---------- auth ----------
class SignupIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    email: str = Field(max_length=120)
    phone: str = ""
    password: str = Field(min_length=6, max_length=100)

class LoginIn(BaseModel):
    email: str
    password: str

def set_session_cookie(response: Response, token: str):
    response.set_cookie("cinema_session", token, max_age=30*24*3600,
                        httponly=True, samesite="lax", secure=True)

@app.post("/api/auth/signup", status_code=201)
def signup(inp: SignupIn, response: Response):
    email = inp.email.strip().lower()
    if not EMAIL_RE.fullmatch(email): raise HTTPException(400, "Please enter a valid email address.")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT 1 FROM users WHERE email = %s"), (email,))
    if cur.fetchone():
        con.close(); raise HTTPException(409, "This email already has an account. Try logging in.")
    now = datetime.datetime.now(db.CAIRO).isoformat(timespec="seconds")
    cur.execute(db.q("INSERT INTO users (name, email, phone, password_hash, created_at) VALUES (%s,%s,%s,%s,%s)"),
                (inp.name.strip(), email, inp.phone.strip(), db.hash_password(inp.password), now))
    cur.execute(db.q("SELECT id FROM users WHERE email = %s"), (email,))
    uid = cur.fetchone()[0]
    token = db.new_session(cur, uid)
    con.commit(); con.close()
    set_session_cookie(response, token)
    return {"user": {"id": uid, "name": inp.name.strip(), "email": email, "phone": inp.phone.strip()}}

@app.post("/api/auth/login")
def login(inp: LoginIn, response: Response, request: Request):
    rate_limit(request, "login", 10, 300)
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT id, name, email, phone, password_hash FROM users WHERE email = %s"), (inp.email.strip().lower(),))
    r = cur.fetchone()
    if not r or not db.verify_password(inp.password, r[4]):
        con.close(); raise HTTPException(401, "Wrong email or password.")
    token = db.new_session(cur, r[0])
    con.commit(); con.close()
    set_session_cookie(response, token)
    return {"user": {"id": r[0], "name": r[1], "email": r[2], "phone": r[3]}}

@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get("cinema_session")
    if token:
        con = db.connect(); cur = con.cursor()
        cur.execute(db.q("DELETE FROM sessions WHERE token = %s"), (token,))
        con.commit(); con.close()
    response.delete_cookie("cinema_session")
    return {"ok": True}

@app.get("/api/auth/me")
def me(request: Request):
    u = current_user(request)
    if not u: raise HTTPException(401, "not signed in")
    return {"user": u}

# ---------- bookings ----------
class BookingIn(BaseModel):
    showtime_id: int
    seats: List[str] = Field(min_length=1, max_length=20)
    name: str = Field(min_length=2, max_length=60)
    phone: str = Field(min_length=8, max_length=20)
    combos: Dict[int, int] = {}

@app.post("/api/bookings", status_code=201)
def book(inp: BookingIn, request: Request):
    # Twenty booking attempts per address every five minutes, enough for one group.
    rate_limit(request, "book", 20, 300)
    # Clean the seat list first: upper case, no spaces, no duplicates, so "f3" and "F3"
    # cannot slip past the clash check as two different seats.
    seats = sorted({s.strip().upper() for s in inp.seats})
    for s in seats:
        if not re.fullmatch(r"[A-F]([1-9]|10)", s):
            raise HTTPException(400, f"bad seat {s}")
    if not PHONE_RE.fullmatch(inp.phone):
        raise HTTPException(400, "bad phone")
    user = current_user(request)
    con = db.connect(); cur = con.cursor()
    try:
        cur.execute(db.q("""SELECT s.id, s.show_date, s.show_time, m.title FROM showtimes s
                            JOIN movies m ON m.id = s.movie_id WHERE s.id = %s"""), (inp.showtime_id,))
        st = cur.fetchone()
        if not st: raise HTTPException(404, "showtime not found")
        st = dict(zip(["id", "show_date", "show_time", "title"], st))
        # Lock the showtime row for the rest of this transaction. Two people who tap
        # the same seat at the same moment queue here, so the second one reaches the
        # clash check below after the first one has committed its seat.
        cur.execute(db.q("SELECT id FROM showtimes WHERE id = %s" + (" FOR UPDATE" if db.USE_PG else "")),
                    (inp.showtime_id,))
        cur.execute(db.q("""SELECT bs.seat FROM booking_seats bs JOIN bookings b ON b.id = bs.booking_id
                            WHERE b.showtime_id = %s AND b.status <> 'cancelled'"""), (inp.showtime_id,))
        taken = {r[0] for r in cur.fetchall()}
        # Ask the database which seats are already sold, then compare with the request.
        # The unique index in db.py is the real guard; this check just gives a clear message.
        clash = taken & set(seats)
        if clash: raise HTTPException(409, "seats already booked: " + ", ".join(sorted(clash)))
        # The total is built here from the seat rows and the combo prices in the
        # database. Nothing the browser sends is used as a price.
        total = sum(PRICE_PRE if s[0] in PREMIUM_ROWS else PRICE_STD for s in seats)
        clean_combos = {int(k): int(v) for k, v in inp.combos.items() if int(v) > 0}
        prices = combo_prices(cur, list(clean_combos))
        for cid in clean_combos:
            if cid not in prices: raise HTTPException(400, "bad combo")
            total += prices[cid] * clean_combos[cid]
        ref = make_ref(cur, "CIN")
        now = datetime.datetime.now(db.CAIRO).isoformat(timespec="seconds")
        cur.execute(db.q("INSERT INTO bookings (ref, showtime_id, user_id, name, phone, total, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s)"),
                    (ref, inp.showtime_id, user["id"] if user else None, inp.name.strip(), inp.phone.strip(), total, now))
        cur.execute(db.q("SELECT id FROM bookings WHERE ref = %s"), (ref,))
        bid = cur.fetchone()[0]
        for s in seats:
            cur.execute(db.q("INSERT INTO booking_seats (booking_id, seat) VALUES (%s,%s)"), (bid, s))
        for cid, qty in clean_combos.items():
            cur.execute(db.q("INSERT INTO booking_combos (booking_id, combo_id, qty) VALUES (%s,%s,%s)"), (bid, cid, qty))
        con.commit()
        # The email is prepared after the commit, so a failed email can never cancel a
        # booking that the customer already sees on screen.
        try:
            combo_lines = []
            if clean_combos:
                marks = ",".join(["%s"] * len(clean_combos)) if db.USE_PG else ",".join(["?"] * len(clean_combos))
                cur.execute(f"SELECT id, name FROM combos WHERE id IN ({marks})", list(clean_combos))
                for cid, cname in cur.fetchall():
                    combo_lines.append(f"{cname} x{clean_combos[cid]}")
            send_alert(f"New booking {ref} - Cinema",
                       f"New ticket booking on Cinema\n\nReference: {ref}\nName: {inp.name.strip()}\nPhone: {inp.phone.strip()}\n"
                       f"Movie: {st['title']}\nDate: {st['show_date']} {st['show_time']}\nSeats: {', '.join(seats)}\n"
                       + (f"Snacks: {', '.join(combo_lines)}\n" if combo_lines else "")
                       + f"Total: {total} EGP")
        except Exception as e:
            print("alert prep failed:", e)
        return {"ref": ref, "movie": st["title"], "date": st["show_date"], "time": st["show_time"],
                "seats": seats, "name": inp.name.strip(), "total": total}
    except HTTPException:
        con.rollback(); raise
    except Exception:
        con.rollback(); raise HTTPException(500, "booking failed")
    finally:
        con.close()

def _digits(s):
    return re.sub(r"\D", "", s or "")

@app.get("/api/bookings/{ref}")
def get_booking(ref: str, request: Request, phone: str = ""):
    """Look a ticket up with its reference and the phone number it was booked with.

    A six digit reference on its own is guessable, so it is never enough: the phone
    the booking was made with has to match, and lookups are rate limited per address.
    """
    rate_limit(request, "lookup", 20, 300)
    if not re.fullmatch(r"CIN-\d{6}", ref): raise HTTPException(400, "bad reference")
    given = _digits(phone)
    if len(given) < 8:
        raise HTTPException(403, "Enter the phone number the booking was made with.")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("""SELECT b.ref, b.name, b.phone, b.total, s.show_date, s.show_time, m.title
                        FROM bookings b JOIN showtimes s ON s.id = b.showtime_id
                        JOIN movies m ON m.id = s.movie_id WHERE b.ref = %s"""), (ref,))
    r = cur.fetchone()
    if not r or not secrets.compare_digest(_digits(r[2]), given):
        con.close(); raise HTTPException(404, "not found")
    out = {"ref": r[0], "name": r[1], "total": r[3], "date": r[4], "time": r[5], "movie": r[6]}
    cur.execute(db.q("""SELECT bs.seat FROM booking_seats bs JOIN bookings b ON b.id = bs.booking_id
                        WHERE b.ref = %s ORDER BY bs.seat"""), (ref,))
    out["seats"] = [x[0] for x in cur.fetchall()]
    con.close()
    return out

# ---------- snack orders ----------
class OrderIn(BaseModel):
    items: Dict[int, int]
    name: str = Field(min_length=2, max_length=60)
    phone: str = Field(min_length=8, max_length=20)
    booking_ref: str = ""

@app.post("/api/orders", status_code=201)
def order(inp: OrderIn, request: Request):
    rate_limit(request, "book", 20, 300)
    items = {int(k): int(v) for k, v in inp.items.items() if int(v) > 0}
    if not items: raise HTTPException(400, "Pick at least one item.")
    if not PHONE_RE.fullmatch(inp.phone): raise HTTPException(400, "bad phone")
    if inp.booking_ref and not re.fullmatch(r"CIN-\d{6}", inp.booking_ref.strip().upper()):
        raise HTTPException(400, "Booking code looks wrong (it looks like CIN-123456). Leave it empty if you have none.")
    user = current_user(request)
    con = db.connect(); cur = con.cursor()
    try:
        prices = combo_prices(cur, list(items))
        for cid in items:
            if cid not in prices: raise HTTPException(400, "bad item")
        total = sum(prices[cid] * qty for cid, qty in items.items())
        ref = make_ref(cur, "SNK")
        now = datetime.datetime.now(db.CAIRO).isoformat(timespec="seconds")
        cur.execute(db.q("INSERT INTO orders (ref, user_id, name, phone, booking_ref, total, status, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"),
                    (ref, user["id"] if user else None, inp.name.strip(), inp.phone.strip(),
                     inp.booking_ref.strip().upper(), total, "received", now))
        cur.execute(db.q("SELECT id FROM orders WHERE ref = %s"), (ref,))
        oid = cur.fetchone()[0]
        for cid, qty in items.items():
            cur.execute(db.q("INSERT INTO order_items (order_id, combo_id, qty) VALUES (%s,%s,%s)"), (oid, cid, qty))
        con.commit()
        try:
            marks = ",".join(["%s"] * len(items)) if db.USE_PG else ",".join(["?"] * len(items))
            cur.execute(f"SELECT id, name FROM combos WHERE id IN ({marks})", list(items))
            names = dict(cur.fetchall())
            lines = ", ".join(f"{names[cid]} x{qty}" for cid, qty in items.items())
            send_alert(f"New snack order {ref} - Cinema",
                       f"New snack order on Cinema\n\nReference: {ref}\nName: {inp.name.strip()}\nPhone: {inp.phone.strip()}\n"
                       + (f"For ticket: {inp.booking_ref.strip().upper()}\n" if inp.booking_ref else "")
                       + f"Items: {lines}\nTotal: {total} EGP")
        except Exception as e:
            print("alert prep failed:", e)
        return {"ref": ref, "total": total, "name": inp.name.strip(),
                "items": [{"combo_id": cid, "qty": qty} for cid, qty in items.items()]}
    except HTTPException:
        con.rollback(); raise
    except Exception:
        con.rollback(); raise HTTPException(500, "order failed")
    finally:
        con.close()

# ---------- account ----------
@app.get("/api/my/activity")
def my_activity(request: Request):
    user = current_user(request)
    if not user: raise HTTPException(401, "not signed in")
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("""SELECT b.ref, b.total, b.created_at, s.show_date, s.show_time, m.title
                        FROM bookings b JOIN showtimes s ON s.id = b.showtime_id
                        JOIN movies m ON m.id = s.movie_id
                        WHERE b.user_id = %s ORDER BY b.id DESC LIMIT 100"""), (user["id"],))
    bookings = db.rows(cur)
    for b in bookings:
        cur.execute(db.q("""SELECT bs.seat FROM booking_seats bs JOIN bookings b ON b.id = bs.booking_id
                            WHERE b.ref = %s ORDER BY bs.seat"""), (b["ref"],))
        b["seats"] = [x[0] for x in cur.fetchall()]
    cur.execute(db.q("SELECT ref, total, status, created_at FROM orders WHERE user_id = %s ORDER BY id DESC LIMIT 100"), (user["id"],))
    orders = db.rows(cur)
    con.close()
    return {"bookings": bookings, "orders": orders}

DIST = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "frontend", "dist"))
if os.path.isdir(DIST):
    app.mount("/", StaticFiles(directory=DIST, html=True), name="static")
