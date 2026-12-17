"""
Researcher accounts for the LLM Provenance Logger: a Researcher ID, a password the
researcher picks, and a recovery email.

    - A new ID is created with a recovery email. On the website (and plain `cli.py
      register`) the email is confirmed with a 6-digit code first. `cli.py register
      --no-verify` skips the code so an AI agent can make an ID on its own; that email is
      kept but marked unverified.
    - Signing in on the website gives a session token; the CLI sends the ID and password
      with every request instead.
    - A forgotten password is reset with a code sent to the recovery email.

Everything lives in small JSON files under <LOG_DIR>/.accounts/, written atomically.
Only a salted scrypt hash of each password is stored, and only a SHA-256 of each session
token and code. The rules for codes match the Qualtrics download codes in
survey_witness/pipeline.py.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MIN_PASSWORD = 8

CODE_TTL = 10 * 60
# Codes go out from the same Gmail inbox the Qualtrics collector reads (PROVENANCE_GMAIL_TOKEN
# is its login), under this sender name.
INBOX_ADDRESS = os.environ.get("PROVENANCE_INBOX", "vouchforyourdata@gmail.com")
SENDER_NAME = "VOUCH - Data Provenance"
CODE_TRIES = 5
RESEND_GAP = 60
SENDS_PER_HOUR = 5
SESSION_TTL = 30 * 24 * 3600
FAIL_WINDOW = 15 * 60          # this many wrong passwords in this window locks the ID
FAIL_LIMIT = 10
UNVERIFIED_PER_IP_HOUR = 20    # IDs created without a code, per address per hour
CHECK_CACHE_TTL = 5 * 60       # a CLI's password, once checked, is trusted this long

_lock = threading.Lock()
_check_cache = {}              # (rid, sha256(password)) -> expiry
_unverified_by_ip = {}         # ip -> [timestamps]


class AccountError(Exception):
    """A problem to show the person as it is. `status` is the HTTP status to use."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ── storage ───────────────────────────────────────────────────────────────────
def _root():
    d = os.path.join(os.environ.get("PROVENANCE_LOGS", "logs"), ".accounts")
    for sub in ("", "sessions", "codes", "sends"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    return d


def _read(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, obj):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _account_path(rid):
    return os.path.join(_root(), f"{rid}.json")


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _pw_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
                          n=2 ** 14, r=8, p=1, dklen=32).hex()


# ── checks ────────────────────────────────────────────────────────────────────
def valid_researcher_id(rid):
    return bool(rid) and ID_RE.fullmatch(rid) is not None


def require_valid_id(rid):
    if not valid_researcher_id(rid):
        raise AccountError("A Researcher ID can use letters, numbers, dots, dashes and "
                           "underscores, has to start with a letter or number, and can be up "
                           "to 64 characters long.")


def _require_password(password):
    if not password or len(password) < MIN_PASSWORD:
        raise AccountError(f"Passwords need at least {MIN_PASSWORD} characters.")


def _require_email(email):
    if not email or not EMAIL_RE.fullmatch(email):
        raise AccountError("That doesn't look like an email address.")


def account_exists(rid):
    return valid_researcher_id(rid) and os.path.exists(_account_path(rid))


def mask_email(addr):
    local, _, domain = (addr or "").partition("@")
    return f"{local[:1]}•••@{domain}" if local and domain else "your email"


# ── email ─────────────────────────────────────────────────────────────────────
def send_email(to, subject, body):
    """Send through the logging inbox's Gmail login (PROVENANCE_GMAIL_TOKEN), the same
    one the Qualtrics collector uses. The token file is only read here, never rewritten.
    With no token and PROVENANCE_DEV_CODES=1 (local runs, tests) the email goes to the
    server log instead."""
    token = os.environ.get("PROVENANCE_GMAIL_TOKEN", "")
    if not (token and os.path.exists(token)):
        if os.environ.get("PROVENANCE_DEV_CODES") == "1":
            print(f"[dev email] to={to} subject={subject!r}\n{body}", file=sys.stderr, flush=True)
            return
        raise AccountError("Emails can't be sent right now, so a code can't be sent. Try again "
                           "later.", status=503)
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_authorized_user_file(
        token, ["https://www.googleapis.com/auth/gmail.modify"])
    if not creds.valid:
        creds.refresh(Request())
    msg = EmailMessage()
    msg["From"] = formataddr((SENDER_NAME, INBOX_ADDRESS))
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    build("gmail", "v1", credentials=creds, cache_discovery=False) \
        .users().messages().send(userId="me", body={"raw": raw}).execute()


