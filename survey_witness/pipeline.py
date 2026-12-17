"""
The Qualtrics witness pipeline, as functions: collect responses from the logging inbox,
build the canonical dataset, and sign it.

    collect     Read unread Qualtrics emails, check they really came from Qualtrics,
                open each one's single response report (SRR) link and save the answers
                to <data>/<survey_id>/<survey_id>_srr.jsonl.
    canonicalize  <survey_id>_srr.jsonl -> <survey_id>_canonical.jsonl, one row per response.
    sign        <survey_id>_canonical.jsonl -> <survey_id>_receipt.json.

Two callers use these:
  - generate_ui.py, when someone clicks Generate Files (refresh_dataset): collect that
    survey's unread emails, then sign again if anything changed since the last signing.
  - The collection timer on the server (`python pipeline.py collect`): collect for every
    survey every few minutes. A report link stops working after a while, so responses
    have to be saved soon after they arrive, not whenever someone next clicks.
The laptop scripts (gmail_ingestor.py, email_to_canonical_format.py,
sign_canonical_email.py, extract_and_sign.py) are thin wrappers over the same functions.

Where things live, so that on the server they can sit outside the git checkout:
  PROVENANCE_QUALTRICS_DATA   datasets (default: outputs/ next to this file)
  PROVENANCE_GMAIL_TOKEN      the saved Gmail login (default: token.json next to this file)
"""

import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr
from email.parser import BytesParser
from email.policy import default
from email.utils import parseaddr

import requests
from bs4 import BeautifulSoup

import pcc

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("PROVENANCE_QUALTRICS_DATA") or os.path.join(HERE, "outputs")
TOKEN_PATH = os.environ.get("PROVENANCE_GMAIL_TOKEN") or os.path.join(HERE, "token.json")
CREDENTIALS_PATH = os.path.join(HERE, "credentials.json")
SIGNING_KEY_PATH = os.path.join(HERE, pcc.SK_FILE)
# The one Gmail inbox everything runs through: Qualtrics responses arrive here and the
# download codes go out from it. Its login is the token at TOKEN_PATH.
INBOX_ADDRESS = os.environ.get("PROVENANCE_INBOX", "vouchforyourdata@gmail.com")
SENDER_NAME = "VOUCH - Data Provenance"
PUBLIC_KEY_PATH = os.path.join(HERE, pcc.PK_FILE)

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
SURVEY_ID_RE = re.compile(r"SV_[A-Za-z0-9]+")
# The Qualtrics account an email was sent from. Qualtrics puts it at the start of its own
# X-QUMID header (UR_<user id>-EMD_<email id>); nothing in a workflow can set it.
ACCOUNT_RE = re.compile(r"UR_[A-Za-z0-9]+")


class GmailLoginError(Exception):
    """The saved Gmail login is missing or has expired, and no browser is available
    to log in again (on the server)."""


def valid_survey_id(survey_id):
    return bool(survey_id) and SURVEY_ID_RE.fullmatch(survey_id) is not None


def survey_dir(survey_id):
    return os.path.join(DATA_DIR, survey_id)


def path_for(survey_id, suffix):
    """suffix is one of srr.jsonl, canonical.jsonl, receipt.json."""
    return os.path.join(survey_dir(survey_id), f"{survey_id}_{suffix}")


