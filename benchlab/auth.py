"""Local user authentication: argon2id hashes, hashed server-side sessions, CSRF header."""
import hashlib
import ipaddress
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import HTTPException, Request

from . import config, db

ph = PasswordHasher()
COOKIE = "bl_session"
_fails = {}  # ip -> (count, window_start)


def hash_token(t):
    return hashlib.sha256(t.encode()).hexdigest()


def create_user(username, password, role="admin"):
    if len(password) < 12:
        raise ValueError("password must be at least 12 characters")
    return db.execute("INSERT INTO users(username,pw_hash,role,created) VALUES(?,?,?,?)",
                      (username, ph.hash(password), role, db.now()))


def set_password(username, password):
    if len(password) < 12:
        raise ValueError("password must be at least 12 characters")
    db.execute("UPDATE users SET pw_hash=? WHERE username=?", (ph.hash(password), username))


def check_rate(ip):
    c, t = _fails.get(ip, (0, time.time()))
    if time.time() - t > 300:
        c, t = 0, time.time()
    if c >= 8:
        raise HTTPException(429, "too many failed logins; try again in a few minutes")


def login(ip, username, password):
    check_rate(ip)
    u = db.one("SELECT * FROM users WHERE username=?", (username,))
    ok = False
    try:
        if u:
            ok = ph.verify(u["pw_hash"], password)
    except VerifyMismatchError:
        ok = False
    if not ok:
        c, t = _fails.get(ip, (0, time.time()))
        _fails[ip] = (c + 1, t)
        raise HTTPException(401, "invalid username or password")
    _fails.pop(ip, None)
    tok = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions(token_hash,user_id,created,expires) VALUES(?,?,?,?)",
               (hash_token(tok), u["id"], time.time(), time.time() + config.SESSION_HOURS * 3600))
    return tok, u


def user_from_request(request: Request):
    tok = request.cookies.get(COOKIE)
    if not tok:
        return None
    s = db.one("SELECT s.*, u.username, u.role FROM sessions s JOIN users u ON u.id=s.user_id WHERE token_hash=?", (hash_token(tok),))
    if not s or s["expires"] < time.time():
        return None
    return s


def require_user(request: Request):
    u = user_from_request(request)
    if not u:
        raise HTTPException(401, "authentication required")
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-requested-with") != "benchlab":
        raise HTTPException(403, "missing CSRF header")
    return u


def logout(token):
    db.execute("DELETE FROM sessions WHERE token_hash=?", (hash_token(token),))


def client_allowed(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in ipaddress.ip_network(n, strict=False) for n in config.ALLOWED_NETS)
