"""
LLM Provenance Logger — middleware between a researcher and the OpenRouter API.

Single-prompt mode (POST /api/query):
  1. Returns a request_id immediately so the frontend does not have to wait
  2. Runs the LLM call as an asyncio background task
  3. Records the raw prompt, output, model, metadata, and UTC timestamp. Any
     attached files are stored as {filename, file_hash} only (not their text).
  4. Computes a SHA-256 hash of (timestamp|model|prompt|output[|file_hashes])
  5. Signs the hash with an ML-DSA-87 private key (if keys/witness_sk.mldsa87 exists)
  6. Writes logs/{researcher_id}/{request_id}_record.json + {request_id}_receipt.json

Every request (single or batch) is identified by ONE short request_id, assigned at
submit time and used for status, lookup, and the flat, symmetric filenames above.

Batch mode (POST /api/batch-query):
  The researcher uploads a JSONL file (one request per line) plus any referenced
  files. Each line is run as its own real-time LLM call (OpenRouter has no native
  batch API), producing a per-item record. The whole batch is then bound by ONE
  signature: batch_hash = sha256(join of all per-item hashes), signed once. A batch
  writes the same two files as a single query — only the record's contents differ
  (a batch record has an `items` list).

The researcher receives the record + receipt, which they can publish. Anyone can
then verify authenticity with:
    python verify.py <request_id>_record.json <request_id>_receipt.json
"""

import asyncio
import base64
import collections
import errno
import gc
import hashlib
import io
import json
import mimetypes
import os
import random
import re
import shutil
import sys
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

import accounts
import merge as merge_mod
import pcc
import verify

LOG_DIR = os.environ.get("PROVENANCE_LOGS", "logs")   # a Render disk can be mounted here
os.makedirs(LOG_DIR, exist_ok=True)

# Overridable only so load tests can point the server at a local stand-in model.
OPENROUTER_URL = os.environ.get("OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions")
REQUEST_TIMEOUT = 120
STATE_SAVE_INTERVAL = float(os.environ.get("STATE_SAVE_INTERVAL", "5"))   # seconds between appends to a running batch's progress log

# A status check on a big batch sends the counts, the failures and this many of the most
# recent results, not every item: a 50,000-item batch was several MB per check, every few
# seconds, per open tab, and that alone slowed the server for everyone.
STATUS_ALL_ITEMS_UP_TO = 200     # batches this small still list every item
STATUS_RECENT_ITEMS = 50
STATUS_MAX_FAILED = 500
# Finished runs leave memory this long after they finish; they reload from disk on demand.
FINISHED_JOB_TTL = float(os.environ.get("FINISHED_JOB_TTL", "600"))
DISK_JOB_CACHE_SIZE = 16
# The attached files of a batch that was never signed are removed after this many days.
UNSIGNED_FILES_DAYS = float(os.environ.get("UNSIGNED_FILES_DAYS", "7"))
# Uploads are refused, with a plain message, when they would leave less free disk than
# this. A full disk breaks everything on the machine (sign-ins, other people's batches).
DISK_RESERVE_BYTES = int(float(os.environ.get("DISK_RESERVE_GB", "2")) * 1024 ** 3)

# PDFs are sent to the model NATIVELY (as a `file` content part). A model that
# supports native file input (Gemini, Claude, GPT — see input_modalities) reads
# the real document and we send NO plugin, so it goes through the model's own
# (large, ~tens-of-MB) file pipeline. A model WITHOUT native file support can't
# read a PDF, so OpenRouter must parse it for us — we pin the FREE "cloudflare-ai"
# engine (PDF→markdown) so those models never hit the paid "mistral-ocr" default.
# IMPORTANT: specifying ANY engine overrides native, so we attach the plugin
# ONLY for non-native models. (cloudflare-ai has a lower size ceiling than native,
# which is why forcing it on every model made large PDFs fail with "Failed to parse".)
PDF_PARSER_ENGINE = "cloudflare-ai"

# Batch tuning
BATCH_CONCURRENCY = int(os.environ.get("BATCH_CONCURRENCY", "5"))   # simultaneous in-flight calls; lower on small instances
# When the first this-many requests of a run all fail the same way and none succeeds, the
# rest would almost surely fail too (a wrong setting), so the run stops instead of
# spending the researcher's money on every remaining line.
EARLY_STOP_AFTER = int(os.environ.get("EARLY_STOP_AFTER", "20"))
MAX_ATTEMPTS = 3               # total attempts per item for transient failures
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
FATAL_STATUS = {401, 402, 403}  # bad key / no credits — almost certainly global

# In-memory job store: {request_id -> job_dict}. Live work (running batches, batches
# waiting to be signed or retried, singles in flight) stays here. A finished run is
# dropped FINISHED_JOB_TTL seconds after it finishes, since its record is on disk.
_jobs: dict = {}
# Finished runs reopened from disk, most recently used last, so "Check a Job" on an old
# run is fast without every run ever opened staying in memory for good.
_disk_jobs: "collections.OrderedDict[str, dict]" = collections.OrderedDict()


def _safe_dirname(name: str) -> str:
    """Filesystem-safe form of a batch name, for use inside a directory name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-")[:80]


def _request_dirname(batch_name, request_id: str) -> str:
    """The per-request folder name: <batch_name>_<request_id>, or just <request_id>
    when there is no batch name. The request_id is always the (unique) suffix."""
    safe = _safe_dirname(batch_name or "")
    return f"{safe}_{request_id}" if safe else request_id


def _request_id_taken(rid: str) -> bool:
    """True if rid is already an in-memory job or an on-disk request folder."""
    if rid in _jobs:
        return True
    if os.path.isdir(LOG_DIR):
        for researcher in os.scandir(LOG_DIR):
            if not researcher.is_dir():
                continue
            for sub in os.scandir(researcher.path):
                if sub.is_dir() and (sub.name == rid or sub.name.endswith(f"_{rid}")):
                    return True
    return False


def _new_request_id() -> str:
    """A fresh 12-hex request id, guaranteed not to collide with any live job or any
    request folder already on disk (so a request never overwrites another)."""
    while True:
        rid = uuid.uuid4().hex[:12]
        if not _request_id_taken(rid):
            return rid

# Load signing key once at startup. Without it the server still runs, but every
# receipt is UNSIGNED and will FAIL verification — so warn loudly instead of
# letting a fresh clone (witness_sk.mldsa87 is gitignored) mislead a new user.
_sk = None
try:
    _sk = pcc.load_sk("keys/witness_sk.mldsa87")
except Exception:
    pass
if _sk is None:
    _w = ("\n" + "!" * 78 + "\n"
          "WARNING: no signing key at keys/witness_sk.mldsa87.\n"
          "Receipts will be produced WITHOUT a signature and WILL FAIL verification.\n"
          "Fix: run  python key_generator.py  to create the keypair, then restart.\n"
          + "!" * 78 + "\n")
    print(_w, file=sys.stderr, flush=True)

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")


# ── Who is asking ─────────────────────────────────────────────────────────────
# Every /api/* endpoint except the account ones needs a signed-in researcher, and only
# ever sees that researcher's runs. The website sends the session token it got at sign-in
# (Authorization: Bearer ...). The CLI and AI agents send the Researcher ID and password
# with each request (Authorization: Basic ...), which is checked once and then trusted
# for a few minutes so polling stays cheap. See accounts.py.
def _account_error(e: "accounts.AccountError") -> HTTPException:
    return HTTPException(status_code=e.status, detail=str(e))


async def current_researcher(request: Request) -> str:
    scheme, _, cred = request.headers.get("authorization", "").partition(" ")
    scheme, cred = scheme.lower(), cred.strip()
    if scheme == "bearer" and cred:
        rid = await asyncio.to_thread(accounts.session_researcher, cred)
        if rid:
            return rid
        raise HTTPException(status_code=401, detail="Your sign-in has expired. Sign in again.")
    if scheme == "basic" and cred:
        try:
            rid, _, password = base64.b64decode(cred).decode("utf-8").partition(":")
        except Exception:
            raise HTTPException(status_code=401, detail="Couldn't read the Researcher ID and password.")
        try:
            ok = await asyncio.to_thread(accounts.check_password, rid, password)
        except accounts.AccountError as e:
            raise _account_error(e)
        if ok:
            return rid
        raise HTTPException(status_code=401, detail=f"That isn't the password for {rid}.")
    raise HTTPException(status_code=401, detail="Sign in with your Researcher ID and password first.")


def _same_researcher(claimed: str, rid: str) -> None:
    """Older clients still send a researcher_id. It has to be the signed-in one."""
    claimed = (claimed or "").strip()
    if claimed and claimed != rid:
        raise HTTPException(status_code=403,
                            detail=f"You're signed in as {rid}, but this asks for {claimed}.")


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")


class AccountCodeRequest(BaseModel):
    researcher_id: str
    purpose: str            # "create" or "reset"
    email: str = ""


class AccountCreateRequest(BaseModel):
    researcher_id: str
    email: str
    password: str
    code: str = ""          # empty = create without checking the email (cli.py register --no-verify)


class AccountResetRequest(BaseModel):
    researcher_id: str
    password: str
    code: str


class LoginRequest(BaseModel):
    researcher_id: str
    password: str


@app.get("/api/account/exists")
async def account_exists(researcher_id: str = ""):
    rid = researcher_id.strip()
    try:
        accounts.require_valid_id(rid)
    except accounts.AccountError as e:
        raise _account_error(e)
    return {"researcher_id": rid, "exists": accounts.account_exists(rid)}


@app.post("/api/account/code")
async def account_code(body: AccountCodeRequest):
    try:
        sent_to = await asyncio.to_thread(accounts.request_code, body.researcher_id.strip(),
                                          body.purpose, body.email)
    except accounts.AccountError as e:
        raise _account_error(e)
    return {"sent_to": sent_to}


@app.post("/api/account/create")
async def account_create(body: AccountCreateRequest, request: Request):
    rid = body.researcher_id.strip()
    try:
        await asyncio.to_thread(accounts.create_account, rid, body.email, body.password,
                                body.code.strip() or None, _client_ip(request))
    except accounts.AccountError as e:
        raise _account_error(e)
    return {"researcher_id": rid, "token": accounts.new_session(rid)}


@app.post("/api/account/reset")
async def account_reset(body: AccountResetRequest):
    rid = body.researcher_id.strip()
    try:
        await asyncio.to_thread(accounts.reset_password, rid, body.password, body.code)
    except accounts.AccountError as e:
        raise _account_error(e)
    return {"researcher_id": rid, "token": accounts.new_session(rid)}


@app.post("/api/login")
async def login(body: LoginRequest):
    rid = body.researcher_id.strip()
    try:
        ok = await asyncio.to_thread(accounts.check_password, rid, body.password)
    except accounts.AccountError as e:
        raise _account_error(e)
    if not ok:
        raise HTTPException(status_code=401, detail=f"That isn't the password for {rid}.")
    return {"researcher_id": rid, "token": accounts.new_session(rid)}


@app.post("/api/logout")
async def logout(request: Request):
    scheme, _, cred = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        accounts.end_session(cred.strip())
    return {"ok": True}


@app.get("/api/whoami")
async def whoami(rid: str = Depends(current_researcher)):
    return {"researcher_id": rid}


@app.get("/")
async def root():
    # no-cache makes the browser fetch the page again on every load. Without it a browser
    # may keep running the page it already has for hours after a deploy, so fixes to the
    # UI seem not to have landed.
    return FileResponse("static/index.html", headers={"Cache-Control": "no-cache"})


# ── Models ──────────────────────────────────────────────────────────────────
class FileAttachment(BaseModel):
    filename: str
    mime_type: str
    data_b64: str  # raw base64, no data-URL prefix


class QueryRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    api_key: str
    researcher_id: str = ""   # optional: the signed-in researcher is used, this must match it
    model: str
    model_params: dict = {}
    prompt: str
    files: list[FileAttachment] = []
    # Optional label for this query, the single-query counterpart of a batch name.
    # It names the log folder and can be used to look the job up later.
    query_name: str = ""
    # How PDFs are sent: "auto" (native -> free Cloudflare), "mistral" (paid OCR),
    # "text" (local pypdf), "cloudflare"/"native" to force one. Same set as a batch retry.
    pdf_mode: str = "auto"


class RetryRequest(BaseModel):
    # Optional body for POST /api/batch/{id}/retry. api_key is only needed for a batch
    # recovered from disk after a restart (its key was never persisted); it is used in
    # memory for the re-run and never written to disk.
    pdf_mode: str = "auto"
    api_key: str = ""


class ItemError(Exception):
    """A single LLM call failed. Carries enough info to classify and display it."""

    def __init__(self, http_status, message, retryable=False, fatal=False, retry_after=None):
        self.http_status = http_status      # int or None (network/our-side errors)
        self.message = message
        self.retryable = retryable          # transient → safe to retry
        self.fatal = fatal                  # global (auth/billing) → abort the batch
        self.retry_after = retry_after      # seconds, parsed from Retry-After header
        super().__init__(message)


# ── Helpers shared by single + batch ──────────────────────────────────────────
def _extract_pdf_text(data: bytes) -> str:
    """Local text-layer extraction — the fallback when native PDF upload fails."""
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(data))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    # pypdf can emit surrogate code points from malformed fonts; strip them so
    # JSON serialisation never hits a UnicodeEncodeError.
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _has_pdf(files: list[FileAttachment]) -> bool:
    return any(f.mime_type.lower() == "application/pdf" for f in files)


def _build_messages(prompt: str, files: list[FileAttachment],
                    force_text_pdf: bool = False) -> tuple[list, bool]:
    """
    Build the OpenRouter `messages` list. Returns (messages, sent_native_pdf).

    PDFs and images are sent as NATIVE content parts ("file" / "image_url") so
    the model reads the real document. A PDF is instead extracted to text locally
    only when force_text_pdf is set (the per-item fallback after the model/parser
    rejected the native PDF). Plain text files are inlined. sent_native_pdf tells
    the caller whether a PDF was sent natively (so it can decide on the plugin).
    """
    text_prefix = ""
    parts: list = []          # non-text content parts (images + pdf files)
    sent_native_pdf = False

    for f in files:
        mime = f.mime_type.lower()
        if mime.startswith("image/"):
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{f.mime_type};base64,{f.data_b64}"},
            })
        elif mime == "application/pdf":
            if force_text_pdf:
                text = _extract_pdf_text(base64.b64decode(f.data_b64))
                text_prefix += f"[File: {f.filename}]\n{text}\n\n"
            else:
                sent_native_pdf = True
                parts.append({
                    "type": "file",
                    "file": {
                        "filename": f.filename,
                        "file_data": f"data:application/pdf;base64,{f.data_b64}",
                    },
                })
        else:
            raw = base64.b64decode(f.data_b64)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
            text_prefix += f"[File: {f.filename}]\n{text}\n\n"

    full_prompt = text_prefix + prompt
    if parts:
        content: list = [{"type": "text", "text": full_prompt}] + parts
        messages = [{"role": "user", "content": content}]
    else:
        messages = [{"role": "user", "content": full_prompt}]

    return messages, sent_native_pdf


# How a PDF reaches the model. The researcher picks one of these up front:
#   "auto"       – send NO engine and let OpenRouter decide. Its documented order is
#                  the model's own reader first, then mistral-ocr if the model can't
#                  read files. This is OpenRouter's own default, so "auto" means the
#                  tool adds nothing of its own.
#   "native"     – force the model's own reader (biggest capacity, e.g. gpt-5.4-nano
#                  accepts 512 MB). Only works on models that read files natively.
#   "cloudflare" – force the FREE cloudflare-ai parser. Lower size ceiling than native.
#   "mistral"    – force the PAID mistral-ocr parser, $2 per 1000 pages. Best for
#                  scanned or image-heavy PDFs.
#   "text"       – don't send the file at all; inline local pypdf text extraction
#                  (free, but loses layout, figures and scanned pages).
# "auto" is deliberately absent from this map: no entry means no plugin is sent.
_PDF_ENGINE_FOR = {"native": "native", "cloudflare": "cloudflare-ai", "mistral": "mistral-ocr"}
PDF_MODES = ("auto", "native", "cloudflare", "mistral", "text")


def _build_request_body(model: str, model_params: dict, prompt: str,
                        files: list[FileAttachment], pdf_strategy: str = "auto") -> dict:
    messages, sent_native_pdf = _build_messages(prompt, files,
                                                force_text_pdf=(pdf_strategy == "text"))
    body: dict = {"model": model, "messages": messages}
    body.update({k: v for k, v in (model_params or {}).items() if v is not None})
    if sent_native_pdf and pdf_strategy in _PDF_ENGINE_FOR:
        # Specifying an engine routes the PDF through OpenRouter's parser. We do
        # this only for the cloudflare/mistral strategies; "native" sends no plugin
        # so the model's own (much higher-capacity) file pipeline is used instead.
        body["plugins"] = [{"id": "file-parser", "pdf": {"engine": _PDF_ENGINE_FOR[pdf_strategy]}}]
    return body


def _pdf_strategy(pdf_mode: str, files: list[FileAttachment]) -> str:
    """The single PDF method to use for one item.

    There is no automatic second attempt with a different method any more. The tool
    used to fall back from native to cloudflare on its own, which meant a request
    could be answered by a method the researcher never chose and the record never
    mentioned. Now the choice is made up front and honoured; if it fails, the failure
    is shown and they can pick a different method and retry.
    """
    if not _has_pdf(files):
        return "auto"                            # no PDF → the method is irrelevant
    return pdf_mode or "auto"


def _openrouter_headers(api_key: str) -> dict:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:8000",
        "X-Title": "LLM Provenance Logger",
    }


def _extract_error_message(resp: httpx.Response) -> str:
    """Pass through OpenRouter's error message; fall back to the raw body."""
    try:
        body = resp.json()
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return f"OpenRouter {resp.status_code}: {err['message']}"
        if isinstance(err, str):
            return f"OpenRouter {resp.status_code}: {err}"
    except Exception:
        pass
    return f"OpenRouter {resp.status_code}: {resp.text[:500]}"


