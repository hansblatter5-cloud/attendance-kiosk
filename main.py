"""Worker attendance (kiosk model). Run: uvicorn main:app --host 0.0.0.0 --port 8000"""
import base64, csv, hashlib, hmac, io, ipaddress, os, time
from collections import defaultdict, deque
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Literal, Optional
from zoneinfo import ZoneInfo

import jwt
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from psycopg import errors as pgerr
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

load_dotenv()

# ───────────────────────────── configuration ─────────────────────────────
KIOSK_SECRET = os.environ["KIOSK_SECRET"].encode()
JWT_SECRET = os.environ["JWT_SECRET"]
if len(KIOSK_SECRET) < 32 or len(JWT_SECRET) < 32:
    raise RuntimeError("KIOSK_SECRET and JWT_SECRET must be at least 32 characters (openssl rand -hex 32)")

TZ = ZoneInfo(os.getenv("APP_TZ", "Africa/Nairobi"))
WINDOW = 45                                                   # token TTL in seconds
EARLY_MIN = int(os.getenv("EARLY_CHECKIN_MINUTES", "60"))     # earliest check-in before shift start
MIN_SESSION = 300                                             # seconds before a check-out is accepted
WORKDAYS = [int(x) for x in os.getenv("WORKDAYS", "1,2,3,4,5").split(",")]   # ISO weekdays for reports
ALLOWED_NETS = [ipaddress.ip_network(c.strip()) for c in os.getenv("ALLOWED_CIDRS", "").split(",") if c.strip()]

pool = ConnectionPool(os.environ["DATABASE_URL"], min_size=1, max_size=10,
                      kwargs={"row_factory": dict_row}, open=True)
app = FastAPI(title="Attendance Kiosk")