# ── codes ─────────────────────────────────────────────────────────────────────
def request_code(rid, purpose, email=None):
    """Email a 6-digit code. purpose "create" sends it to the email being registered for a
    new ID; "reset" sends it to an existing ID's recovery email. Returns the masked address."""
    require_valid_id(rid)
    with _lock:
        acct = _read(_account_path(rid))
        if purpose == "create":
            if acct:
                raise AccountError(f"{rid} already exists. Sign in instead, or reset its password "
                                   "if you've forgotten it.", status=409)
            _require_email(email)
            to = email.strip().lower()
        elif purpose == "reset":
            if not acct:
                raise AccountError(f"There's no Researcher ID called {rid}.", status=404)
            to = acct.get("email")
            if not to:
                raise AccountError(f"{rid} has no recovery email, so its password can't be reset.")
        else:
            raise AccountError("Unknown kind of code.")

        now = time.time()
        sends_path = os.path.join(_root(), "sends", f"{rid}.json")
        sends = [t for t in _read(sends_path, []) if now - t < 3600]
        if len(sends) >= SENDS_PER_HOUR:
            raise AccountError("Too many codes have been asked for this Researcher ID in the last "
                               "hour. Try again later.", status=429)
        if sends and now - sends[-1] < RESEND_GAP:
            wait = int(RESEND_GAP - (now - sends[-1])) + 1
            raise AccountError(f"A code was sent less than a minute ago, so check your email for "
                               f"it. You can ask for another one in {wait} seconds.", status=429)
        code = f"{secrets.randbelow(10 ** 6):06d}"
        salt = secrets.token_hex(16)
        action = "create the Researcher ID" if purpose == "create" else "reset the password for"
        send_email(to, f"Your code for {rid}",
                   f"Your code to {action} {rid} is {code}\n\n"
                   f"It works for {CODE_TTL // 60} minutes. If you didn't ask for it, you can "
                   f"ignore this email.\n")
        _write(os.path.join(_root(), "codes", f"{rid}.json"),
               {"salt": salt, "hash": _sha(salt + code), "expires": now + CODE_TTL,
                "tries_left": CODE_TRIES, "purpose": purpose, "email": to})
        _write(sends_path, sends + [now])
    return mask_email(to)


def _use_code(rid, purpose, code, email=None):
    """Check a code under the lock (caller holds it). Consumes it on success."""
    path = os.path.join(_root(), "codes", f"{rid}.json")
    rec = _read(path)
    if not rec or rec.get("purpose") != purpose or time.time() > rec["expires"]:
        raise AccountError("That code has expired or was already used. Ask for a new one.")
    if rec["tries_left"] <= 0:
        raise AccountError("That code has been tried too many times. Ask for a new one.")
    if email is not None and email.strip().lower() != rec.get("email"):
        raise AccountError("That code was sent to a different email address. Ask for a new one.")
    if not hmac.compare_digest(_sha(rec["salt"] + re.sub(r"\s+", "", code or "")), rec["hash"]):
        rec["tries_left"] -= 1
        _write(path, rec)
        if rec["tries_left"] <= 0:
            raise AccountError("That code has been tried too many times. Ask for a new one.")
        n = rec["tries_left"]
        raise AccountError(f"That code isn't right. You have {n} more {'try' if n == 1 else 'tries'}.")
    os.remove(path)