@contextmanager
def pipeline_lock():
    """One run at a time. The timer and a click both read the same inbox and write the
    same files, so the second one waits for the first to finish."""
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(os.path.join(DATA_DIR, ".pipeline.lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ── Gmail ─────────────────────────────────────────────────────────────────────
def get_service(interactive=True):
    """A Gmail API client. With interactive=False (the server) an expired login raises
    GmailLoginError instead of trying to open a browser, which would hang."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    import google.oauth2.credentials

    creds = None
    if os.path.exists(TOKEN_PATH):
        creds = google.oauth2.credentials.Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)
    if not creds or not creds.valid:
        refreshed = False
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                refreshed = True
            except RefreshError:
                if not interactive:
                    raise GmailLoginError(
                        "the saved Gmail login has expired. Log in again on a laptop and copy "
                        "the new token to the server.")
        if not refreshed:
            if not interactive:
                raise GmailLoginError(f"there is no saved Gmail login at {TOKEN_PATH}.")
            from google_auth_oauthlib.flow import InstalledAppFlow
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_PATH, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_PATH, "w") as f:
            f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


# What Gmail must have said about an email for it to count as sent by Qualtrics. Each
# pattern ends at the domain, so a lookalike such as qemailserver.com.example.net (whose
# owner could sign it themselves) does not match.
_DKIM_OK = re.compile(r"\bdkim=pass\b[^;]*\bheader\.(?:i=@|d=)(?:[a-z0-9-]+\.)*qemailserver\.com(?![a-z0-9.-])")
_DMARC_OK = re.compile(r"\bdmarc=pass\b[^;]*\bheader\.from=qemailserver\.com(?![a-z0-9.-])")


def is_authentic_qualtrics(eml):
    """True only if Gmail checked this email and found it signed by Qualtrics's own mail
    domain. Gmail adds its Authentication-Results header on top of any already in the
    email, so only the first one is Gmail's; anything below it could have been written by
    the sender and is ignored."""
    results = eml.get_all("Authentication-Results") or []
    ar = re.sub(r"\s+", " ", results[0]).lower() if results else ""
    if not ar.startswith("mx.google.com;"):
        return False
    if not (_DKIM_OK.search(ar) and _DMARC_OK.search(ar)):
        return False
    return parseaddr(eml.get("From", "") or "")[1].lower().endswith("@qemailserver.com")


def extract_plain_text(eml):
    body = eml.get_body(preferencelist=("plain",))
    return body.get_content() if body else ""


_REPORT_LINK = re.compile(
    r"https?://([A-Za-z0-9.-]+)/apps/single-response-reports/reports/([A-Za-z0-9_\-]+)")


def _is_qualtrics_host(host):
    host = host.lower()
    return host == "qualtrics.com" or host.endswith(".qualtrics.com")


def report_link(eml):
    """The response report link Qualtrics added to this email, as (url, None), or
    (None, reason) when there isn't exactly one trustworthy link. The email body is typed
    by whoever set up the workflow, so it could also hold links they pasted in:
      "none"     no report link at all
      "foreign"  a report link on a site other than qualtrics.com, which could serve a
                 made-up report
      "several"  more than one different report, such as responses copied in from
                 another survey
    Both the plain text and the HTML version of the email are checked."""
    texts = []
    for kind in ("plain", "html"):
        part = eml.get_body(preferencelist=(kind,))
        if part is not None:
            texts.append(part.get_content())
    links = {(h.lower(), tok) for t in texts for h, tok in _REPORT_LINK.findall(t)}
    if not links:
        return None, "none"
    if not all(_is_qualtrics_host(h) for h, _ in links):
        return None, "foreign"
    if len(links) > 1:
        return None, "several"
    host, token = links.pop()
    return f"https://{host}/apps/single-response-reports/reports/{token}", None


def extract_srr_url_from_text(text):
    """Kept for older callers. New code uses report_link(), which also checks the host."""
    m = _REPORT_LINK.search(text or "")
    return m.group(0) if m and _is_qualtrics_host(m.group(1)) else None


def fetch_srr_html(url):
    # Redirects are not followed: a report has to come from the qualtrics.com address
    # that was checked, not from wherever that address might send us.
    r = requests.get(url, timeout=20, allow_redirects=False)
    if 300 <= r.status_code < 400:
        raise requests.HTTPError(f"{r.status_code} redirect from a report link", response=r)
    r.raise_for_status()
    return r.text


def parse_srr_response_id(html):
    m = re.search(r"<title>\s*Response:\s*(R_[A-Za-z0-9]+)\s*</title>", html, re.IGNORECASE)
    return m.group(1) if m else ""


def parse_srr_answers(html):
    soup = BeautifulSoup(html, "html.parser")
    out = {}
    for qa in soup.select("div.question-answer[id^='QID']"):
        qid = qa.get("id")  # e.g. QID3
        a_el = qa.select_one(".answer")
        if not qid or not a_el:
            continue
        # text entry vs choice
        is_text = a_el.select_one("p") is not None
        key = f"{qid}_TEXT" if is_text else qid
        out[key] = re.sub(r"\s+", " ", a_el.get_text(" ", strip=True)).strip()
    return {k: out[k] for k in sorted(out.keys())}


def mark_as_read(service, msg_id):
    service.users().messages().modify(
        userId="me", id=msg_id, body={"removeLabelIds": ["UNREAD"]}).execute()


def fetch_email(service, msg_id):
    full = service.users().messages().get(userId="me", id=msg_id, format="raw").execute()
    raw = base64.urlsafe_b64decode(full["raw"].encode("utf-8"))
    return BytesParser(policy=default).parsebytes(raw)


def _unread_message_ids(service, query):
    """Every match, not just the first page of 50."""
    ids, page = [], None
    while True:
        res = service.users().messages().list(userId="me", q=query, maxResults=100,
                                              pageToken=page).execute()
        ids += [m["id"] for m in res.get("messages", [])]
        page = res.get("nextPageToken")
        if not page:
            return ids


def _collected_ids(survey_id):
    seen = set()
    p = path_for(survey_id, "srr.jsonl")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    seen.add(json.loads(line).get("response_id"))
    return seen


def collect(service, survey_id=None, log=print):
    """Save every unread Qualtrics response, for one survey or (survey_id=None) for all.
    Returns a summary dict. Each email is marked read once it has been dealt with, except
    when its report could not be fetched for a reason that may pass, so a later run
    retries it."""
    query = f'is:unread subject:"{survey_id}"' if survey_id else "is:unread from:qemailserver.com"
    ids = _unread_message_ids(service, query)
    log(f"Found {len(ids)} unread matching messages.")

    s = {"found": len(ids), "wrote": 0, "rejected": 0, "skipped": 0, "duplicates": 0,
         "no_survey_id": 0, "wrong_account": [], "bad_links": [], "expired": [], "unreachable": [],
         "wrote_by_survey": {}}
    seen = {}   # survey_id -> response ids already collected

    for mid in ids:
        eml = fetch_email(service, mid)
        date = eml.get("Date", "unknown date")

        if not is_authentic_qualtrics(eml):
            s["rejected"] += 1
            mark_as_read(service, mid)   # so it doesn't block future runs
            continue

        m = SURVEY_ID_RE.search(eml.get("Subject", "") or "")
        sid = m.group(0) if m else None
        if survey_id and sid != survey_id:
            continue                     # a search near-miss; leave it for its own survey
        if not sid:
            s["no_survey_id"] += 1
            mark_as_read(service, mid)
            continue

        # The subject is typed by whoever set up the workflow, so on its own it proves
        # nothing about which survey this is. Each survey is locked to the Qualtrics
        # account its first email came from, and emails from any other account claiming
        # that survey are refused. Otherwise anyone could add their own responses to
        # someone else's dataset, or list their own email to receive its download codes.
        account = email_account(eml)
        if not account_allowed(sid, account, eml):
            s["wrong_account"].append((sid, account or "no account", date))
            mark_as_read(service, mid)
            continue

        srr_url, link_problem = report_link(eml)
        if link_problem == "none":
            s["skipped"] += 1
            mark_as_read(service, mid)
            continue
        if link_problem:
            s["bad_links"].append((sid, link_problem, date))
            mark_as_read(service, mid)
            continue

        # The report link in a Qualtrics email stops working after a while (410 Gone).
        # That one is permanent, so the email is marked read and reported. Any other
        # failure may pass, so the email stays unread to be retried next run.
        try:
            html = fetch_srr_html(srr_url)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 410:
                s["expired"].append((sid, date))
                mark_as_read(service, mid)
            else:
                s["unreachable"].append((sid, f"{date} ({e})"))
            continue
        except requests.RequestException as e:
            s["unreachable"].append((sid, f"{date} ({e})"))
            continue

        response_id = parse_srr_response_id(html)
        answers = parse_srr_answers(html)
        if not response_id or not answers:
            s["skipped"] += 1
            mark_as_read(service, mid)
            continue

        # An email can come back as unread (marked unread in Gmail, say). Collecting it
        # again used to add the same response twice and sign it as a duplicate row.
        if sid not in seen:
            seen[sid] = _collected_ids(sid)
        if response_id in seen[sid]:
            s["duplicates"] += 1
            mark_as_read(service, mid)
            continue

        record = {
            "source": "qualtrics_email_srr",
            "received_at": datetime.now(timezone.utc).isoformat(),
            "srr_url": srr_url,
            "response_id": response_id,
            "answers": answers,
        }
        os.makedirs(survey_dir(sid), exist_ok=True)
        with open(path_for(sid, "srr.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
        seen[sid].add(response_id)
        s["wrote"] += 1
        s["wrote_by_survey"][sid] = s["wrote_by_survey"].get(sid, 0) + 1
        mark_as_read(service, mid)

    log(f"wrote: {s['wrote']} rejected: {s['rejected']} skipped: {s['skipped']} "
        f"already collected: {s['duplicates']} no survey id: {s['no_survey_id']} "
        f"wrong account: {len(s['wrong_account'])} refused links: {len(s['bad_links'])} "
        f"expired links: {len(s['expired'])} could not fetch: {len(s['unreachable'])}")
    if s["wrong_account"]:
        log(f"{len(s['wrong_account'])} email(s) were refused because they came from a different "
            f"Qualtrics account than the one that owns the survey in their subject:")
        for sid, acct, d in s["wrong_account"]:
            log(f"    {sid}  from {acct}  {d}")
    if s["bad_links"]:
        why = {"foreign": "a report link that isn't on qualtrics.com",
               "several": "more than one different report link"}
        log(f"{len(s['bad_links'])} email(s) were refused because of what their body held:")
        for sid, reason, d in s["bad_links"]:
            log(f"    {sid}  {why.get(reason, reason)}  {d}")
    if s["expired"]:
        log(f"{len(s['expired'])} response(s) could not be collected because their report links "
            f"have expired. Qualtrics only keeps these links working for a limited time, so "
            f"collect responses soon after they arrive. Emails received:")
        for sid, d in s["expired"]:
            log(f"    {sid}  {d}")
    if s["unreachable"]:
        log(f"{len(s['unreachable'])} response(s) could not be fetched this time. Their emails "
            f"were left unread, so running this again will retry them:")
        for sid, d in s["unreachable"]:
            log(f"    {sid}  {d}")
    return s


# ── Survey owners ─────────────────────────────────────────────────────────────
def email_account(eml):
    m = ACCOUNT_RE.search(eml.get("X-QUMID", "") or "")
    return m.group(0) if m else None


def email_reply_to(eml):
    return parseaddr(eml.get("Reply-To", "") or "")[1].strip().lower() or None


def load_owner(survey_id):
    try:
        with open(path_for(survey_id, "owner.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_owner(survey_id, owner):
    os.makedirs(survey_dir(survey_id), exist_ok=True)
    tmp = path_for(survey_id, "owner.json") + ".tmp"
    with open(tmp, "w") as f:
        json.dump(owner, f, indent=2)
    os.replace(tmp, path_for(survey_id, "owner.json"))


def account_allowed(survey_id, account, eml):
    """True if this email may add to survey_id. The first email seen for a survey makes
    its account the owner. Every accepted email also updates where download codes go, to
    its Reply-To, so only the owning account can change that."""
    if not account:
        return False
    owner = load_owner(survey_id)
    reply_to = email_reply_to(eml)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if owner is None:
        _save_owner(survey_id, {"account": account, "email": reply_to, "updated_at": now})
        return True
    if owner.get("account") != account:
        return False
    if reply_to and reply_to != owner.get("email"):
        owner.update(email=reply_to, updated_at=now)
        _save_owner(survey_id, owner)
    return True


def backfill_owners(service, log=print):
    """One-off, for surveys collected before owners were recorded. Reads the headers of
    every Qualtrics email still in the inbox, read or not, and gives each collected survey
    without an owner the account of its earliest email. Surveys whose emails came from
    more than one account are listed, since that means someone else used their Survey ID."""
    by_survey = {}   # sid -> [(internalDate, account, reply_to)]
    for mid in _unread_message_ids(service, "from:qemailserver.com"):
        md = service.users().messages().get(
            userId="me", id=mid, format="metadata",
            metadataHeaders=["Subject", "X-QUMID", "Reply-To"]).execute()
        h = {x["name"]: x["value"] for x in md["payload"]["headers"]}
        m = SURVEY_ID_RE.search(h.get("Subject", ""))
        if not m:
            continue
        acct = ACCOUNT_RE.search(h.get("X-QUMID", ""))
        by_survey.setdefault(m.group(0), []).append(
            (int(md.get("internalDate", 0)), acct.group(0) if acct else None,
             parseaddr(h.get("Reply-To", ""))[1].strip().lower() or None))

    for sid, emails in sorted(by_survey.items()):
        emails.sort()
        accounts = sorted({a for _, a, _ in emails if a})
        if len(accounts) > 1:
            log(f"WARNING {sid}: emails came from {len(accounts)} different accounts {accounts}. "
                f"The earliest one is treated as the owner.")
        if not os.path.isdir(survey_dir(sid)):
            continue                     # never collected, so it gets an owner when it is
        if load_owner(sid):
            log(f"{sid}: already has an owner, left alone")
            continue
        first = next(((a, r) for _, a, r in emails if a), None)
        if not first:
            log(f"{sid}: no email with a Qualtrics account, left without an owner")
            continue
        latest_email = next((r for _, a, r in reversed(emails) if a == first[0] and r), None)
        _save_owner(sid, {"account": first[0], "email": latest_email,
                          "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        log(f"{sid}: owner {first[0]}, codes go to {latest_email}")


# ── Download codes ────────────────────────────────────────────────────────────
# A code is emailed to the survey's owner and has to be entered before the dataset can be
# downloaded. Codes and the access they grant are kept as small files, because the site
# runs in more than one process. Only a salted hash of each code is stored.
CODE_TTL = 10 * 60
CODE_TRIES = 5
GRANT_TTL = 60 * 60
RESEND_GAP = 60
SENDS_PER_HOUR = 5


def _auth_dir():
    d = os.path.join(DATA_DIR, ".auth")
    os.makedirs(d, exist_ok=True)
    return d


@contextmanager
def _auth_lock():
    with open(os.path.join(_auth_dir(), ".lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, obj):
    with open(path + ".tmp", "w") as f:
        json.dump(obj, f)
    os.replace(path + ".tmp", path)


def _code_hash(salt, code):
    return hashlib.sha256((salt + code).encode()).hexdigest()


def mask_email(addr):
    local, _, domain = (addr or "").partition("@")
    return f"{local[:1]}•••@{domain}" if local and domain else "your email"


def _send_code_email(service, to, survey_id, code):
    msg = EmailMessage()
    msg["From"] = formataddr((SENDER_NAME, INBOX_ADDRESS))
    msg["To"] = to
    msg["Subject"] = f"Your download code for {survey_id}"
    msg.set_content(
        f"Your code to download the signed dataset for {survey_id} is {code}\n\n"
        f"It works for {CODE_TTL // 60} minutes. If you didn't ask for it, you can ignore "
        f"this email.\n")
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    service.users().messages().send(userId="me", body={"raw": raw}).execute()


def request_code(survey_id, interactive=False, log=lambda *a: None):
    """Collect this survey's waiting emails (so a brand-new survey gets its owner), then
    email a code to the owner. Returns (status, info):
      ("sent", masked address)   ("wait", seconds)   ("too_many", None)
      ("no_responses", None)     ("no_email", None)  ("unavailable", reason)"""
    service, inbox_error = None, None
    with pipeline_lock():
        try:
            service = get_service(interactive)
            collect(service, survey_id, log=log)
        except Exception as e:
            inbox_error = f"{type(e).__name__}: {e}"
    owner = load_owner(survey_id)
    if owner is None:
        if inbox_error:
            return "unavailable", inbox_error
        return "no_responses", None
    if not owner.get("email"):
        return "no_email", None
    if service is None:
        return "unavailable", inbox_error

    now = time.time()
    with _auth_lock():
        sends_path = os.path.join(_auth_dir(), f"sends_{survey_id}.json")
        sends = [t for t in _read_json(sends_path, []) if now - t < 3600]
        if len(sends) >= SENDS_PER_HOUR:     # checked first, since waiting a minute won't help
            return "too_many", None
        if sends and now - sends[-1] < RESEND_GAP:
            return "wait", int(RESEND_GAP - (now - sends[-1])) + 1
        code = f"{secrets.randbelow(10**6):06d}"
        salt = secrets.token_hex(16)
        try:
            _send_code_email(service, owner["email"], survey_id, code)
        except Exception as e:
            return "unavailable", f"sending failed ({type(e).__name__}: {e})"
        _write_json(os.path.join(_auth_dir(), f"code_{survey_id}.json"),
                    {"salt": salt, "hash": _code_hash(salt, code),
                     "expires": now + CODE_TTL, "tries_left": CODE_TRIES})
        _write_json(sends_path, sends + [now])
    return "sent", mask_email(owner["email"])


def check_code(survey_id, code):
    """Returns ("ok", grant), ("wrong", tries left), ("locked", None) or ("expired", None).
    A grant lets its holder download this survey's files for GRANT_TTL seconds."""
    code = re.sub(r"\s+", "", code or "")
    now = time.time()
    with _auth_lock():
        path = os.path.join(_auth_dir(), f"code_{survey_id}.json")
        rec = _read_json(path)
        if not rec or now > rec["expires"]:
            return "expired", None
        if rec["tries_left"] <= 0:
            return "locked", None
        if not hmac.compare_digest(_code_hash(rec["salt"], code), rec["hash"]):
            rec["tries_left"] -= 1
            _write_json(path, rec)
            return ("wrong", rec["tries_left"]) if rec["tries_left"] > 0 else ("locked", None)
        os.remove(path)
        grant = secrets.token_urlsafe(32)
        gdir = os.path.join(_auth_dir(), "grants")
        os.makedirs(gdir, exist_ok=True)
        for name in os.listdir(gdir):          # tidy up expired grants
            old = _read_json(os.path.join(gdir, name), {})
            if old.get("expires", 0) < now:
                try:
                    os.remove(os.path.join(gdir, name))
                except OSError:
                    pass
        _write_json(os.path.join(gdir, hashlib.sha256(grant.encode()).hexdigest()),
                    {"survey_id": survey_id, "expires": now + GRANT_TTL})
    return "ok", grant


def grant_ok(grant, survey_id):
    if not grant or not isinstance(grant, str):
        return False
    rec = _read_json(os.path.join(_auth_dir(), "grants",
                                  hashlib.sha256(grant.encode()).hexdigest()))
    return bool(rec) and rec.get("survey_id") == survey_id and time.time() < rec.get("expires", 0)


# ── Dataset and signature ─────────────────────────────────────────────────────
def _norm_text(s):
    s = "" if s is None else str(s)
    return re.sub(r"\s+", " ", s).strip()


def canonicalize(survey_id, log=print):
    """<sid>_srr.jsonl -> <sid>_canonical.jsonl, one row per response, sorted by id.
    Returns the number of rows."""
    out = []
    with open(path_for(survey_id, "srr.jsonl"), "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            rec = obj.get("record", obj)
            answers = {}
            for qid, blob in (rec.get("answers") or {}).items():
                if isinstance(blob, dict) and "answer_text" in blob:
                    answers[qid] = _norm_text(blob["answer_text"])
                else:
                    answers[qid] = _norm_text(blob)
            answers = {k: answers[k] for k in sorted(answers.keys())}
            out.append({"response_id": rec.get("response_id", ""), "answers": answers})

    # One row per response. A response collected twice must not be signed as two rows.
    unique = {}
    for rec in out:
        unique.setdefault(rec["response_id"], rec)
    if len(unique) < len(out):
        log(f"dropped {len(out) - len(unique)} duplicate row(s) for responses collected more than once")
    out = sorted(unique.values(), key=lambda x: x["response_id"])

    with open(path_for(survey_id, "canonical.jsonl"), "w", encoding="utf-8") as f:
        for rec in out:
            f.write(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")
    log(f"wrote {path_for(survey_id, 'canonical.jsonl')} count: {len(out)}")
    return len(out)


def _dataset_bytes(records):
    # Must match verify_data.py exactly, or nothing would verify.
    return "".join(json.dumps(r, sort_keys=True) + "\n" for r in records).encode()


def sign(survey_id, log=print):
    """<sid>_canonical.jsonl -> <sid>_receipt.json. Returns the number of rows signed."""
    sk = pcc.load_sk(SIGNING_KEY_PATH)
    with open(path_for(survey_id, "canonical.jsonl")) as f:
        records = [json.loads(l) for l in f if l.strip()]
    dh, ds = pcc.sign_data(sk, _dataset_bytes(records))
    receipt = {"dataset_hash": dh, "dataset_sig": ds, "row_count": len(records),
               "columns": sorted({k for r in records for k in r["answers"]})}
    with open(path_for(survey_id, "receipt.json"), "w") as f:
        json.dump(receipt, f, indent=2)
    log(f"wrote {path_for(survey_id, 'receipt.json')}")
    return len(records)


def _signed_with_current_key(receipt_path):
    """True when the receipt's signature checks out against today's public key. A dataset
    signed with an earlier key would fail verification, so it gets signed again."""
    try:
        with open(receipt_path) as f:
            receipt = json.load(f)
        return pcc.verify_hexhash(pcc.load_pk(PUBLIC_KEY_PATH), receipt["dataset_hash"],
                                  receipt["dataset_sig"])
    except Exception:
        return False


def _needs_signing(survey_id):
    """True when responses were saved after the last signing, it was never signed, or it
    was signed with a key we no longer use."""
    srr, rc = path_for(survey_id, "srr.jsonl"), path_for(survey_id, "receipt.json")
    if not os.path.exists(srr):
        return False
    if not os.path.exists(rc) or os.path.getmtime(srr) > os.path.getmtime(rc):
        return True
    return not _signed_with_current_key(rc)


def refresh_dataset(survey_id, interactive=False, log=lambda *a: None):
    """What Generate Files does: collect this survey's unread emails, then sign again if
    anything changed since the last signing.

    Returns (ready, summary, inbox_error). ready is True when a signed dataset exists.
    summary is collect()'s summary, or None if the inbox could not be checked, in which
    case inbox_error says why and whatever was collected before is still signed."""
    summary, inbox_error = None, None
    with pipeline_lock():
        try:
            summary = collect(get_service(interactive), survey_id, log=log)
        except GmailLoginError as e:
            inbox_error = str(e)
        except Exception as e:   # Gmail down, network, quota: still sign what we have
            inbox_error = f"the inbox could not be checked ({type(e).__name__}: {e})"
        if _needs_signing(survey_id):
            canonicalize(survey_id, log=log)
            sign(survey_id, log=log)
    ready = all(os.path.exists(path_for(survey_id, s)) for s in ("canonical.jsonl", "receipt.json"))
    return ready, summary, inbox_error


def collect_all(interactive=False):
    """What the timer runs: save every unread response for every survey."""
    with pipeline_lock():
        return collect(get_service(interactive))


if __name__ == "__main__":
    # The collection timer: python pipeline.py collect
    # Once, after owners were introduced: python pipeline.py backfill-owners
    if sys.argv[1:] == ["backfill-owners"]:
        with pipeline_lock():
            backfill_owners(get_service(interactive=False))
        sys.exit(0)
    if sys.argv[1:] != ["collect"]:
        sys.exit("usage: python pipeline.py collect | backfill-owners")
    print(f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] collecting into {DATA_DIR}")
    try:
        collect_all(interactive=False)
    except GmailLoginError as e:
        sys.exit(f"Could not collect, {e}")