# ───────────────────── rotating token (HMAC-SHA256, TOTP-style) ─────────────────────
def current_window(now: Optional[float] = None) -> int:
    return int((now if now is not None else time.time()) // WINDOW)

def _mac(label: str, window: int) -> bytes:
    return hmac.new(KIOSK_SECRET, f"{label}|{window}".encode(), hashlib.sha256).digest()

def qr_token(window: int) -> str:
    """24-char URL-safe token (144 bits of HMAC output) shown in the QR code."""
    return base64.urlsafe_b64encode(_mac("qr", window)[:18]).decode()

def pin_code(window: int) -> str:
    """6-digit PIN via HOTP-style dynamic truncation of a separate HMAC label."""
    d = _mac("pin", window)
    off = d[-1] & 0x0F
    return f"{(int.from_bytes(d[off:off + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06d}"

def verify_credential(cred: str, now: Optional[float] = None):
    """Accept the current window or the one before it. Returns (window, 'qr'|'pin') or None."""
    cred_b = cred.strip().encode()
    w = current_window(now)
    hit = None
    for cand in (w, w - 1):                       # constant-time compares, no early exit
        if hmac.compare_digest(cred_b, qr_token(cand).encode()):
            hit = hit or (cand, "qr")
        if hmac.compare_digest(cred_b, pin_code(cand).encode()):
            hit = hit or (cand, "pin")
    return hit

# ───────────────────────── auth, throttling, helpers ─────────────────────────
def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    return f"scrypt${salt.hex()}${hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1).hex()}"

def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
    except ValueError:
        return False
    return hmac.compare_digest(calc, digest)

bearer = HTTPBearer(auto_error=False)

def current_user(cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
    if not cred:
        raise HTTPException(401, "Not authenticated")
    try:
        p = jwt.decode(cred.credentials, JWT_SECRET, algorithms=["HS256"])
        return {"id": int(p["sub"]), "role": p["role"]}
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(401, "Invalid or expired session")

def require(*roles: str):
    def dep(u=Depends(current_user)):
        if u["role"] not in roles:
            raise HTTPException(403, "Forbidden")
        return u
    return dep

_fails: dict = defaultdict(deque)      # in-memory limiter: use Redis if you run several workers

def throttled(key: str, limit: int, period: int = 300) -> bool:
    q, now = _fails[key], time.time()
    while q and now - q[0] > period:
        q.popleft()
    return len(q) >= limit

def record_fail(key: str):
    _fails[key].append(time.time())

def assert_on_premises(request: Request):
    if not ALLOWED_NETS:
        return
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise HTTPException(403, "Cannot determine your network")
    if not any(ip in n for n in ALLOWED_NETS):
        raise HTTPException(403, "Check-in is only allowed from the office network")

def _iso(dt): return dt.astimezone(TZ).isoformat() if dt else None

def _snap(r):
    return None if not r else {"status": r["status"], "check_in_time": _iso(r["check_in_time"]),
                               "check_out_time": _iso(r["check_out_time"]),
                               "verification_method": r["verification_method"]}

# ─────────────────────────────── endpoints ───────────────────────────────
class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)

@app.post("/api/auth/login")
def login(body: LoginIn, request: Request):
    key = f"login:{request.client.host if request.client else '?'}"
    if throttled(key, 10):
        raise HTTPException(429, "Too many attempts. Try again later.")
    with pool.connection() as c:
        u = c.execute("SELECT id, name, role, password_hash FROM users WHERE lower(email)=lower(%s) AND is_active",
                      (body.email,)).fetchone()
    if not u or not check_password(body.password, u["password_hash"]):
        record_fail(key)
        raise HTTPException(401, "Wrong email or password")
    token = jwt.encode({"sub": str(u["id"]), "role": u["role"], "exp": int(time.time()) + 12 * 3600},
                       JWT_SECRET, algorithm="HS256")
    return {"token": token, "role": u["role"], "user_id": u["id"], "name": u["name"]}

@app.get("/api/kiosk/token")
def kiosk_token(response: Response, _=Depends(require("kiosk", "manager"))):
    """Only the kiosk (or a manager) can read the live code, so workers cannot fetch it remotely."""
    now = time.time()
    w = current_window(now)
    response.headers["Cache-Control"] = "no-store"
    return {"window": w, "token": qr_token(w), "pin": pin_code(w),
            "ttl": WINDOW, "expires_in": round(WINDOW - (now % WINDOW), 3)}

class CheckInIn(BaseModel):
    user_id: int
    token: str = Field(min_length=6, max_length=64)     # QR token or 6-digit PIN

@app.post("/api/attendance/check-in")
def check_in(body: CheckInIn, request: Request, user=Depends(require("worker"))):
    if body.user_id != user["id"]:
        raise HTTPException(403, "user_id does not match the signed-in account")
    assert_on_premises(request)
    key = f"ci:{user['id']}"
    if throttled(key, 5):
        raise HTTPException(429, "Too many wrong codes. Try again in a few minutes.")
    hit = verify_credential(body.token)
    if not hit:
        record_fail(key)
        raise HTTPException(400, "Invalid or expired code. Scan the screen again.")
    window, method = hit
    now = datetime.now(TZ)
    today = now.date()

    with pool.connection() as c:                        # one transaction; HTTPException => rollback
        u = c.execute("""SELECT s.id AS sid, s.start_time, s.end_time, s.late_grace_minutes
                         FROM users u JOIN shifts s ON s.id = u.shift_id
                         WHERE u.id = %s AND u.is_active""", (user["id"],)).fetchone()
        if not u:
            raise HTTPException(400, "No shift is assigned to your account")

        start = datetime.combine(today, u["start_time"], TZ)
        end = datetime.combine(today, u["end_time"], TZ)
        if now < start - timedelta(minutes=EARLY_MIN):
            raise HTTPException(409, f"Too early. Check-in opens {EARLY_MIN} minutes before your shift.")

        c.execute("DELETE FROM token_uses WHERE window_index < %s", (window - 5,))
        used = c.execute("""INSERT INTO token_uses (user_id, window_index) VALUES (%s, %s)
                            ON CONFLICT DO NOTHING RETURNING 1""", (user["id"], window)).fetchone()
        if not used:
            raise HTTPException(409, "This code was already used. Wait for the next one.")

        log = c.execute("""SELECT id, check_in_time, check_out_time, status FROM attendance_logs
                           WHERE user_id=%s AND shift_id=%s AND shift_date=%s FOR UPDATE""",
                        (user["id"], u["sid"], today)).fetchone()
        if log is None:
            if now > end:
                raise HTTPException(409, "Your shift has already ended. Ask a manager for a correction.")
            status = "late" if now > start + timedelta(minutes=u["late_grace_minutes"]) else "on_time"
            row = c.execute("""INSERT INTO attendance_logs
                                 (user_id, shift_id, shift_date, check_in_time, verification_method, status)
                               VALUES (%s,%s,%s,%s,%s,%s)
                               ON CONFLICT (user_id, shift_id, shift_date) DO NOTHING RETURNING id""",
                            (user["id"], u["sid"], today, now, method, status)).fetchone()
            if not row:
                raise HTTPException(409, "You are already checked in")
            action = "check_in"
        elif log["check_out_time"] is None:
            if (now - log["check_in_time"]).total_seconds() < MIN_SESSION:
                raise HTTPException(409, "You checked in a moment ago. Check out later.")
            c.execute("UPDATE attendance_logs SET check_out_time=%s WHERE id=%s", (now, log["id"]))
            action, status = "check_out", log["status"]
        else:
            raise HTTPException(409, "You have already completed this shift today")
    return {"action": action, "status": status, "method": method, "time": now.isoformat()}

STATE = {"on_time": "present", "late": "late"}

@app.get("/api/manager/dashboard")
def dashboard(department_id: Optional[int] = None, _=Depends(require("manager"))):
    now = datetime.now(TZ)
    today = now.date()
    with pool.connection() as c:
        rows = c.execute("""
            SELECT u.id AS user_id, u.name, d.name AS department, s.name AS shift, s.start_time,
                   s.late_grace_minutes, a.check_in_time, a.check_out_time, a.verification_method, a.status
            FROM users u
            JOIN shifts s ON s.id = u.shift_id
            LEFT JOIN departments d ON d.id = u.department_id
            LEFT JOIN attendance_logs a ON a.user_id = u.id AND a.shift_id = s.id AND a.shift_date = %s
            WHERE u.role = 'worker' AND u.is_active AND (%s::int IS NULL OR u.department_id = %s::int)
            ORDER BY u.name""", (today, department_id, department_id)).fetchall()
    groups = {"present": [], "late": [], "absent": [], "pending": []}
    for r in rows:
        due = datetime.combine(today, r["start_time"], TZ) + timedelta(minutes=r["late_grace_minutes"])
        state = STATE.get(r["status"]) or ("absent" if now > due else "pending")
        groups[state].append({"user_id": r["user_id"], "name": r["name"], "department": r["department"],
                              "shift": r["shift"], "state": state, "method": r["verification_method"],
                              "check_in_time": _iso(r["check_in_time"]), "check_out_time": _iso(r["check_out_time"])})
    counts = {k: len(v) for k, v in groups.items()}
    counts["total"] = len(rows)
    return {"date": today.isoformat(), "generated_at": now.isoformat(), "counts": counts, **groups}

@app.get("/api/manager/departments")
def departments(_=Depends(require("manager"))):
    with pool.connection() as c:
        return c.execute("SELECT id, name FROM departments ORDER BY name").fetchall()

class OverrideIn(BaseModel):
    user_id: int
    status: Literal["on_time", "late", "absent"]
    check_in_time: Optional[dtime] = None      # office-local HH:MM, today
    check_out_time: Optional[dtime] = None
    reason: str = Field(min_length=5, max_length=500)

@app.post("/api/manager/override")
def override(body: OverrideIn, mgr=Depends(require("manager"))):
    today = datetime.now(TZ).date()
    at = lambda t: datetime.combine(today, t, TZ) if t else None
    cin, cout = at(body.check_in_time), at(body.check_out_time)
    with pool.connection() as c:
        w = c.execute("""SELECT shift_id FROM users WHERE id=%s AND role='worker' AND is_active
                         AND shift_id IS NOT NULL""", (body.user_id,)).fetchone()
        if not w:
            raise HTTPException(404, "Worker not found or has no shift")
        log = c.execute("""SELECT * FROM attendance_logs WHERE user_id=%s AND shift_id=%s AND shift_date=%s
                           FOR UPDATE""", (body.user_id, w["shift_id"], today)).fetchone()
        try:
            if body.status == "absent":
                if not log:
                    raise HTTPException(400, "This worker has no attendance record today")
                c.execute("DELETE FROM attendance_logs WHERE id=%s", (log["id"],))
                new = None
            elif log:
                new = c.execute("""UPDATE attendance_logs SET status=%s, check_in_time=%s, check_out_time=%s,
                                   verification_method='manual' WHERE id=%s RETURNING *""",
                                (body.status, cin or log["check_in_time"], cout or log["check_out_time"],
                                 log["id"])).fetchone()
            else:
                if not cin:
                    raise HTTPException(400, "check_in_time is required to create a record")
                new = c.execute("""INSERT INTO attendance_logs (user_id, shift_id, shift_date, check_in_time,
                                     check_out_time, verification_method, status)
                                   VALUES (%s,%s,%s,%s,%s,'manual',%s) RETURNING *""",
                                (body.user_id, w["shift_id"], today, cin, cout, body.status)).fetchone()
        except pgerr.CheckViolation:
            raise HTTPException(400, "check_out_time must be after check_in_time")
        c.execute("""INSERT INTO audit_overrides (log_id, user_id, manager_id, shift_date, old_values, new_values, reason)
                     VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                  (new["id"] if new else None, body.user_id, mgr["id"], today,
                   Jsonb(_snap(log)), Jsonb(_snap(new)), body.reason))
    return {"ok": True, "record": _snap(new)}

def _csv_safe(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s       # block CSV formula injection

@app.get("/api/reports/export")
def export(start: date, end: date, department_id: Optional[int] = None, _=Depends(require("manager"))):
    end = min(end, datetime.now(TZ).date())
    if end < start or (end - start).days > 366:
        raise HTTPException(400, "Choose a valid range of up to 366 days that starts on or before today")
    with pool.connection() as c:
        rows = c.execute("""
            SELECT d::date AS day, u.id AS user_id, u.name, u.email, dep.name AS department, s.name AS shift,
                   a.check_in_time, a.check_out_time, a.verification_method, a.status,
                   EXISTS (SELECT 1 FROM audit_overrides o WHERE o.user_id = u.id AND o.shift_date = d::date) AS overridden
            FROM generate_series(%s::timestamp, %s::timestamp, interval '1 day') d
            CROSS JOIN users u
            JOIN shifts s ON s.id = u.shift_id
            LEFT JOIN departments dep ON dep.id = u.department_id
            LEFT JOIN attendance_logs a ON a.user_id = u.id AND a.shift_id = s.id AND a.shift_date = d::date
            WHERE u.role = 'worker' AND u.is_active
              AND EXTRACT(ISODOW FROM d)::int = ANY(%s)
              AND (%s::int IS NULL OR u.department_id = %s::int)
            ORDER BY d, u.name""", (start, end, WORKDAYS, department_id, department_id)).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "user_id", "name", "email", "department", "shift", "check_in", "check_out",
                "hours_worked", "method", "status", "manually_adjusted"])
    fmt = lambda dt: dt.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S") if dt else ""
    for r in rows:
        hrs = round((r["check_out_time"] - r["check_in_time"]).total_seconds() / 3600, 2) \
            if r["check_in_time"] and r["check_out_time"] else ""
        w.writerow([_csv_safe(x) for x in (r["day"], r["user_id"], r["name"], r["email"], r["department"],
                    r["shift"], fmt(r["check_in_time"]), fmt(r["check_out_time"]), hrs,
                    r["verification_method"] or "", r["status"] or "absent", "yes" if r["overridden"] else "no")])
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="attendance_{start}_{end}.csv"'})

app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/static/checkin.html")