# ── creating, signing in, resetting ───────────────────────────────────────────
def create_account(rid, email, password, code=None, ip=""):
    """Create a new ID. With a code the email is marked verified; without one (cli.py
    register --no-verify, for agents) it's kept but unverified, and limited per address."""
    require_valid_id(rid)
    _require_email(email)
    _require_password(password)
    salt = secrets.token_hex(16)
    pw_hash = _pw_hash(password, salt)          # slow, so done before taking the lock
    now = time.time()
    with _lock:
        if os.path.exists(_account_path(rid)):
            raise AccountError(f"{rid} already exists. Sign in instead, or reset its password "
                               "if you've forgotten it.", status=409)
        if code:
            _use_code(rid, "create", code, email)
        else:
            recent = [t for t in _unverified_by_ip.get(ip, []) if now - t < 3600]
            if len(recent) >= UNVERIFIED_PER_IP_HOUR:
                raise AccountError("Too many Researcher IDs have been created from here in the last "
                                   "hour. Try again later.", status=429)
            _unverified_by_ip[ip] = recent + [now]
        _write(_account_path(rid), {
            "researcher_id": rid, "email": email.strip().lower(),
            "email_verified": bool(code), "pw_salt": salt, "pw_hash": pw_hash,
            "created_at": now, "failed": []})


def check_password(rid, password):
    """True if the password is right. Raises AccountError if the ID doesn't exist or is
    locked after too many wrong passwords."""
    if not valid_researcher_id(rid):
        return False
    key = (rid, _sha(password or ""))
    if _check_cache.get(key, 0) > time.time():
        return True
    acct = _read(_account_path(rid))
    if not acct:
        raise AccountError(f"There's no Researcher ID called {rid}. Create it first.", status=401)
    now = time.time()
    recent = [t for t in acct.get("failed", []) if now - t < FAIL_WINDOW]
    if len(recent) >= FAIL_LIMIT:
        mins = int((FAIL_WINDOW - (now - recent[0])) // 60) + 1
        raise AccountError(f"{rid} is locked for {mins} more minutes after too many wrong "
                           "passwords.", status=429)
    ok = hmac.compare_digest(_pw_hash(password or "", acct["pw_salt"]), acct["pw_hash"])
    with _lock:
        acct = _read(_account_path(rid)) or acct
        acct["failed"] = [] if ok else [t for t in acct.get("failed", []) if now - t < FAIL_WINDOW] + [now]
        _write(_account_path(rid), acct)
    if ok:
        _check_cache[key] = now + CHECK_CACHE_TTL
    return ok


def reset_password(rid, password, code):
    require_valid_id(rid)
    _require_password(password)
    salt = secrets.token_hex(16)
    pw_hash = _pw_hash(password, salt)
    with _lock:
        acct = _read(_account_path(rid))
        if not acct:
            raise AccountError(f"There's no Researcher ID called {rid}.", status=404)
        _use_code(rid, "reset", code)
        acct.update(pw_salt=salt, pw_hash=pw_hash, failed=[], email_verified=True)
        _write(_account_path(rid), acct)
        # The old password, and everywhere it was signed in, stop working.
        for k in [k for k in _check_cache if k[0] == rid]:
            _check_cache.pop(k, None)
        sdir = os.path.join(_root(), "sessions")
        for name in os.listdir(sdir):
            if (_read(os.path.join(sdir, name)) or {}).get("researcher_id") == rid:
                try:
                    os.remove(os.path.join(sdir, name))
                except OSError:
                    pass


# ── website sessions ──────────────────────────────────────────────────────────
def new_session(rid):
    token = secrets.token_urlsafe(32)
    _write(os.path.join(_root(), "sessions", _sha(token)),
           {"researcher_id": rid, "expires": time.time() + SESSION_TTL})
    return token


def session_researcher(token):
    if not token:
        return None
    rec = _read(os.path.join(_root(), "sessions", _sha(token)))
    if not rec or time.time() > rec.get("expires", 0):
        return None
    return rec.get("researcher_id") if account_exists(rec.get("researcher_id")) else None


def end_session(token):
    try:
        os.remove(os.path.join(_root(), "sessions", _sha(token or "")))
    except OSError:
        pass