def _fatal_message(status: int, message: str) -> str:
    """OpenRouter's own words for a key problem ("User not found") don't say what to do."""
    plain = {
        401: "OpenRouter didn't accept your API key. Check that you copied the whole key "
             "(it starts with sk-or-v1-) from https://openrouter.ai/keys.",
        402: "Your OpenRouter account is out of credit. Add credit at "
             "https://openrouter.ai/settings/credits, then use Retry failed.",
        403: "OpenRouter refused this API key. It may be disabled, or over its spending limit "
             "(see https://openrouter.ai/keys).",
    }.get(status)
    return f"{plain} ({message})" if plain else message


async def _refuse_bad_key(api_key: str) -> None:
    """Check the key once before a batch starts: OpenRouter's key endpoint is free, and a
    wrong key otherwise shows up only after the batch is running. Skipped if OpenRouter
    can't be reached (the run itself then reports what happens)."""
    if "openrouter.ai" not in OPENROUTER_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get("https://openrouter.ai/api/v1/key", headers=_openrouter_headers(api_key))
    except httpx.HTTPError:
        return
    if r.status_code in FATAL_STATUS:
        raise HTTPException(status_code=400, detail=_fatal_message(r.status_code, _extract_error_message(r)))


def _parse_retry_after(resp: httpx.Response):
    val = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


async def _post_openrouter(client: httpx.AsyncClient, api_key: str, body: dict) -> dict:
    """POST one chat-completion. Returns parsed JSON, or raises a classified ItemError."""
    try:
        resp = await client.post(OPENROUTER_URL, headers=_openrouter_headers(api_key), json=body)
    except httpx.RequestError as e:
        raise ItemError(None, f"Could not reach OpenRouter: {e}", retryable=True)

    if resp.status_code == 200:
        return resp.json()

    status = resp.status_code
    message = _extract_error_message(resp)
    if status in FATAL_STATUS:
        raise ItemError(status, _fatal_message(status, message), retryable=False, fatal=True)
    raise ItemError(status, message, retryable=(status in RETRYABLE_STATUS),
                    retry_after=_parse_retry_after(resp))


def _build_record(model: str, model_params: dict, prompt: str,
                  data: dict, files: list[FileAttachment],
                  pdf_mode: str = "auto") -> tuple[dict, str]:
    """
    Build a publishable record (no signature, no researcher_id) and return
    (record, output_text). Computes the per-item hash with the canonical format
    timestamp|model|prompt|output[|sorted file_hashes]. Raises ItemError if the
    response has no usable content.

    `prompt` is the *raw* user prompt — NOT the effective prompt with extracted
    file text prepended. Files are bound to the record by their SHA-256 content
    hash, so the (large) extracted text is never stored: a verifier reconstructs
    the hash from prompt + file hashes, and checks the actual files at Level 2.
    """
    choices = data.get("choices") or []
    if not choices:
        names = ", ".join(f.filename for f in files or [])
        raise ItemError(None, "The model returned no answer." + (
            f" It may not be able to read this kind of file ({names}); try a model that accepts "
            "it, or convert the file to PDF or text." if names else ""), retryable=False)
    choice = choices[0]
    output_text = (choice.get("message") or {}).get("content")
    finish_reason = choice.get("finish_reason", "")
    if not output_text and finish_reason == "length":
        # A thinking model spends its tokens reasoning before it writes anything, so a
        # small max_tokens runs out first and the answer is empty. Say so plainly.
        cap = (model_params or {}).get("max_tokens")
        raise ItemError(None, (
            f"The model used up max_tokens{f' ({cap})' if cap else ''} before writing any answer. "
            "Thinking models spend tokens on reasoning first. Raise max_tokens, or turn thinking "
            'off by adding {"reasoning": {"enabled": false}} to the model parameters.'), retryable=False)
    if output_text is None:
        raise ItemError(None, "The model returned an empty answer.", retryable=False)

    usage_raw = data.get("usage", {}) or {}
    usage = {
        "prompt_tokens": usage_raw.get("prompt_tokens"),
        "completion_tokens": usage_raw.get("completion_tokens"),
        "total_tokens": usage_raw.get("total_tokens"),
        "cost": usage_raw.get("cost"),
    }

    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    file_meta, file_hashes = [], []
    for f in files or []:
        fh = hashlib.sha256(base64.b64decode(f.data_b64)).hexdigest()
        file_hashes.append(fh)
        file_meta.append({"filename": f.filename, "file_hash": fh})

    # Only meaningful when a PDF was actually attached; otherwise the method used to
    # send PDFs had no bearing on this answer.
    recorded_pdf_mode = pdf_mode if _has_pdf(files or []) else None

    hash_hex = pcc.item_hash(timestamp, model, model_params or {}, prompt,
                             output_text, file_hashes, recorded_pdf_mode)
    record = {
        "hash_version": pcc.HASH_VERSION,
        "timestamp": timestamp,
        "model": model,
        "model_params": model_params or {},
        "pdf_mode": recorded_pdf_mode,
        "prompt": prompt,
        "output": output_text,
        "usage": usage,
        "finish_reason": finish_reason,
        "openrouter_id": data.get("id", ""),
        "hash": hash_hex,
    }
    if file_meta:
        record["files"] = file_meta
    return record, output_text


async def _process_one(client: httpx.AsyncClient, api_key: str, model: str,
                       model_params: dict, prompt: str,
                       files: list[FileAttachment], pdf_mode: str = "auto") -> tuple[dict, str]:
    """One logical item, sent with the PDF method the researcher chose.

    Only the raw `prompt` is stored and hashed; a file is bound by its content hash.
    Because of that the record looks the same whichever method ran, which is exactly
    why the method itself is recorded and signed alongside it.
    """
    strategy = _pdf_strategy(pdf_mode, files)
    body = _build_request_body(model, model_params, prompt, files, strategy)
    data = await _post_openrouter(client, api_key, body)
    return _build_record(model, model_params, prompt, data, files, strategy)


def _backoff_seconds(attempt: int, retry_after) -> float:
    if retry_after is not None:
        return min(retry_after, 30)
    return min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5)


async def _process_one_with_retry(client, api_key, model, model_params, prompt,
                                   files, pdf_mode="auto") -> tuple[dict, str]:
    """Wrap _process_one with bounded retry on transient errors."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return await _process_one(client, api_key, model, model_params,
                                      prompt, files, pdf_mode)
        except ItemError as e:
            if e.fatal or not e.retryable or attempt >= MAX_ATTEMPTS:
                raise
            await asyncio.sleep(_backoff_seconds(attempt, e.retry_after))


# ── Single-prompt mode ────────────────────────────────────────────────────────
async def _run_query_job(request_id: str, request: QueryRequest) -> None:
    """Background task: performs the LLM call and updates _jobs[request_id]."""
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            try:
                record, output_text = await _process_one(
                    client, request.api_key, request.model,
                    request.model_params, request.prompt, request.files,
                    pdf_mode=request.pdf_mode or "auto")
            except ItemError as e:
                _jobs[request_id]["status"] = "error"
                _jobs[request_id]["error"] = e.message
                _mark_finished(_jobs[request_id])
                return

        record = {"request_id": request_id, "researcher_id": request.researcher_id, **record}
        # Keep the researcher's label with the record, the way a batch keeps batch_name,
        # so the job can still be found by name after a restart.
        if _jobs[request_id].get("query_name"):
            record["query_name"] = _jobs[request_id]["query_name"]
        receipt: dict = {"request_id": request_id, "hash": record["hash"]}
        if _sk is not None:
            receipt["signature"] = pcc.sign_hexhash(_sk, record["hash"])

        # One folder per request: logs/<researcher_id>/<query_name>_<request_id>/, or just
        # <request_id> when the query has no name (which is what every older run used).
        req_dir = os.path.join(LOG_DIR, request.researcher_id,
                               _request_dirname(_jobs[request_id].get("query_name"), request_id))
        os.makedirs(req_dir, exist_ok=True)
        with open(os.path.join(req_dir, f"{request_id}_record.json"), "w") as fh:
            json.dump(record, fh, indent=2)
        with open(os.path.join(req_dir, f"{request_id}_receipt.json"), "w") as fh:
            json.dump(receipt, fh, indent=2)

        _jobs[request_id].update({
            "status": "done",
            "completed_at": record["timestamp"],
            "record": record,
            "receipt": receipt,
            "output": output_text,
        })
        _write_summary(req_dir, request_id, _summary_of(_jobs[request_id], record))
        _mark_finished(_jobs[request_id])

    except Exception as e:
        _jobs[request_id]["status"] = "error"
        _jobs[request_id]["error"] = str(e)
        _mark_finished(_jobs[request_id])


@app.post("/api/query")
async def query(request: QueryRequest, rid: str = Depends(current_researcher)):
    _same_researcher(request.researcher_id, rid)
    request.researcher_id = rid
    if not request.api_key.strip():
        raise HTTPException(status_code=400, detail="api_key is required and must be non-empty")
    if not request.model.strip():
        raise HTTPException(status_code=400, detail="model is required and must be non-empty")
    if not request.prompt.strip():
        raise HTTPException(status_code=400, detail="prompt is required and must be non-empty")
    if request.pdf_mode and request.pdf_mode not in PDF_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid pdf_mode '{request.pdf_mode}'")
    empty = [f.filename for f in request.files if not f.data_b64.strip()]
    if empty:
        raise HTTPException(status_code=400, detail=f"{', '.join(empty)} {'is' if len(empty) == 1 else 'are'} "
                                                    "empty (0 bytes), so there is nothing to send. Check the file.")
    query_name = " ".join(request.query_name.split())[:80]   # collapse whitespace, cap length
    _evict_finished()

    request_id = _new_request_id()
    _jobs[request_id] = {
        "request_id": request_id,
        "type": "single",
        "status": "pending",
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "researcher_id": request.researcher_id,
        "query_name": query_name or None,
        "model": request.model,
        "prompt_snippet": request.prompt[:80],
    }

    asyncio.create_task(_run_query_job(request_id, request))
    return {"request_id": request_id}


# ── Batch mode ────────────────────────────────────────────────────────────────
def _safe_filename(name: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._") or "item"
    return safe[:120]


def _decode_jsonl(data: bytes) -> str:
    """The JSONL as text. A byte-order mark (Excel adds one) is fine. Text that is not
    UTF-8 is refused rather than read with its accented letters replaced by '?', since
    the damaged prompts would then be signed as if they were the researcher's."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        line = data[:e.start].count(b"\n") + 1
        raise HTTPException(
            status_code=400,
            detail=f"The JSONL is not saved as UTF-8 (line {line} has a character in another "
                   f"encoding, which Excel and some Windows editors use). Save it as UTF-8 "
                   f"and submit again.")


def _parse_jsonl(text: str) -> list[dict]:
    """Parse JSONL; raise HTTPException(400) listing any unparseable line numbers."""
    items, errors = [], []
    for i, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            errors.append(f"line {i}: {e.msg}")
            continue
        if not isinstance(obj, dict):
            errors.append(f"line {i}: each line must be a JSON object")
            continue
        items.append(obj)
    if errors:
        raise HTTPException(status_code=400, detail="Invalid JSONL — " + "; ".join(errors))
    if not items:
        raise HTTPException(status_code=400, detail="JSONL file contains no requests")
    return items


def _shown_items(job: dict) -> tuple[list, bool]:
    """The items a status check lists, and whether that is fewer than all of them.
    Small batches list everything. A big one lists its failures (up to STATUS_MAX_FAILED)
    and its STATUS_RECENT_ITEMS most recently finished items: the full list was megabytes
    per check and nobody reads 50,000 rows; every answer is in the signed record."""
    status = job["items_status"]
    total = job.get("items_total", len(status))
    if total <= STATUS_ALL_ITEMS_UP_TO:
        return sorted(status.values(), key=lambda x: x["line_index"]), False
    failed = [it for it in status.values() if it["status"] == "failed"]
    failed.sort(key=lambda x: x["line_index"])
    picked = {it["custom_id"]: it for it in failed[:STATUS_MAX_FAILED]}
    recent = job.get("_recent")
    if recent:
        cids = [c for c in reversed(recent) if c in status]
    else:
        cids = [it["custom_id"] for it in status.values() if it["status"] == "done"][:STATUS_RECENT_ITEMS]
    for cid in cids[:STATUS_RECENT_ITEMS]:
        picked.setdefault(cid, status[cid])
    return sorted(picked.values(), key=lambda x: x["line_index"]), True


def _public_job(job: dict) -> dict:
    """Frontend-safe view of a job (strips api_key and heavy retained run state)."""
    if job.get("type") != "batch":
        return {k: v for k, v in job.items() if not k.startswith("_")}
    items, truncated = _shown_items(job)
    return {
        "items_total": job.get("items_total", len(job["items_status"])),
        "items_truncated": truncated,
        "request_id": job["request_id"],
        "type": "batch",
        "status": job["status"],
        "created_at": job["created_at"],
        "researcher_id": job["researcher_id"],
        "batch_name": job.get("batch_name"),
        "model_default": job.get("model_default"),
        "requested_count": job["requested_count"],
        "completed": job["completed"],
        "failed": job["failed"],
        "error": job.get("error"),
        "signed": bool(job.get("signature")),
        "items": [
            {
                "custom_id": it["custom_id"],
                "line_index": it["line_index"],
                "status": it["status"],
                "model": it.get("model"),
                "http_status": it.get("http_status"),
                "error_message": it.get("error_message"),
                "hash": (it.get("record") or {}).get("hash"),
                "usage": (it.get("record") or {}).get("usage"),
                "finish_reason": (it.get("record") or {}).get("finish_reason"),
                "output_snippet": (it.get("output") or "")[:500],
            }
            for it in items
        ],
    }


def _stop_if_all_failing(job: dict, run: dict, message: str, abort: asyncio.Event) -> None:
    """Stop a run whose first EARLY_STOP_AFTER requests all failed with one same error and
    none succeeded. The remaining lines are marked not run; "Retry failed" runs them."""
    if run["succeeded"] or abort.is_set() or len(run["failures"]) >= EARLY_STOP_AFTER:
        return
    run["failures"].append(message)
    if len(run["failures"]) == EARLY_STOP_AFTER and len(set(run["failures"])) == 1:
        job["error"] = (f"Stopped early: the first {EARLY_STOP_AFTER} requests all failed with the "
                        f"same error, so the rest would most likely fail too and cost you for nothing. "
                        f"The error was: {message.rstrip()}{'' if message.rstrip().endswith(('.', '!', '?')) else '.'} "
                        f"Fix the cause and submit the batch again. If you "
                        f"want to run the remaining requests anyway, use Retry failed.")
        abort.set()


async def _run_batch_items(request_id: str, custom_ids: list[str]) -> None:
    """Run the given items (initial run or retry) with concurrency cap + retry."""
    job = _jobs[request_id]
    job["status"] = "running"
    job.setdefault("_recent", collections.deque(maxlen=STATUS_RECENT_ITEMS))
    sem = asyncio.Semaphore(BATCH_CONCURRENCY)
    run = {"succeeded": 0, "failures": []}      # this run only (a retry starts fresh)
    abort = asyncio.Event()
    job["_abort_event"] = abort

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        async def run_item(cid: str):
            spec = job["_specs"][cid]
            it = job["items_status"][cid]
            async with sem:
                try:
                    if abort.is_set():
                        it.update(status="failed", http_status=None,
                                  error_message="Aborted: " + (job.get("error") or "batch aborted"))
                        job["failed"] += 1
                        return
                    it["status"] = "running"
                    try:
                        # Reading and base64-encoding a big PDF takes a while; off the loop.
                        item_files = await asyncio.to_thread(_load_files_from_refs, _batch_dir(job),
                                                             spec.get("file_refs"))
                        record, output = await _process_one_with_retry(
                            client, job["_api_key"], spec["model"], spec["model_params"],
                            spec["prompt"], item_files, spec.get("pdf_mode", "auto"))
                        it.update(status="done", record=record, output=output,
                                  http_status=None, error_message=None)
                        job["completed"] += 1
                    except ItemError as e:
                        if e.fatal:
                            job["error"] = e.message
                            abort.set()
                        it.update(status="failed", record=None, output=None,
                                  http_status=e.http_status, error_message=e.message)
                        job["failed"] += 1
                        _stop_if_all_failing(job, run, e.message, abort)
                    except Exception as e:
                        it.update(status="failed", record=None, output=None,
                                  http_status=None,
                                  error_message=f"{type(e).__name__}: {e}")
                        job["failed"] += 1
                        _stop_if_all_failing(job, run, it["error_message"], abort)
                    else:
                        run["succeeded"] += 1
                finally:
                    if it["status"] in ("done", "failed"):
                        _note_outcome(job, cid)
                    await _save_batch_state(job)   # append outcomes to disk, at most every few seconds

        await asyncio.gather(*(run_item(cid) for cid in custom_ids))
        await _save_batch_state(job, force=True)

    if job["failed"] == 0:
        await _finalize_batch(request_id)
    elif job["completed"] == 0:
        job["status"] = "error"
        job.setdefault("error", "All items failed.")
    else:
        job["status"] = "awaiting_finalize"


async def _finalize_batch(request_id: str) -> None:
    """Sign the successful set once and write the batch to disk."""
    job = _jobs[request_id]
    items = sorted(job["items_status"].values(), key=lambda x: x["line_index"])
    done_items = [it for it in items if it["status"] == "done"]
    if not done_items:
        job["status"] = "error"
        job["error"] = "No successful items to finalize."
        return

    item_records = [it["record"] for it in done_items]
    batch_hash = hashlib.sha256(
        "|".join(r["hash"] for r in item_records).encode("utf-8")).hexdigest()
    finalized_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    failed_items = [
        {"custom_id": it["custom_id"], "http_status": it.get("http_status"),
         "error_message": it.get("error_message")}
        for it in items if it["status"] == "failed"
    ]

    batch_record = {
        "request_id": request_id,
        "researcher_id": job["researcher_id"],
        "batch_name": job.get("batch_name"),
        "created_at": job["created_at"],
        "finalized_at": finalized_at,
        "model_default": job.get("model_default"),
        "requested_count": job["requested_count"],
        "item_count": len(item_records),
        "items": [{"custom_id": it["custom_id"], **it["record"]} for it in done_items],
        "failed_items": failed_items,
        "batch_hash": batch_hash,
    }
    batch_receipt: dict = {"request_id": request_id, "batch_hash": batch_hash}
    if _sk is not None:
        batch_receipt["signature"] = pcc.sign_hexhash(_sk, batch_hash)

    # One folder per request, named <batch_name>_<request_id> (or just <request_id>
    # if unnamed): logs/<researcher_id>/<folder>/{record,receipt}.json. Same shape as
    # a single query — only the record's contents differ (a batch record has `items`).
    req_dir = os.path.join(LOG_DIR, job["researcher_id"],
                           _request_dirname(job.get("batch_name"), request_id))
    os.makedirs(req_dir, exist_ok=True)
    with open(os.path.join(req_dir, f"{request_id}_record.json"), "w") as f:
        json.dump(batch_record, f, indent=2)
    with open(os.path.join(req_dir, f"{request_id}_receipt.json"), "w") as f:
        json.dump(batch_receipt, f, indent=2)

    job.update({
        "status": "done",
        "batch_hash": batch_hash,
        "signature": batch_receipt.get("signature"),
        "finalized_at": finalized_at,
    })
    # Clear secrets / heavy retained state — no further retries after finalize.
    job["_api_key"] = None
    job.pop("_specs", None)
    # The signed record now holds all completed work; drop the internal resume state.
    _cleanup_batch_state(job)
    _write_summary(req_dir, request_id, _summary_of(job, batch_record))
    del batch_record, item_records, items, done_items
    _lighten_batch(job)
    _mark_finished(job)


# ── Incremental batch persistence (crash-safe resume) ─────────────────────────
# A running batch's completed items live only in RAM until finalize. To survive a
# restart we mirror the batch to disk as it runs: an internal <request_id>_state.json
# snapshot (rewritten after each item) plus the attached file bytes under files/.
# These let an interrupted batch be recovered as `awaiting_finalize` and then
# finalized or retried. The API key is NEVER written to any of these files.
def _batch_dir(job: dict) -> str:
    return os.path.join(LOG_DIR, job["researcher_id"],
                        _request_dirname(job.get("batch_name"), job["request_id"]))


def _release_memory() -> None:
    """Return freed memory to the OS. glibc (Linux/Render) holds onto freed large
    allocations by default, so after a big transient buffer (e.g. a multi-file upload)
    we ask it to trim. A no-op where malloc_trim isn't available (e.g. macOS)."""
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


async def _spool_upload_to_blob(up: UploadFile, files_dir: str) -> dict | None:
    """Stream one uploaded file to <files_dir>/<sha>.bin in chunks (no full read, no
    base64 held in RAM), deduped by content hash. Returns a ref {filename, mime_type,
    sha256}. This is what keeps batch upload memory flat regardless of total file size."""
    name = os.path.basename(up.filename or "")
    if not name:
        return None
    mime = up.content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
    os.makedirs(files_dir, exist_ok=True)
    hasher = hashlib.sha256()
    tmp = os.path.join(files_dir, f".upload-{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as fh:
            while True:
                chunk = await up.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                fh.write(chunk)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if e.errno == errno.ENOSPC:
            raise DiskFull()
        raise
    await up.close()   # free the framework's spooled copy as soon as it's on disk
    sha = hasher.hexdigest()
    blob = os.path.join(files_dir, f"{sha}.bin")
    if os.path.exists(blob):
        os.remove(tmp)                     # identical content already stored
    else:
        os.replace(tmp, blob)
    return {"filename": name, "mime_type": mime, "sha256": sha}


def _name_key(name: str) -> str:
    """How a JSONL line's file name is matched to an uploaded file: case-insensitive, and
    with accented letters in one form. An "é" can be one character or two (macOS often
    stores the two-character form), and both must match the same file."""
    return unicodedata.normalize("NFC", name).lower()


class DiskFull(Exception):
    pass


_DISK_FULL_MESSAGE = ("The server is nearly out of disk space, so it can't take these files "
                      "right now. Nothing from this upload was kept. Please tell whoever runs "
                      "this server, and submit again once they say it's fixed.")


def _check_disk(incoming: int) -> None:
    """Refuse an upload that would leave the disk with less than DISK_RESERVE_BYTES free."""
    try:
        free = shutil.disk_usage(LOG_DIR).free
    except OSError:
        return
    if free - max(incoming, 0) < DISK_RESERVE_BYTES:
        raise DiskFull()


def _disk_full(cleanup: str | None = None) -> HTTPException:
    if cleanup:
        shutil.rmtree(cleanup, ignore_errors=True)
    return HTTPException(status_code=507, detail=_DISK_FULL_MESSAGE)


def _refuse_name_clash(by_name: dict, ref: dict) -> None:
    """A batch line names its files by filename alone, so two different files with the
    same name (paper1.pdf from two folders, say) can't both be attached: the second
    would silently replace the first. The same file sent twice is harmless."""
    prev = by_name.get(_name_key(ref["filename"]))
    if prev is not None and prev.get("sha256") != ref.get("sha256"):
        raise HTTPException(
            status_code=400,
            detail=f"Two different files are both called {ref['filename']}. Files are matched "
                   f"by name, so rename one of them and try again.")


def _load_files_from_refs(batch_dir: str, file_refs: list | None) -> list:
    """Load an item's attached files from the blob store into transient FileAttachments
    (base64) — only while that item runs, so batch RAM stays flat regardless of size."""
    fdir = os.path.join(batch_dir, "files")
    out = []
    for ref in file_refs or []:
        blob = os.path.join(fdir, f"{ref.get('sha256', '')}.bin")
        if not os.path.exists(blob):
            # Never send the request without its file: the answer would be signed as if
            # the model had read a document it never got.
            raise ItemError(None, (
                f"{ref.get('filename', 'An attached file')} is no longer on the server (the files "
                f"of a batch left unsigned are removed after {UNSIGNED_FILES_DAYS:g} days). Sign "
                "the finished requests, or submit the failed ones again as a new batch."))
        if os.path.getsize(blob) == 0:
            raise ItemError(None, f"{ref.get('filename', 'An attached file')} is empty (0 bytes), "
                                  "so there is nothing to send. Check the file and submit it again.")
        with open(blob, "rb") as fh:
            out.append(FileAttachment(
                filename=ref.get("filename", "file"),
                mime_type=ref.get("mime_type", "application/octet-stream"),
                data_b64=base64.b64encode(fh.read()).decode("ascii")))
    return out


_last_files_sweep = 0.0


def _sweep_unsigned_batch_files() -> None:
    """Remove the attached files of batches left unsigned for UNSIGNED_FILES_DAYS. They are
    kept so failed requests can be retried, but an abandoned batch would otherwise hold
    its PDFs (GBs, for a big one) on the server for good. At most once an hour."""
    global _last_files_sweep
    if time.time() - _last_files_sweep < min(3600, UNSIGNED_FILES_DAYS * 86400 / 4):
        return
    _last_files_sweep = time.time()
    cutoff = time.time() - UNSIGNED_FILES_DAYS * 86400
    live = {_batch_dir(j) for j in _jobs.values()
            if j.get("type") == "batch" and j.get("status") in ("pending", "running")}
    for researcher in _researcher_dirs(None):
        try:
            batches = list(os.scandir(researcher.path))
        except OSError:
            continue
        for b in batches:
            fdir = os.path.join(b.path, "files")
            if not b.is_dir() or b.path in live or not os.path.isdir(fdir):
                continue
            try:
                newest = max(e.stat().st_mtime for e in os.scandir(b.path) if e.is_file())
            except (OSError, ValueError):
                continue
            if newest < cutoff:
                shutil.rmtree(fdir, ignore_errors=True)


def _write_batch_state(job: dict) -> None:
    """Atomically (re)write the full resume snapshot: every item's spec and its outcome so
    far, never the API key. Written when the batch starts and when a retry changes the
    specs; while it runs, outcomes are appended to the progress log instead."""
    path, state = _batch_state_snapshot(job)
    _write_json_atomic(path, state)
    try:
        os.remove(_progress_path(job))   # the snapshot now holds everything the log did
    except OSError:
        pass
    _write_json_atomic(_meta_path(job), _batch_meta(job))


def _progress_path(job: dict) -> str:
    return os.path.join(_batch_dir(job), f"{job['request_id']}_progress.jsonl")


def _meta_path(job: dict) -> str:
    return os.path.join(_batch_dir(job), f"{job['request_id']}_meta.json")


def _batch_meta(job: dict) -> dict:
    """The few fields My Jobs shows for a batch that is not signed yet, so listing it never
    means reading the whole (possibly 100 MB) resume state."""
    return {"request_id": job["request_id"], "batch_name": job.get("batch_name"),
            "created_at": job["created_at"], "model_default": job.get("model_default"),
            "requested_count": job["requested_count"], "completed": job["completed"],
            "failed": job["failed"]}


def _note_outcome(job: dict, cid: str) -> None:
    """Queue one finished item for the progress log, and remember it as recent."""
    it = job["items_status"][cid]
    job.setdefault("_unsaved", []).append(json.dumps({
        "custom_id": cid, "status": it["status"], "http_status": it.get("http_status"),
        "error_message": it.get("error_message"), "record": it.get("record"),
        "output": it.get("output")}) + "\n")
    recent = job.get("_recent")
    if recent is not None:
        recent.append(cid)


def _append_progress(path: str, data: str, meta_path: str, meta: dict) -> None:
    with open(path, "a") as fh:
        fh.write(data)
    _write_json_atomic(meta_path, meta)


async def _save_batch_state(job: dict, force: bool = False) -> None:
    """Append the items finished since the last save to the batch's progress log.

    The resume state used to be rewritten in full every few seconds, so each save cost the
    whole batch: with a 20,000 and two 50,000-item batches running, that was about 150 MB of
    JSON every 5 seconds, which held the server at full CPU and slowed every request for
    everyone. Appending costs only what is new. At most once every STATE_SAVE_INTERVAL
    seconds per batch, in a worker thread; a restart can lose those last few seconds of
    finished items, which are simply run again.
    """
    if not force and time.monotonic() - job.get("_state_saved_at", 0.0) < STATE_SAVE_INTERVAL:
        return
    lock = job.setdefault("_state_lock", asyncio.Lock())
    async with lock:
        if not force and time.monotonic() - job.get("_state_saved_at", 0.0) < STATE_SAVE_INTERVAL:
            return
        job["_state_saved_at"] = time.monotonic()
        lines = job.get("_unsaved") or []
        if not lines and not force:
            return
        job["_unsaved"] = []
        await asyncio.to_thread(_append_progress, _progress_path(job), "".join(lines),
                                _meta_path(job), _batch_meta(job))


def _write_json_atomic(path: str, obj: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)   # atomic: a crash mid-write can't corrupt the snapshot


def _batch_state_snapshot(job: dict) -> tuple[str, dict]:
    bdir = _batch_dir(job)
    os.makedirs(bdir, exist_ok=True)
    items = {}
    for cid, spec in job["_specs"].items():
        it = job["items_status"][cid]
        items[cid] = {
            "custom_id": cid, "line_index": spec["line_index"], "model": spec["model"],
            "model_params": spec["model_params"], "prompt": spec["prompt"],
            "pdf_mode": spec.get("pdf_mode", "auto"), "file_refs": spec.get("file_refs", []),
            "status": it["status"], "http_status": it.get("http_status"),
            "error_message": it.get("error_message"),
            "record": it.get("record"), "output": it.get("output"),
        }
    state = {
        "request_id": job["request_id"], "researcher_id": job["researcher_id"],
        "batch_name": job.get("batch_name"), "model_default": job.get("model_default"),
        "created_at": job["created_at"], "requested_count": job["requested_count"],
        "items": items,
    }
    return os.path.join(bdir, f"{job['request_id']}_state.json"), state


def _read_batch_state(state_path: str) -> dict:
    """An interrupted batch's resume state: the snapshot, with the progress log's outcomes
    replayed over it (the last line for an item wins). A line cut short by a crash is
    skipped, and that item is simply run again."""
    with open(state_path) as f:
        state = json.load(f)
    log = state_path[: -len("_state.json")] + "_progress.jsonl"
    if os.path.exists(log):
        items = state.get("items", {})
        with open(log) as f:
            for line in f:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                it = items.get(o.get("custom_id"))
                if it is not None:
                    it.update(status=o.get("status"), http_status=o.get("http_status"),
                              error_message=o.get("error_message"),
                              record=o.get("record"), output=o.get("output"))
    return state


def _cleanup_batch_state(job: dict) -> None:
    """Remove the internal resume state + file blobs once a batch is finalized."""
    bdir = _batch_dir(job)
    for suffix in ("_state.json", "_progress.jsonl", "_meta.json"):
        try:
            os.remove(os.path.join(bdir, f"{job['request_id']}{suffix}"))
        except OSError:
            pass
    shutil.rmtree(os.path.join(bdir, "files"), ignore_errors=True)


# ── Finished runs: small summaries on disk, and leaving memory ────────────────
def _summary_path(req_dir: str, request_id: str) -> str:
    return os.path.join(req_dir, f"{request_id}_summary.json")


def _summary_of(job: dict, rec: dict | None = None) -> dict:
    """What My Jobs and name lookups need about a finished run: its one-line summary plus
    the name and sort key, so neither has to open the full record (tens of MB for a big
    batch) every time."""
    s = _job_summary(job)
    rec = rec or {}
    s["name_key"] = _record_name(rec) if rec else (_job_label(job) or "").strip().lower()
    s["sort_key"] = (rec.get("finalized_at") or rec.get("created_at") or rec.get("timestamp")
                     or job.get("finalized_at") or job.get("created_at") or "")
    return s


def _write_summary(req_dir: str, request_id: str, summary: dict) -> None:
    try:
        _write_json_atomic(_summary_path(req_dir, request_id), summary)
    except OSError:
        pass   # only a cache; listing falls back to reading the record


def _disk_summary(req_dir: str, rec_file: str, researcher: str) -> dict | None:
    """The summary of the finished run whose record is rec_file, from its summary file,
    or built from the record once (and saved) for runs written before summaries existed."""
    request_id = os.path.basename(rec_file)[: -len("_record.json")]
    sp = _summary_path(req_dir, request_id)
    try:
        with open(sp) as f:
            s = json.load(f)
        if s.get("request_id") and "name_key" in s:
            return s
    except (OSError, ValueError):
        pass
    try:
        with open(rec_file) as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    if not rec.get("request_id"):
        return None
    s = _summary_of(_job_from_record(rec["request_id"], rec.get("researcher_id") or researcher,
                                     rec, {}), rec)
    _write_summary(req_dir, rec["request_id"], s)
    return s


def _lighten_batch(job: dict) -> dict:
    """Shrink a finished batch held in memory to what a status check shows: its failures
    and its most recent results, each without the full answer. The signed record on disk
    holds everything; keeping 50,000 answers in memory for good held over a GB."""
    status = job["items_status"]
    job["items_total"] = len(status)
    if len(status) <= STATUS_ALL_ITEMS_UP_TO:
        keep = list(status)
    else:
        keep = [c for c, it in status.items() if it["status"] == "failed"][:STATUS_MAX_FAILED]
        recent = [c for c in (job.get("_recent") or []) if c in status]
        if not recent:
            recent = [c for c, it in status.items() if it["status"] == "done"][:STATUS_RECENT_ITEMS]
        keep += recent[-STATUS_RECENT_ITEMS:]
    light = {}
    for cid in keep:
        it = dict(status[cid])
        rec = it.get("record") or {}
        it["record"] = ({"hash": rec.get("hash"), "usage": rec.get("usage"),
                         "finish_reason": rec.get("finish_reason")} if rec else None)
        it["output"] = (it.get("output") or "")[:500] or None
        light[cid] = it
    job["items_status"] = light
    return job


def _mark_finished(job: dict) -> None:
    job["_finished_at"] = time.monotonic()


def _evict_finished() -> None:
    """Drop finished runs from memory once FINISHED_JOB_TTL has passed. Only runs nothing
    can act on any more: signed batches, finished singles and merges. A batch waiting to
    be signed or retried stays, with its key."""
    now = time.monotonic()
    gone = [r for r, j in _jobs.items()
            if j.get("_finished_at") is not None and now - j["_finished_at"] > FINISHED_JOB_TTL
            and not (j.get("type") == "batch" and j.get("status") != "done")]
    for r in gone:
        del _jobs[r]
    if gone:
        _release_memory()
    _sweep_unsigned_batch_files()


async def _stage_piece(sdir: str, sfiles: str, up: UploadFile, name: str, index: int,
                       last: bool, is_jsonl: bool) -> dict | None:
    """Append one piece to its file in the session. On the last piece the joined file is
    the batch's JSONL (kept as jsonl.jsonl) or becomes an attached file like any other
    (returned as a ref). Pieces must come in order 0, 1, 2…; anything else is refused."""
    name = os.path.basename(name or "")
    if not name and not is_jsonl:
        raise HTTPException(status_code=400, detail="piece_of (the file's name) is required")
    key = "jsonl" if is_jsonl else hashlib.sha256(name.lower().encode()).hexdigest()[:32]
    partial = os.path.join(sdir, f"{key}.partial")
    have = os.path.getsize(partial) if os.path.exists(partial) else 0
    count_path = partial + ".count"
    done_path = os.path.join(sdir, f"{key}.done")
    count = int(open(count_path).read()) if os.path.exists(count_path) else 0
    # A client whose connection dropped before the reply came back sends the same piece
    # again. Pieces already stored, and a file already joined, are acknowledged as they are.
    if os.path.exists(done_path) and not os.path.exists(count_path):
        if index > 0:                      # the last piece again: the file is already joined
            await up.close()
            with open(done_path) as fh:
                return json.load(fh) or None
        os.remove(done_path)               # piece 0: a new file that happens to share the name
    if index < count:
        await up.close()
        return None
    if index != count:
        raise HTTPException(status_code=400,
                            detail=f"Part {index + 1} of {name or 'the JSONL'} arrived out of order "
                                   f"(expected part {count + 1}). Submit the batch again.")
    try:
        with open(partial, "ab") as fh:
            while True:
                chunk = await up.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
    except OSError as e:
        if e.errno == errno.ENOSPC:
            raise DiskFull()
        raise
    await up.close()
    with open(count_path, "w") as fh:
        fh.write(str(count + 1))
    if not last:
        return None
    os.remove(count_path)
    if is_jsonl:
        os.replace(partial, os.path.join(sdir, "jsonl.jsonl"))
        with open(done_path, "w") as fh:
            json.dump(None, fh)
        return None
    hasher = hashlib.sha256()
    with open(partial, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            hasher.update(chunk)
    sha = hasher.hexdigest()
    blob = os.path.join(sfiles, f"{sha}.bin")
    if os.path.exists(blob):
        os.remove(partial)
    else:
        os.replace(partial, blob)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    ref = {"filename": name, "mime_type": mime, "sha256": sha}
    with open(done_path, "w") as fh:
        json.dump(ref, fh)
    return ref


# ── Chunked upload staging ────────────────────────────────────────────────────
# A big batch (many PDFs) can exceed an upstream proxy's request-body limit
# (e.g. Cloudflare's 100 MB) if sent in one POST. The client instead stages files
# here in size-bounded chunks — each call threads an `upload_session` — and then
# calls /api/batch-query with that session instead of the file bytes.
_UPLOAD_SESSION_RE = re.compile(r"^[a-f0-9]{32}$")


def _uploads_root() -> str:
    return os.path.join(LOG_DIR, ".uploads")


def _new_upload_session() -> str:
    return uuid.uuid4().hex   # 32 hex chars, matches _UPLOAD_SESSION_RE


def _upload_session_dir(session: str, must_exist: bool = True, owner: str | None = None) -> str:
    """Validate an upload_session and return its staging dir. 400 on a malformed
    id (blocks path traversal), a missing/expired session, or (with owner) a session
    started by a different researcher, which is reported as unknown."""
    if not _UPLOAD_SESSION_RE.match(session or ""):
        raise HTTPException(status_code=400, detail="invalid upload_session")
    sdir = os.path.join(_uploads_root(), session)
    if must_exist and not os.path.isdir(sdir):
        raise HTTPException(status_code=400, detail="unknown or expired upload_session")
    if must_exist and owner is not None:
        try:
            with open(os.path.join(sdir, "owner")) as fh:
                started_by = fh.read().strip()
        except OSError:
            started_by = ""
        if started_by != owner:
            raise HTTPException(status_code=400, detail="unknown or expired upload_session")
    return sdir


def _load_upload_manifest(sdir: str) -> dict:
    try:
        with open(os.path.join(sdir, "manifest.json")) as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def _save_upload_manifest(sdir: str, manifest: dict) -> None:
    path = os.path.join(sdir, "manifest.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(manifest, fh)
    os.replace(tmp, path)   # atomic


def _sweep_stale_uploads(ttl: int = 24 * 3600) -> None:
    """Best-effort removal of staging sessions older than ttl (by mtime), so an
    abandoned upload (staged, never turned into a batch) doesn't linger forever."""
    root = _uploads_root()
    if not os.path.isdir(root):
        return
    cutoff = time.time() - ttl
    for entry in os.scandir(root):
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            pass


_sweep_stale_uploads()   # once at startup (import); harmless to repeat per worker


@app.post("/api/batch-uploads")
async def batch_uploads(
    files: list[UploadFile] = File(default=[]),
    upload_session: str = Form(""),
    piece: UploadFile | None = File(None),
    piece_of: str = Form(""),
    piece_index: int = Form(0),
    piece_last: bool = Form(False),
    piece_is_jsonl: bool = Form(False),
    request: Request = None,
    rid: str = Depends(current_researcher),
):
    """Stage a chunk of a large batch's files. Omit upload_session on the first call
    to mint one; thread the returned id on later calls. Files are streamed to the
    blob store (deduped by sha256) and recorded in the session manifest. No API key
    is needed — this does no model work. Follow up with /api/batch-query, passing the
    upload_session, to create the batch from the staged files."""
    if upload_session.strip():
        session = upload_session.strip()
        sdir = _upload_session_dir(session, must_exist=True, owner=rid)
    else:
        session = _new_upload_session()
        sdir = os.path.join(_uploads_root(), session)
        os.makedirs(sdir, exist_ok=True)
        with open(os.path.join(sdir, "owner"), "w") as fh:   # only its starter may use it
            fh.write(rid)
    sfiles = os.path.join(sdir, "files")
    os.makedirs(sfiles, exist_ok=True)   # also refreshes the session mtime (TTL)
    try:
        _check_disk(int(request.headers.get("content-length") or 0) if request else 0)
        return await _stage_upload(sdir, sfiles, session, files, piece, piece_of, piece_index,
                                   piece_last, piece_is_jsonl)
    except DiskFull:
        raise _disk_full(cleanup=sdir)   # drop the whole half-done upload to free the space


async def _stage_upload(sdir, sfiles, session, files, piece, piece_of, piece_index,
                        piece_last, piece_is_jsonl) -> dict:
    manifest = _load_upload_manifest(sdir)
    added = []
    if piece is not None:
        # One piece of a file too big for one request (Cloudflare refuses bodies over
        # 100 MB): the JSONL itself, or one big PDF. Pieces arrive in order and are
        # joined back into the exact original bytes when the last one comes.
        ref = await _stage_piece(sdir, sfiles, piece, piece_of, piece_index, piece_last, piece_is_jsonl)
        if ref is not None:
            _refuse_name_clash(manifest, ref)
            manifest[_name_key(ref["filename"])] = ref
            added.append(ref)
    for up in files:
        ref = await _spool_upload_to_blob(up, sfiles)
        if ref is not None:
            _refuse_name_clash(manifest, ref)
            manifest[_name_key(ref["filename"])] = ref
            added.append(ref)
    _save_upload_manifest(sdir, manifest)
    _release_memory()   # hand the transient upload buffer back to the OS
    return {"upload_session": session, "added": added, "total": len(manifest)}


class KeyCheckRequest(BaseModel):
    api_key: str


@app.post("/api/check-key")
async def check_key(body: KeyCheckRequest, rid: str = Depends(current_researcher)):
    """Lets the page and the CLI check the OpenRouter key before uploading anything big."""
    if not body.api_key.strip():
        raise HTTPException(status_code=400, detail="Enter your OpenRouter API key.")
    await _refuse_bad_key(body.api_key.strip())
    return {"ok": True}


@app.post("/api/batch-query")
async def batch_query(
    api_key: str = Form(...),
    researcher_id: str = Form(""),
    jsonl: UploadFile | None = File(None),
    files: list[UploadFile] = File(default=[]),
    upload_session: str = Form(""),
    model: str = Form(""),
    temperature: str = Form(""),
    max_tokens: str = Form(""),
    model_params: str = Form(""),
    batch_name: str = Form(""),
    pdf_mode: str = Form("auto"),
    rid: str = Depends(current_researcher),
):
    _same_researcher(researcher_id, rid)
    researcher_id = rid
    if not api_key.strip():
        raise HTTPException(status_code=400, detail="api_key is required and must be non-empty")
    await _refuse_bad_key(api_key.strip())
    batch_name = " ".join(batch_name.split())[:80]   # collapse whitespace, cap length
    pdf_mode = (pdf_mode or "auto").strip()
    if pdf_mode not in PDF_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid pdf_mode '{pdf_mode}'")

    _evict_finished()
    if jsonl is not None:
        raw_bytes = await jsonl.read()
    else:
        # A JSONL too big for one request was sent in pieces to the upload session.
        staged = (os.path.join(_upload_session_dir(upload_session.strip(), must_exist=True, owner=rid),
                               "jsonl.jsonl") if upload_session.strip() else "")
        if not staged or not os.path.exists(staged):
            raise HTTPException(status_code=400, detail="Please include a JSONL file.")
        raw_bytes = await asyncio.to_thread(lambda: open(staged, "rb").read())
    raw = _decode_jsonl(raw_bytes)
    del raw_bytes
    # A big JSONL (100,000 lines) takes seconds to parse; doing it on the event loop froze
    # every other request meanwhile, which is how submits ended in Cloudflare 524s.
    lines = await asyncio.to_thread(_parse_jsonl, raw)
    del raw

    # Default model params for every item (a JSONL line's own model_params overrides
    # these per line). temperature/max_tokens are convenience fields; model_params is
    # a JSON object for any other OpenRouter parameter and wins over the two shortcuts.
    default_params: dict = {}
    if temperature.strip():
        try:
            default_params["temperature"] = float(temperature)
        except ValueError:
            pass
    if max_tokens.strip():
        try:
            default_params["max_tokens"] = int(max_tokens)
        except ValueError:
            pass
    if model_params.strip():
        try:
            extra = json.loads(model_params)
        except json.JSONDecodeError as e:
            raise HTTPException(status_code=400, detail=f"model_params is not valid JSON: {e}")
        if not isinstance(extra, dict):
            raise HTTPException(status_code=400, detail="model_params must be a JSON object")
        default_params.update(extra)

    # Build per-item specs (validate structure now; referenced files are resolved after
    # the uploads are streamed to disk below).
    specs: dict[str, dict] = {}
    items_status: dict[str, dict] = {}
    seen_ids: set[str] = set()
    for idx, line in enumerate(lines):
        prompt = line.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HTTPException(status_code=400,
                                detail=f"line {idx + 1}: 'prompt' is required and must be non-empty")
        cid = str(line.get("custom_id") or f"request-{idx + 1}")
        if cid in seen_ids:
            raise HTTPException(status_code=400, detail=f"duplicate custom_id '{cid}'")
        seen_ids.add(cid)

        item_model = line.get("model") or model
        if not item_model:
            raise HTTPException(
                status_code=400,
                detail=f"line {idx + 1} ({cid}): no model — set a default model or add \"model\" to the line")
        params = {**default_params, **(line.get("model_params") or {})}

        specs[cid] = {"line_index": idx, "prompt": prompt, "model": item_model,
                      "model_params": params, "pdf_mode": pdf_mode,
                      "_file_names": [_name_key(os.path.basename(str(f)))
                                      for f in (line.get("files") or [])]}
        items_status[cid] = {"custom_id": cid, "line_index": idx, "model": item_model,
                             "status": "pending", "record": None, "output": None,
                             "http_status": None, "error_message": None}

    request_id = _new_request_id()
    batch_dir = os.path.join(LOG_DIR, researcher_id,
                             _request_dirname(batch_name or None, request_id))
    files_dir = os.path.join(batch_dir, "files")

    # Assemble each item's files into the blob store, then resolve item references to
    # small on-disk refs. Files arrive one of two ways:
    #  - inline in this request (`files`) — the direct path for small batches;
    #  - pre-staged via /api/batch-uploads (`upload_session`) — for batches too big to
    #    fit one request under an upstream proxy's body limit (e.g. Cloudflare's 100 MB).
    file_map: dict[str, dict] = {}
    if upload_session.strip():
        sdir = _upload_session_dir(upload_session.strip(), must_exist=True, owner=rid)
        os.makedirs(files_dir, exist_ok=True)
        for fname, ref in _load_upload_manifest(sdir).items():
            src = os.path.join(sdir, "files", f"{ref.get('sha256', '')}.bin")
            dst = os.path.join(files_dir, f"{ref['sha256']}.bin")
            if os.path.exists(src) and not os.path.exists(dst):
                os.replace(src, dst)   # same filesystem under LOG_DIR -> atomic move
            file_map[_name_key(fname)] = ref   # re-keyed: a session may predate _name_key
        shutil.rmtree(sdir, ignore_errors=True)
    else:
        try:
            if files:
                _check_disk(sum(getattr(up, "size", 0) or 0 for up in files))
            for up in files:               # stream each file straight to the blob store
                ref = await _spool_upload_to_blob(up, files_dir)
                if ref is not None:
                    try:
                        _refuse_name_clash(file_map, ref)
                    except HTTPException:
                        shutil.rmtree(batch_dir, ignore_errors=True)
                        raise
                    file_map[_name_key(ref["filename"])] = ref
        except DiskFull:
            raise _disk_full(cleanup=batch_dir)
    _release_memory()   # hand the ~upload-size transient buffer back to the OS before running
    for cid, spec in specs.items():
        refs = []
        for fname in spec.pop("_file_names"):
            ref = file_map.get(fname)
            if ref is None:
                shutil.rmtree(batch_dir, ignore_errors=True)   # remove the orphan batch dir
                raise HTTPException(
                    status_code=400,
                    detail=f"line {spec['line_index'] + 1} ({cid}): referenced file '{fname}' was not uploaded")
            refs.append(ref)
        spec["file_refs"] = refs

    _jobs[request_id] = {
        "request_id": request_id,
        "type": "batch",
        "status": "pending",
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "researcher_id": researcher_id,
        "batch_name": batch_name or None,
        "model_default": model or None,
        "requested_count": len(specs),
        "completed": 0,
        "failed": 0,
        "_api_key": api_key,
        "_specs": specs,
        "items_status": items_status,
    }

    # Blobs are already on disk; record the initial snapshot so a crash is recoverable.
    # Built here, written in a thread: for a big batch that is tens of MB of JSON.
    await asyncio.to_thread(_write_batch_state, _jobs[request_id])

    asyncio.create_task(_run_batch_items(request_id, list(specs.keys())))
    return {"request_id": request_id}


@app.post("/api/batch/{request_id}/retry")
async def batch_retry(request_id: str, body: RetryRequest | None = None,
                      rid: str = Depends(current_researcher)):
    """Re-run the failed items. pdf_mode controls how PDFs are sent on this retry:
    "auto" (native→free cloudflare), "mistral" (paid OCR), or "text" (local pypdf).
    For a batch recovered after a restart, the client resends the API key here."""
    body = body or RetryRequest()
    pdf_mode = body.pdf_mode
    if pdf_mode not in PDF_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid pdf_mode '{pdf_mode}'")
    job = _own_job(request_id, rid)
    if job is None or job.get("type") != "batch":
        raise HTTPException(status_code=404, detail="Batch job not found")
    if job["status"] not in ("awaiting_finalize", "error"):
        raise HTTPException(status_code=409, detail=f"Cannot retry a batch in status '{job['status']}'")
    if not job.get("_specs"):
        raise HTTPException(status_code=409, detail="Batch already finalized")

    # A batch recovered from disk after a restart has no key in memory (never persisted);
    # the client resends it here so the un-run items can be executed.
    if not job.get("_api_key"):
        if not body.api_key.strip():
            raise HTTPException(
                status_code=400,
                detail="The server restarted while this batch was running, so it no longer has your "
                       "OpenRouter API key (keys are never stored). Enter the key again (the API key "
                       "box on the page, or OPENROUTER_API_KEY for the command line) and retry.")
        job["_api_key"] = body.api_key

    failed_ids = [it["custom_id"] for it in job["items_status"].values()
                  if it["status"] == "failed"]
    if not failed_ids:
        raise HTTPException(status_code=409, detail="No failed items to retry")

    # Reset failed items to pending, apply the chosen PDF method, adjust counter.
    for cid in failed_ids:
        job["items_status"][cid].update(status="pending", http_status=None, error_message=None)
        if cid in job["_specs"]:
            job["_specs"][cid]["pdf_mode"] = pdf_mode
        job["failed"] -= 1
    job.pop("error", None)
    # The specs changed (PDF method), so write a fresh full snapshot; it also folds the
    # progress log in. Once per retry, in a thread.
    async with job.setdefault("_state_lock", asyncio.Lock()):
        job["_unsaved"] = []
        await asyncio.to_thread(_write_batch_state, job)

    asyncio.create_task(_run_batch_items(request_id, failed_ids))
    return {"request_id": request_id, "retrying": len(failed_ids), "pdf_mode": pdf_mode}


@app.post("/api/batch/{request_id}/cancel")
async def batch_cancel(request_id: str, rid: str = Depends(current_researcher)):
    job = _jobs.get(request_id)
    if job is not None and job.get("researcher_id") != rid:
        job = None
    if job is None or job.get("type") != "batch":
        raise HTTPException(status_code=404, detail="Batch job not found")
    if job["status"] not in ("pending", "running"):
        raise HTTPException(status_code=409, detail=f"Cannot cancel a batch in status '{job['status']}'")

    # Signal the running task to stop launching new items.
    job["error"] = "Cancelled by user."
    abort_event = job.get("_abort_event")
    if abort_event:
        abort_event.set()

    # The _run_batch_items gather will drain in-flight calls (≤ BATCH_CONCURRENCY),
    # then call _finalize_batch or set awaiting_finalize on its own.
    # Return immediately so the UI can resume polling.
    return _public_job(job)


@app.post("/api/batch/{request_id}/finalize")
async def batch_finalize(request_id: str, rid: str = Depends(current_researcher)):
    job = _own_job(request_id, rid)
    if job is None or job.get("type") != "batch":
        raise HTTPException(status_code=404, detail="Batch job not found")
    if job["status"] == "done":
        return _public_job(job)
    if job["status"] != "awaiting_finalize":
        raise HTTPException(status_code=409, detail=f"Cannot finalize a batch in status '{job['status']}'")

    await _finalize_batch(request_id)
    return _public_job(job)


def _job_label(job: dict) -> str | None:
    """The label a request carries, whichever kind it is. The on-disk folder is named
    after it, so looking at only one kind's field finds the wrong directory."""
    return job.get("batch_name") or job.get("query_name") or job.get("merge_name")


def _record_and_receipt_paths(request_id: str, job: dict) -> tuple[str, str]:
    """Where a finished request's two publishable files live on disk."""
    req_dir = os.path.join(LOG_DIR, job.get("researcher_id"),
                           _request_dirname(_job_label(job), request_id))
    return (os.path.join(req_dir, f"{request_id}_record.json"),
            os.path.join(req_dir, f"{request_id}_receipt.json"))


@app.get("/api/job/{request_id}/download")
async def download_job(request_id: str, rid: str = Depends(current_researcher)):
    """Return a finished request's two publishable files as JSON:
    {request_id, researcher_id, record, receipt}. The client names the two files after
    the run (<name>_record.json + <name>_receipt.json, or the request id). Resolves from disk
    too, so it still works after a server restart. Same shape for every kind."""
    job = _own_job(request_id, rid)
    if job is None:
        raise HTTPException(status_code=404, detail="Request not found")
    if job.get("status") != "done":
        raise HTTPException(status_code=409, detail="Request is not finished yet")

    rec_path, rcpt_path = _record_and_receipt_paths(request_id, job)
    if not os.path.exists(rec_path):
        raise HTTPException(status_code=404, detail="Record file not found on disk")
    # The files are sent as they are on disk, wrapped in the reply's JSON, instead of being
    # parsed and re-encoded: a big record is hundreds of MB and that took GBs of memory.
    head = json.dumps({"request_id": request_id, "researcher_id": job.get("researcher_id")})[:-1]

    def body():
        yield (head + ', "record": ').encode()
        with open(rec_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                yield chunk
        yield b', "receipt": '
        if os.path.exists(rcpt_path):
            with open(rcpt_path, "rb") as fh:
                yield fh.read()
        else:
            yield b"{}"
        yield b"}"
    return StreamingResponse(body(), media_type="application/json")


@app.get("/api/job/{request_id}/{which}.json")
async def download_file(request_id: str, which: str, rid: str = Depends(current_researcher)):
    """One of a finished run's two files exactly as stored: record or receipt. What the
    page and the CLI download, so a big record is never held in memory on either side."""
    if which not in ("record", "receipt"):
        raise HTTPException(status_code=404, detail="Not found")
    job = _own_job(request_id, rid)
    if job is None:
        raise HTTPException(status_code=404, detail="Request not found")
    if job.get("status") != "done":
        raise HTTPException(status_code=409, detail="Request is not finished yet")
    path = _record_and_receipt_paths(request_id, job)[0 if which == "record" else 1]
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail=f"The {which} file is missing on the server.")
    return FileResponse(path, media_type="application/json")


# ── Merge ─────────────────────────────────────────────────────────────────────
class MergeRequest(BaseModel):
    researcher_id: str = ""
    # Past runs the server still holds, by request_id / batch name / query name. Saves
    # the caller downloading four files just to merge two runs.
    jobs: list[str] = []
    # Uploaded files, records and receipts together. merge() classifies each one by
    # content, so the caller does not have to know which is which. Mixes with `jobs`.
    files: list[FileAttachment] = []
    merge_name: str = ""


def _resolve_for_merge(identifier: str, rid: str) -> dict:
    """Resolve one merge source. Unlike _resolve_job this REFUSES a duplicated name
    instead of taking the newest: merging signs, and silently binding a run the caller
    did not pick into a new signature is exactly what the signature exists to prevent.
    Request ids are unique, so they are always accepted."""
    ident = (identifier or "").strip()
    if not ident:
        raise HTTPException(status_code=400, detail="Empty job identifier")

    job = _own_job(ident, rid)
    if job is None:
        matches = _jobs_named(ident.lower(), rid)
        if not matches:
            raise HTTPException(
                status_code=404,
                detail=f"No run found for '{ident}' (request id, batch name, or query name).")
        if len(matches) > 1:
            ids = ", ".join(rid for _, rid in matches)
            raise HTTPException(
                status_code=400,
                detail=f"'{ident}' matches {len(matches)} runs, so it isn't clear which one "
                       f"you mean. Use their request IDs instead ({ids}).")
        job = _own_job(matches[0][1], rid)

    if job is None:
        raise HTTPException(status_code=404, detail=f"Could not load '{ident}'")
    if job.get("status") != "done":
        raise HTTPException(
            status_code=400,
            detail=f"'{ident}' is {job.get('status')}, not finished, so it cannot be "
                   "merged yet. Only completed runs carry a signature.")
    return job


@app.post("/api/merge")
async def merge_records(request: MergeRequest, rid: str = Depends(current_researcher)):
    """Verify every record + receipt pair, combine their requests into one new record,
    and sign it once. Sources can be past runs (`jobs`), uploaded files, or both.
    Merging SIGNS, so unlike verification it needs the private key."""
    _same_researcher(request.researcher_id, rid)
    researcher_id = rid
    if len(request.files) + len(request.jobs) < 2:
        raise HTTPException(
            status_code=400,
            detail="Pick at least two runs to merge, or upload a record and its receipt.")
    if _sk is None:
        # The server is running without keys/witness_sk.mldsa87 (see the startup
        # warning). It cannot sign, so it cannot merge — say so instead of letting
        # merge() raise on the missing file.
        raise HTTPException(
            status_code=503,
            detail="This server has no signing key, so merging is unavailable. "
                   "Ask whoever runs it to set up a signing key.")

    merge_name = " ".join(request.merge_name.split())[:80]   # collapse whitespace, cap

    tmp = tempfile.mkdtemp(prefix="merge_in_")
    handed_off = False
    try:
        paths = []

        # Past runs: read their record + receipt straight off disk. No need for the
        # attached files — a record stores each attachment's hash, not its bytes.
        for ident in request.jobs:
            job = _resolve_for_merge(ident, rid)
            rec_path, rcpt_path = _record_and_receipt_paths(job["request_id"], job)
            if not os.path.exists(rec_path):
                raise HTTPException(status_code=404,
                                    detail=f"The record for '{ident}' is missing on the server.")
            paths.append(rec_path)
            if os.path.exists(rcpt_path):
                paths.append(rcpt_path)

        for i, f in enumerate(request.files):
            try:
                raw = base64.b64decode(f.data_b64)
            except Exception:
                raise HTTPException(status_code=400,
                                    detail=f"{f.filename}: not valid base64")
            # One subfolder per file, so several files sharing a name (several
            # batch_record.json, say) don't overwrite each other. The name itself is
            # left alone because merge.py's errors quote the basename back to the user.
            d = os.path.join(tmp, str(i))
            os.makedirs(d)
            p = os.path.join(d, _safe_filename(f.filename))
            with open(p, "wb") as fh:
                fh.write(raw)
            paths.append(p)

        request_id = _new_request_id()
        req_dir = os.path.join(LOG_DIR, researcher_id, _request_dirname(merge_name or None, request_id))
        job = {"request_id": request_id, "type": "merged", "status": "running",
               "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
               "researcher_id": researcher_id, "merge_name": merge_name or None,
               "source_count": len(request.jobs) + len(request.files)}
        _jobs[request_id] = job
        task = asyncio.ensure_future(_run_merge(job, paths, tmp, req_dir, merge_name))
        handed_off = True          # tmp now belongs to the merge, which removes it
        done, _ = await asyncio.wait({task}, timeout=MERGE_REPLY_WAIT)
        if task not in done:
            # A big merge: answer now (Cloudflare cuts a request off at 100 s) and let the
            # page or CLI check on it like a running batch.
            task.add_done_callback(lambda t: t.exception())   # retrieved, so never "unhandled"
            return JSONResponse(status_code=202, content={
                "request_id": request_id, "status": "running",
                "detail": "This merge is big, so it is still running. Check on it with its "
                          "request ID; it will also appear in My Jobs when it is done."})
        try:
            summary = task.result()
        except merge_mod.MergeError as e:
            # Covers unreadable/non-JSON files too — merge.py's _load turns those into
            # a MergeError. The message is written for humans; pass it through untouched.
            raise HTTPException(status_code=400, detail=str(e))
        # The record itself can be hundreds of MB, so the reply carries its outline (the
        # sources without their requests); the files are downloaded separately.
        return {"request_id": request_id,
                "merged_id": summary["merged_id"],
                "item_count": summary["item_count"],
                "source_count": summary["source_count"],
                "record": job["record"], "receipt": job["receipt"]}
    finally:
        if not handed_off:
            shutil.rmtree(tmp, ignore_errors=True)


def _record_outline(rec: dict) -> dict:
    return merge_mod.record_outline(rec)


# Merges run in their own process: one of 100,000+ requests rehashes every request and
# reads and writes hundreds of MB, and in a thread of this process that still slowed every
# other request (Python runs one thread at a time). One at a time, so two big merges
# can't take all the memory.
_merge_pool = None
MERGE_REPLY_WAIT = float(os.environ.get("MERGE_REPLY_WAIT", "60"))   # seconds; past this the reply says it is still merging


def _merge_executor():
    global _merge_pool
    if _merge_pool is None:
        import concurrent.futures, multiprocessing
        _merge_pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    return _merge_pool


async def _run_merge(job, paths, tmp, req_dir, merge_name):
    try:
        light, receipt, summary = await asyncio.get_running_loop().run_in_executor(
            _merge_executor(), merge_mod.merge_and_file, paths, os.path.join(tmp, "out"),
            job["request_id"], job["researcher_id"], merge_name, req_dir,
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "keys", "witness_sk.mldsa87"))
    except merge_mod.MergeError as e:
        job.update(status="error", error=str(e))
        _mark_finished(job)
        raise
    except Exception as e:
        job.update(status="error", error=f"The merge failed: {e}")
        _mark_finished(job)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    job.update(_merged_job(job["request_id"], job["researcher_id"], light, receipt,
                           summary["item_count"]))
    _write_summary(req_dir, job["request_id"], _summary_of(job, light))
    _mark_finished(job)
    return summary


def _merged_job(request_id, researcher_id, outline, receipt, item_count) -> dict:
    return {
        "request_id": request_id, "type": "merged", "status": "done",
        "created_at": outline.get("created_at"), "researcher_id": researcher_id,
        "merge_name": outline.get("merge_name"), "merged_id": outline.get("merged_id"),
        "source_count": outline.get("source_count", len(outline.get("records") or {})),
        "item_count": item_count, "record": outline, "receipt": receipt,
        "signature": receipt.get("signature"), "output": None,
    }


# ── Job status + log ──────────────────────────────────────────────────────────
def _merged_summary(rec: dict) -> tuple[int, int]:
    """(source_count, item_count) of a merged record, counted from its contents so a
    record written by any version reports honestly."""
    sources = rec.get("records") or {}
    return rec.get("source_count", len(sources)), len(verify.all_items(rec))


def _job_from_record(request_id: str, researcher_id: str, rec: dict, receipt: dict) -> dict:
    """Reconstruct a _jobs-compatible dict from an on-disk record + receipt. Record kind
    comes from verify.detect_mode, the one classifier the verifier and merger also use."""
    kind = verify.detect_mode(rec)

    if kind == "merged":
        source_count, item_count = _merged_summary(rec)
        job = _merged_job(request_id, researcher_id, _record_outline(rec), receipt, item_count)
        job["source_count"] = source_count
        return job

    if kind == "batch":
        items_status: dict = {}
        for idx, it in enumerate(rec.get("items", [])):
            cid = it["custom_id"]
            items_status[cid] = {
                "custom_id": cid, "line_index": idx, "status": "done",
                "model": it.get("model"), "http_status": None, "error_message": None,
                "record": it, "output": it.get("output"),
            }
        base_idx = len(items_status)
        for idx, it in enumerate(rec.get("failed_items", [])):
            cid = it["custom_id"]
            items_status[cid] = {
                "custom_id": cid, "line_index": base_idx + idx, "status": "failed",
                "model": None, "http_status": it.get("http_status"),
                "error_message": it.get("error_message"), "record": None, "output": None,
            }
        return {
            "request_id": request_id, "type": "batch", "status": "done",
            "created_at": rec.get("created_at"), "researcher_id": researcher_id,
            "batch_name": rec.get("batch_name"), "model_default": rec.get("model_default"),
            "requested_count": rec.get("requested_count", len(items_status)),
            "completed": rec.get("item_count", 0), "failed": len(rec.get("failed_items", [])),
            "error": None, "batch_hash": rec.get("batch_hash"),
            "signature": receipt.get("signature"), "finalized_at": rec.get("finalized_at"),
            "items_status": items_status, "_api_key": None,
        }
    return {
        "request_id": request_id, "type": "single", "status": "done",
        "created_at": rec.get("timestamp"), "researcher_id": researcher_id,
        "query_name": rec.get("query_name"),
        "model": rec.get("model"), "prompt_snippet": (rec.get("prompt") or "")[:80],
        "record": rec, "receipt": receipt, "output": rec.get("output"),
    }


def _job_from_state(request_id: str, state: dict, batch_dir: str) -> dict:
    """Rebuild a _jobs-shaped dict from an interrupted batch's state.json so it can be
    recovered after a restart: done items keep their record; every item that had not
    completed becomes a 'not run' failure; job status is awaiting_finalize. Rebuilds
    _specs (incl. file bytes from files/) so the user can retry. No API key (never stored)."""
    items_status: dict = {}
    specs: dict = {}
    completed = failed = not_run = 0
    for cid, it in state.get("items", {}).items():
        idx = it.get("line_index", 0)
        if it.get("status") == "done":
            items_status[cid] = {
                "custom_id": cid, "line_index": idx, "status": "done",
                "model": it.get("model"), "http_status": None, "error_message": None,
                "record": it.get("record"), "output": it.get("output"),
            }
            completed += 1
        else:
            if it.get("status") == "failed":
                http_status, msg = it.get("http_status"), (it.get("error_message") or "failed")
            else:  # pending / running at the crash — it never actually ran
                http_status, msg = None, "Not run — interrupted by a server restart"
            items_status[cid] = {
                "custom_id": cid, "line_index": idx, "status": "failed",
                "model": it.get("model"), "http_status": http_status, "error_message": msg,
                "record": None, "output": None,
            }
            failed += 1
            if http_status is None and msg.startswith("Not run"):
                not_run += 1
        # Rebuild the spec so failed / not-run items can be retried. File bytes are loaded
        # per-item at run time (from files/ blobs), not eagerly here, to keep RAM flat.
        specs[cid] = {
            "line_index": idx, "prompt": it.get("prompt", ""), "model": it.get("model"),
            "model_params": it.get("model_params") or {},
            "pdf_mode": it.get("pdf_mode", "auto"), "file_refs": it.get("file_refs", []),
        }
    return {
        "request_id": request_id, "type": "batch", "status": "awaiting_finalize",
        "created_at": state.get("created_at"), "researcher_id": state.get("researcher_id"),
        "batch_name": state.get("batch_name"), "model_default": state.get("model_default"),
        "requested_count": state.get("requested_count", len(items_status)),
        "completed": completed, "failed": failed,
        "error": (f"The server restarted while this batch was running, so {not_run:,} request"
                  f"{'s' if not_run != 1 else ''} did not run. Retry failed runs them (your API "
                  f"key is needed again), or sign the {completed:,} finished ones as they are."
                  if not_run else None),
        "items_status": items_status, "_specs": specs, "_api_key": None,
    }


def _researcher_dirs(rid: str | None):
    """The researcher folders to search: just rid's, or (rid None) every one."""
    if not os.path.isdir(LOG_DIR):
        return []
    if rid is not None:
        if not accounts.valid_researcher_id(rid):
            return []
        d = os.path.join(LOG_DIR, rid)
        return [e for e in os.scandir(LOG_DIR) if e.is_dir() and e.name == rid] if os.path.isdir(d) else []
    return [e for e in os.scandir(LOG_DIR) if e.is_dir() and not e.name.startswith(".")]


def _own_job(request_id: str, rid: str) -> dict | None:
    """The job with this id if it belongs to rid, else None. Someone else's run looks
    exactly like one that doesn't exist, so its id isn't confirmed either."""
    job = _jobs.get(request_id)
    if job is None and request_id in _disk_jobs:
        _disk_jobs.move_to_end(request_id)
        job = _disk_jobs[request_id]
    if job is not None:
        return job if job.get("researcher_id") == rid else None
    job = _load_job_from_disk(request_id, rid)
    return job if job is not None and job.get("researcher_id") == rid else None


def _load_job_from_disk(request_id: str, rid: str | None = None) -> dict | None:
    """Reopen a finished request by id: logs/<researcher>/<request_id>_record.json
    (+ _receipt.json). Single vs batch is detected from the record's contents, so both
    survive a restart. Caches the reconstructed job so subsequent lookups are free.
    With rid, only that researcher's folder is searched."""
    for researcher in _researcher_dirs(rid):
        for sub in os.scandir(researcher.path):
            # The folder is named <request_id> or <batch_name>_<request_id>.
            if not sub.is_dir() or not (sub.name == request_id
                                        or sub.name.endswith(f"_{request_id}")):
                continue
            rec_path = os.path.join(sub.path, f"{request_id}_record.json")
            state_path = os.path.join(sub.path, f"{request_id}_state.json")
            try:
                if os.path.exists(rec_path):
                    with open(rec_path) as f:
                        rec = json.load(f)
                    receipt = {}
                    rcpt_path = os.path.join(sub.path, f"{request_id}_receipt.json")
                    if os.path.exists(rcpt_path):
                        with open(rcpt_path) as f:
                            receipt = json.load(f)
                    job = _job_from_record(request_id, rec.get("researcher_id", researcher.name),
                                           rec, receipt)
                    del rec
                    if job.get("type") == "batch":
                        _lighten_batch(job)
                    # A finished run: cache a few, so a repeat lookup is instant without
                    # every run ever opened staying in memory.
                    _disk_jobs[request_id] = job
                    while len(_disk_jobs) > DISK_JOB_CACHE_SIZE:
                        _disk_jobs.popitem(last=False)
                    return job
                elif os.path.exists(state_path):
                    # An interrupted batch (no signed record yet): recover it as
                    # awaiting_finalize so it can be finalized or retried after a restart.
                    state = _read_batch_state(state_path)
                    if not state.get("researcher_id"):
                        state["researcher_id"] = researcher.name
                    job = _job_from_state(request_id, state, sub.path)
                else:
                    continue
                _jobs[request_id] = job   # live again: it can be signed or retried
                return job
            except Exception:
                continue
    return None


@app.get("/api/job/{request_id}")
async def get_job(request_id: str, rid: str = Depends(current_researcher)):
    _evict_finished()
    job = _own_job(request_id, rid)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found. The server may have been restarted while this job was still running.")
    return _public_job(job)


def _record_name(rec: dict) -> str:
    """The label stored on a record, whichever kind it is, lowercased for matching."""
    return (rec.get("batch_name") or rec.get("query_name")
            or rec.get("merge_name") or "").strip().lower()


def _unsigned_batch_meta(entry, inside) -> dict | None:
    """request_id, batch_name and created_at of an unsigned batch's folder, if it is one."""
    for e in inside:
        if e.name.endswith("_meta.json"):
            try:
                with open(e.path) as f:
                    return json.load(f)
            except (OSError, ValueError):
                return None
    for e in inside:
        if e.name.endswith("_state.json"):
            try:
                st = _read_batch_state(e.path)
            except (OSError, ValueError):
                return None
            m = {k: st.get(k) for k in ("request_id", "batch_name", "created_at", "model_default",
                                        "requested_count")}
            items = st.get("items", {})
            m["completed"] = sum(1 for v in items.values() if v.get("status") == "done")
            m["failed"] = len(items) - m["completed"]
            try:   # write the meta file now, so this full read happens only once
                _write_json_atomic(os.path.join(entry.path, f"{m['request_id']}_meta.json"), m)
            except OSError:
                pass
            return m
    return None


def _jobs_named(key: str, rid: str) -> list[tuple[str, str]]:
    """Every one of rid's jobs whose name matches `key`, as (sort_key, request_id),
    newest last. Only rid's own runs are searched, so a common name like "reviews"
    never reaches anyone else's. Names are not unique even then, so callers decide
    whether to take the newest or refuse the ambiguity."""
    found: dict[str, str] = {}      # request_id -> sort_key, deduped across memory+disk

    for j in _jobs.values():
        if _record_name(j) == key and j.get("request_id") and j.get("researcher_id") == rid:
            found[j["request_id"]] = j.get("created_at") or ""

    for researcher in _researcher_dirs(rid):
        for entry in os.scandir(researcher.path):
            # A record lives in its own per-request folder; the earliest runs wrote
            # it flat in the researcher folder, so both layouts are searched.
            if entry.is_dir():
                try:
                    inside = [e for e in os.scandir(entry.path) if e.is_file()]
                except OSError:
                    continue
                candidates = [e for e in inside if e.name.endswith("_record.json")]
                if not candidates:
                    # Not signed yet (waiting to be signed or retried, maybe after a
                    # restart): matched by the name in its small meta file, or, for one
                    # saved before those existed, its resume state when the folder name fits.
                    m = _unsigned_batch_meta(entry, inside)
                    if m and (m.get("batch_name") or "").strip().lower() == key and m.get("request_id"):
                        found.setdefault(m["request_id"], m.get("created_at") or "")
                    continue
            elif entry.is_file() and entry.name.endswith("_record.json"):
                candidates = [entry]
            else:
                continue
            for cand in candidates:
                # The small summary file beside the record, not the record itself: a big
                # batch's record is tens of MB, and this runs for every lookup by name.
                summ = _disk_summary(os.path.dirname(cand.path), cand.path, researcher.name)
                if not summ or summ.get("name_key") != key:
                    continue
                found.setdefault(summ["request_id"], summ.get("sort_key") or "")

    return sorted(((sk, r_id) for r_id, sk in found.items()))


def _resolve_job(identifier: str, rid: str) -> dict | None:
    """Find a job by request_id first, then by name (case-insensitive). A duplicated
    name resolves to the NEWEST match — a convenience that is fine here because this
    only ever reads. Merging must not guess like this; see _resolve_for_merge."""
    job = _own_job(identifier, rid)
    if job is not None:
        return job

    key = identifier.strip().lower()
    if not key:
        return None
    matches = _jobs_named(key, rid)
    if not matches:
        return None
    return _own_job(matches[-1][1], rid)


@app.get("/api/resolve-job")
async def resolve_job(q: str = "", rid: str = Depends(current_researcher)):
    """Look up a job by request_id, batch name, or query name — the 'Check a Job' box."""
    q = q.strip()
    if not q:
        raise HTTPException(status_code=400, detail="Enter a Request ID, or a batch, query, or merge name.")
    job = _resolve_job(q, rid)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail=f"No job found for '{q}'. Use a Request ID, or a batch, query, or merge name.")
    out = _public_job(job)
    # Looked up by a name, not an id: say which other runs share it, newest last, so
    # a client that is about to act on the run can refuse instead of guessing.
    if q != job.get("request_id"):
        out["same_name"] = [r_id for _, r_id in _jobs_named(q.lower(), rid)]
    return out


def _job_summary(job: dict) -> dict:
    """Compact, frontend-safe one-line view of a job (no api_key, no heavy state)."""
    s = {
        "request_id": job.get("request_id"),
        "type": job.get("type"),
        "status": job.get("status"),
        "created_at": job.get("created_at"),
    }
    if job.get("type") == "batch":
        s.update({
            "batch_name": job.get("batch_name"),
            "model": job.get("model_default"),
            "requested_count": job.get("requested_count"),
            "completed": job.get("completed"),
            "failed": job.get("failed"),
        })
    elif job.get("type") == "merged":
        s.update({
            "merge_name": job.get("merge_name"),
            "merged_id": job.get("merged_id"),
            "source_count": job.get("source_count"),
            "item_count": job.get("item_count"),
        })
    else:
        s.update({"query_name": job.get("query_name"), "model": job.get("model"),
                  "prompt_snippet": job.get("prompt_snippet")})
    return s


@app.get("/api/jobs")
async def list_jobs(researcher_id: str = "", rid: str = Depends(current_researcher)):
    """All of the signed-in researcher's jobs: live ones from memory plus finalized
    batches on disk (which survive a server restart). Newest first."""
    _same_researcher(researcher_id, rid)
    researcher_id = rid
    _evict_finished()

    summaries: dict[str, dict] = {}        # keyed by request_id
    for job in _jobs.values():
        if job.get("researcher_id") == researcher_id:
            summaries[job["request_id"]] = _job_summary(job)

    researcher_dir = os.path.join(LOG_DIR, researcher_id)
    if os.path.isdir(researcher_dir):
        for sub in os.scandir(researcher_dir):
            # Every finished request is a folder holding <request_id>_record.json, and a
            # small <request_id>_summary.json that this reads instead of the record.
            if not sub.is_dir():
                continue
            entries = list(os.scandir(sub.path))
            recs = [e for e in entries if e.is_file() and e.name.endswith("_record.json")]
            if not recs:
                # No signed record yet: an interrupted batch, listed from its small meta
                # file (or, for one saved before those existed, its resume state).
                m = _unsigned_batch_meta(sub, [e for e in entries if e.is_file()])
                if not m:
                    continue
                req = m.get("request_id")
                if not req or req in summaries:
                    continue
                summaries[req] = {
                    "request_id": req, "type": "batch", "status": "awaiting_finalize",
                    "created_at": m.get("created_at"), "batch_name": m.get("batch_name"),
                    "model": m.get("model_default"),
                    "requested_count": m.get("requested_count"),
                    "completed": m.get("completed"),
                    "failed": (m.get("requested_count") or 0) - (m.get("completed") or 0),
                }
                continue
            summ = _disk_summary(sub.path, recs[0].path, researcher_id)
            if not summ or summ["request_id"] in summaries:
                continue               # the live in-memory copy already covers it
            summaries[summ["request_id"]] = {k: v for k, v in summ.items()
                                             if k not in ("name_key", "sort_key")}

    return sorted(summaries.values(), key=lambda s: s.get("created_at") or "", reverse=True)


