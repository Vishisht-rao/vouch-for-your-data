#!/usr/bin/env python3
"""
Command-line client for the LLM Provenance Logger.

This is a thin HTTP client for a RUNNING server (start it with `uvicorn main:app`,
or point --server at wherever it is hosted). The server does all the real work —
LLM calls, hashing, ML-DSA-87 signing, disk writes — so this client never
re-implements any provenance logic.

    python cli.py query  --model openai/gpt-5.4-nano --prompt "Summarize this." --files paper.pdf
    python cli.py query  --model openai/gpt-5.4-nano --prompt-file question.txt --files paper.pdf
    python cli.py batch  --model openai/gpt-5.4-nano --prompt-file review.txt --files *.pdf --batch-name run1
    python cli.py batch  --model openai/gpt-5.4-nano --prompt "Review this." --files papers/ drafts/
    python cli.py batch  --jsonl requests.jsonl --files a.pdf b.pdf --model openai/gpt-5.4-nano
    python cli.py status   <request-id-or-name>
    python cli.py jobs    --researcher-id alice
    python cli.py merge   --jobs reviews paper-summary --merge-name q3-analysis -o ./results
    python cli.py retry    <request-id-or-batch-name> --pdf-mode text
    python cli.py finalize <request-id-or-batch-name>
    python cli.py cancel   <request-id-or-batch-name>
    python cli.py download <request-id-or-name> -o some/dir/
    python cli.py results  <request-id-or-name> -o answers.csv

A single `query` blocks, prints a preview of the answer (--full-output for all of it),
and auto-saves the record + receipt — which hold the complete text — to
./logs/<researcher_id>/ (-o DIR to change, --no-save to skip). A `batch` runs in the
BACKGROUND: it just prints a request_id — check it with `status`, and pull the files
with `download` once it's done. `merge` combines several finished runs into one new
signed record, which is itself saved and listed like any other run. To verify results
run verify.py, a standalone tool.

Credentials (never printed, never written to disk):
    --api-key       or  $OPENROUTER_API_KEY
    --researcher-id or  $RESEARCHER_ID
    --password      or  $PROVENANCE_PASSWORD   (prefer the env var; a flag shows up in `ps`)
    --server        or  $PROVENANCE_SERVER     (default http://localhost:8000)

Every command signs in with the Researcher ID and password and only ever sees that
researcher's runs. Make an ID once with `register` (it emails a code to confirm the
recovery address), or `register --no-verify` to skip the code, for an AI agent making its
own IDs. A forgotten password is reset with `reset-password`.
"""

import argparse
import base64
import csv
import difflib
import getpass
import json
import mimetypes
import os
import re
import sys
import unicodedata
import time

import httpx

# How the printed hints spell a command, so they can be pasted straight back in.
PROG = "python cli.py"
DEFAULT_SERVER = os.environ.get("PROVENANCE_SERVER", "http://localhost:8000")

# When a batch's files exceed this in aggregate, they're uploaded in size-bounded
# chunks to a staging endpoint first, so no single request exceeds an upstream
# proxy's body limit (Cloudflare's is 100 MB). Override with PROVENANCE_UPLOAD_LIMIT_MB.
UPLOAD_CHUNK_LIMIT = int(os.environ.get("PROVENANCE_UPLOAD_LIMIT_MB", "80")) * 1024 * 1024
POLL_INTERVAL = 1.5
# A single query's answer is shown as a preview, not in full: a long one would push the
# provenance block off the top of the terminal. Whatever exceeds either bound is cut, and
# --full-output prints everything. The complete text is always in the saved record.
OUTPUT_PREVIEW_LINES = 10
OUTPUT_PREVIEW_CHARS = 1200
PDF_MODES = ["auto", "cloudflare", "mistral", "text", "native"]
TERMINAL_SINGLE = {"done", "error"}
TERMINAL_BATCH = {"done", "awaiting_finalize", "error"}


# ── small helpers ─────────────────────────────────────────────────────────────
def _die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


SIGN_IN_HELP = (f"Set RESEARCHER_ID and PROVENANCE_PASSWORD in this terminal. If you don't have "
                f"a Researcher ID yet, make one with {PROG} register, and if you forgot the "
                f"password, reset it with {PROG} reset-password.")


def _credentials(args):
    rid = getattr(args, "researcher_id", None) or os.environ.get("RESEARCHER_ID")
    pw = getattr(args, "password", None) or os.environ.get("PROVENANCE_PASSWORD")
    if not rid or not pw:
        _die(f"Not signed in. {SIGN_IN_HELP}")
    return rid, pw


# Requests that are safe to send again when the connection drops before the reply comes
# back: reads, and the actions that do nothing new the second time (an upload part is
# stored once, signing a signed batch just returns it). Submitting a batch or a prompt
# is not here, since sending it twice could run it twice.
# Asking for a sign-in code again is safe too: if the first request did arrive, the server
# answers that a code was just sent.
_SAFE_TO_RESEND = re.compile(r"^/api/(login|whoami|check-key|batch-uploads|account/exists|"
                             r"account/code|batch/[^/]+/(finalize|cancel))$")
_RESEND_WAITS = [2, 5, 10, 20, 30]


class _Client(httpx.Client):
    """httpx.Client that rides out a brief network problem (a dropped connection, a busy
    Wi-Fi, the server restarting) by trying again, saying so, instead of giving up."""

    def send(self, request, **kwargs):
        safe = request.method in ("GET", "HEAD") or bool(_SAFE_TO_RESEND.match(request.url.path))
        for attempt, wait in enumerate([0] + _RESEND_WAITS):
            if wait:
                sys.stderr.write(f"\n  connection problem ({problem}); trying again in {wait} s "
                                 f"({attempt} of {len(_RESEND_WAITS)})\n")
                time.sleep(wait)
            try:
                r = super().send(request, **kwargs)
            except httpx.TransportError as e:
                if not safe or attempt == len(_RESEND_WAITS):
                    raise
                problem = str(e) or type(e).__name__
                continue
            if safe and r.status_code in (502, 503, 504, 524) and attempt < len(_RESEND_WAITS):
                problem = f"the server answered {r.status_code}"
                r.close()
                continue
            return r


def _client(args, signed_in=True):
    """An HTTP client for the server. Signed in (the default), it sends the Researcher ID
    and password with every request, which is what every command except register and
    reset-password needs."""
    auth = _credentials(args) if signed_in else None
    return _Client(base_url=args.server, timeout=300.0, auth=auth)


def _api_error(resp):
    try:
        detail = resp.json().get("detail")
    except Exception:
        detail = None
    if not detail:
        # Not our server's JSON: usually Cloudflare in front of it, which answers in HTML.
        detail = {
            413: "The server's connection refused this upload because one request was over "
                 "100 MB. Please report this, since the tool should have split it up.",
            502: "The server is not reachable right now (it may be restarting). Try again in a minute.",
            503: "The server is not reachable right now (it may be restarting). Try again in a minute.",
            504: "The server took too long to answer. Check whether the request went through "
                 f"with {PROG} jobs before trying again.",
            524: "The server took too long to answer. Check whether the request went through "
                 f"with {PROG} jobs before trying again.",
        }.get(resp.status_code) or f"HTTP {resp.status_code}: {resp.text[:200]}"
    if resp.status_code == 401:
        detail += f"\n{SIGN_IN_HELP}"
    return detail


def _need(value, envvar, what):
    v = value or os.environ.get(envvar)
    if not v:
        _die(f"{what} is required — pass the flag or set ${envvar}")
    return v


def _read_prompt(prompt, prompt_file):
    """Prompt text from --prompt, from --prompt-file, or from stdin (--prompt-file -)."""
    if prompt_file == "-":
        return sys.stdin.read()
    if prompt_file:
        with open(prompt_file, encoding="utf-8") as f:
            return f.read()
    return prompt


def _parse_param_pairs(pairs):
    """Turn ['name=value', ...] (from repeated --param) into a dict. Each value is
    parsed as JSON when possible, so numbers, booleans, and JSON arrays/objects come
    through with the right type (e.g. seed=42 -> int, stop='["\\n"]' -> list); if it
    is not valid JSON it is kept as a plain string (e.g. stop=END)."""
    out = {}
    for item in pairs or []:
        name, sep, raw = item.partition("=")
        name = name.strip()
        if not sep or not name:
            _die(f"--param must be name=value (got {item!r})")
        try:
            out[name] = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            out[name] = raw
    return out


def _model_params(args):
    """Everything the model call should receive beyond model+prompt. --temperature /
    --max-tokens are convenience shortcuts; --param name=value reaches ANY OpenRouter
    parameter and wins over the shortcuts on conflict."""
    p = {}
    if getattr(args, "temperature", None) is not None:
        p["temperature"] = args.temperature
    if getattr(args, "max_tokens", None) is not None:
        p["max_tokens"] = args.max_tokens
    p.update(_parse_param_pairs(getattr(args, "param", None)))
    return p


def _expand_paths(paths):
    """Turn --files / --records arguments into a list of files. A folder stands for every
    file directly inside it (not its subfolders, and not hidden files like .DS_Store), so
    `--files papers/ reviews/` works without a glob. The same file named twice, by a
    folder and a glob say, is only sent once."""
    out, seen = [], set()
    for p in paths or []:
        if os.path.isdir(p):
            inside = sorted(os.path.join(p, n) for n in os.listdir(p) if not n.startswith("."))
            found = [f for f in inside if os.path.isfile(f)]
            if not found:
                _die(f"the folder {p} has no files in it")
        elif os.path.isfile(p):
            found = [p]
        else:
            _die(f"file not found: {p}")
        for f in found:
            real = os.path.realpath(f)
            if real not in seen:
                seen.add(real)
                out.append(f)
    return out


def _name_key(name):
    """How the server matches a JSONL line's file name to a file: case-insensitive, and
    with an accented letter the same whether it is stored as one character or two."""
    return unicodedata.normalize("NFC", name).lower()


def _check_jsonl_before_upload(jsonl_bytes, files):
    """Check the JSONL here, before anything is uploaded: a typo in one file name used to
    surface only after every file had gone up, which for a few GB of PDFs is a long wait."""
    have = {_name_key(os.path.basename(f)) for f in files}
    bad_json, missing, models = [], [], set()
    # The same reading the server does: UTF-8, or else the Windows encoding Excel and
    # Notepad use. Only a file that is neither is refused.
    try:
        text = jsonl_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = jsonl_bytes.decode("cp1252")
        except UnicodeDecodeError:
            _die("The tool can't read the text in this JSONL file. Open it in a text editor and "
                 "save it again. In the save window, pick \"UTF-8\" if your editor asks which "
                 "encoding to use. Nothing was uploaded.")
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            bad_json.append(f"line {n}: {e.msg}")
            continue
        if not isinstance(obj, dict):
            bad_json.append(f"line {n}: each line must be a JSON object")
            continue
        if obj.get("model"):
            models.add(str(obj["model"]))
        for ref in obj.get("files") or []:
            if _name_key(os.path.basename(str(ref))) not in have:
                missing.append((n, obj.get("custom_id"), str(ref)))
    if bad_json:
        _die(f"The JSONL has {len(bad_json):,} line(s) that are not valid JSON, so nothing was "
             f"uploaded. First: " + "; ".join(bad_json[:3]) + ". Each line must be one JSON "
             'object, like {"custom_id": "q1", "prompt": "Summarize this.", "files": ["paper1.pdf"]}. '
             "A CSV or spreadsheet export won't work as it is.")
    if missing:
        shown = "\n".join(f"  line {n}{f' ({cid})' if cid else ''}: {ref}" for n, cid, ref in missing[:5])
        more = f"\n  …and {len(missing) - 5:,} more" if len(missing) > 5 else ""
        _die(f"{len(missing):,} file name(s) in the JSONL match none of the files you gave, so "
             f"nothing was uploaded:\n{shown}{more}\nCheck the spelling, or add the missing files "
             f"with --files.")
    return models


def _check_models(models):
    """Stop before submitting when a model isn't on OpenRouter, the way the website does,
    with the closest real names. Skipped if OpenRouter's public model list can't be read."""
    models = {m for m in models if m}
    if not models:
        return
    try:
        r = httpx.get("https://openrouter.ai/api/v1/models", timeout=15)
        known = {m["id"] for m in r.json()["data"]}
    except Exception:
        return
    for m in sorted(models - known):
        # A name without its provider ("gpt-5" for "openai/gpt-5") first, then near spellings.
        close = sorted(k for k in known if k.endswith("/" + m))[:3] or \
            difflib.get_close_matches(m, sorted(known), n=3, cutoff=0.6)
        hint = f" Did you mean {' or '.join(close)}?" if close else ""
        _die(f"{m!r} is not a model on OpenRouter.{hint} Model IDs are listed at "
             f"https://openrouter.ai/models. Nothing was submitted.")


def _refuse_same_names(files):
    """A batch matches files by name alone, so two different files with the same name
    (papers/paper1.pdf and drafts/paper1.pdf) can't go in one batch. Catch it here, with
    both paths in the message, rather than after uploading everything."""
    by_name = {}
    for f in files:
        key = _name_key(os.path.basename(f))
        if key in by_name:
            _die(f"{by_name[key]} and {f} have the same name. A batch matches files by name, "
                 f"so rename one of them and try again.")
        by_name[key] = f


def _file_attachment(path):
    with open(path, "rb") as f:
        data = f.read()
    name = os.path.basename(path)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {"filename": name, "mime_type": mime,
            "data_b64": base64.b64encode(data).decode("ascii")}


def _upload_tuple(field, path):
    with open(path, "rb") as f:
        data = f.read()
    name = os.path.basename(path)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return (field, (name, data, mime))


def _chunk_by_size(paths, limit):
    """Group file paths so each group's total size stays <= limit. A single file
    bigger than the limit ends up alone in its own group."""
    group, size = [], 0
    for p in paths:
        s = os.path.getsize(p)
        if group and size + s > limit:
            yield group
            group, size = [], 0
        group.append(p)
        size += s
    if group:
        yield group


def _stage_files_in_chunks(c, files, jsonl_path=None):
    """Upload files (and, when it is too big to send with the batch, the JSONL) to
    /api/batch-uploads in requests of at most UPLOAD_CHUNK_LIMIT, threading the
    upload_session across calls. A single file over the limit goes in numbered pieces
    that the server joins back together. Returns the session id for batch-query."""
    small = [p for p in files if os.path.getsize(p) <= UPLOAD_CHUNK_LIMIT]
    big = [p for p in files if os.path.getsize(p) > UPLOAD_CHUNK_LIMIT]
    total_bytes = sum(os.path.getsize(p) for p in files) + (os.path.getsize(jsonl_path) if jsonl_path else 0)
    state = {"session": "", "sent": 0, "files": 0}
    mb = lambda b: f"{b / 1e6:,.1f}"

    started = time.time()

    def show():
        secs, sent = time.time() - started, state["sent"]
        left = ""
        if secs > 5 and 0 < sent < total_bytes:
            rest = (total_bytes - sent) / (sent / secs)
            left = ", under a minute left" if rest < 60 else f", about {round(rest / 60)} min left"
        sys.stderr.write(f"\r  uploading: {mb(sent)} of {mb(total_bytes)} MB sent, "
                         f"{state['files']:,} of {len(files):,} files done{left}   ")
        sys.stderr.flush()

    def post(data, uploads):
        if state["session"]:
            data = {**data, "upload_session": state["session"]}
        r = c.post("/api/batch-uploads", data=data, files=uploads)
        if r.status_code != 200:
            sys.stderr.write("\n")
            _die(_api_error(r))
        state["session"] = r.json()["upload_session"]

    def send_in_pieces(path, is_jsonl):
        size, index, name = os.path.getsize(path), 0, os.path.basename(path)
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(UPLOAD_CHUNK_LIMIT)
                last = fh.tell() >= size
                post({"piece_of": name, "piece_index": str(index), "piece_last": str(last).lower(),
                      "piece_is_jsonl": str(is_jsonl).lower()},
                     [("piece", (name, chunk, "application/octet-stream"))])
                state["sent"] += len(chunk); index += 1
                show()
                if last:
                    break

    show()
    if jsonl_path:
        send_in_pieces(jsonl_path, True)
    for group in _chunk_by_size(small, UPLOAD_CHUNK_LIMIT):
        post({}, [_upload_tuple("files", p) for p in group])
        state["sent"] += sum(os.path.getsize(p) for p in group); state["files"] += len(group)
        show()
    for p in big:
        send_in_pieces(p, False)
        state["files"] += 1
        show()
    sys.stderr.write("\n")
    return state["session"]


# ── progress + rendering ──────────────────────────────────────────────────────
def _progress(job):
    """Live one-liner on stderr, so stdout stays clean for --json / piping."""
    if job.get("type") == "batch":
        msg = (f"  {job.get('status')}: {job.get('completed', 0)}/"
               f"{job.get('requested_count', '?')} done, {job.get('failed', 0)} failed")
    else:
        msg = f"  {job.get('status')}…"
    sys.stderr.write("\r" + msg + " " * 10)
    sys.stderr.flush()


def _progress_clear():
    sys.stderr.write("\r" + " " * 72 + "\r")
    sys.stderr.flush()


def _terminal(job):
    return TERMINAL_BATCH if job.get("type") == "batch" else TERMINAL_SINGLE


def _poll(args, request_id):
    """GET /api/job/{id} until it reaches a terminal state; return the job dict."""
    with _client(args) as c:
        while True:
            r = c.get(f"/api/job/{request_id}")
            if r.status_code == 404:
                _progress_clear()
                _die(f"job {request_id} not found — the server may have been restarted mid-run")
            if r.status_code != 200:
                _progress_clear()
                _die(_api_error(r))
            job = r.json()
            _progress(job)
            if job.get("status") in _terminal(job):
                _progress_clear()
                return job
            time.sleep(POLL_INTERVAL)


def _print_output(text, full, where):
    """Print the model's answer, trimmed to a preview unless `full`. `where` completes the
    sentence telling the reader where to find the rest."""
    lines = text.split("\n")
    if full or (len(lines) <= OUTPUT_PREVIEW_LINES and len(text) <= OUTPUT_PREVIEW_CHARS):
        print("=== Output ===")
        print(text)
        return
    head = "\n".join(lines[:OUTPUT_PREVIEW_LINES])
    if len(head) > OUTPUT_PREVIEW_CHARS:
        head = head[:OUTPUT_PREVIEW_CHARS].rstrip()
    n = len(lines)
    print(f"=== Output (preview: {n:,} line{'' if n == 1 else 's'}, "
          f"{len(text):,} characters) ===")
    print(head)
    print(f"\n  [shortened — {where}]")


def _render_single(job, full=False, saving=True):
    st = job.get("status")
    if st in ("pending", "running"):
        print(f"status: {st} (still running) — request_id={job.get('request_id')}")
        return
    if st == "error":
        _die(f"Query failed: {job.get('error')}")
    rec = job.get("record") or {}
    receipt = job.get("receipt") or {}
    where = ("the full answer is in the saved record file listed below, "
             "or re-run with --full-output" if saving else
             f"re-run with --full-output, or get the record with "
             f"{PROG} download {job.get('request_id')}")
    _print_output(job.get("output") or "", full, where)
    print("\n=== Provenance ===")
    name = job.get("query_name") or rec.get("query_name")
    if name:
        print(f"  query name: {name}")
    print(f"  request id: {job.get('request_id') or rec.get('request_id')}")
    print(f"  model     : {rec.get('model')}")
    print(f"  hash      : {rec.get('hash')}")
    if receipt.get("signature"):
        print(f"  signature : {_short_sig(receipt['signature'])}")
    else:
        print("  signature : MISSING — this result is UNSIGNED (the server has no signing")
        print("              key) and cannot be verified. Ask whoever runs the server to")
        print("              set up a signing key before relying on the output.")


def _short_sig(sig):
    """An ML-DSA-87 signature is 4,627 bytes, far too long to print. Show its start; the
    whole signature is in the receipt file."""
    if len(sig) <= 64:
        return sig
    return f"{sig[:32]}… (ML-DSA-87, {len(sig) // 2:,} bytes, all of it is in the receipt)"


def _render_merged(job):
    rec = job.get("record") or {}
    print(f"=== Merged {job.get('merge_name') or rec.get('merged_id') or ''} ===".replace("  ", " "))
    print(f"  request id: {job.get('request_id')}")
    print(f"  merged id : {rec.get('merged_id') or job.get('merged_id')}")
    print(f"  sources   : {job.get('source_count')} record(s), "
          f"{job.get('item_count')} LLM request(s)")
    print(f"  hash      : {rec.get('merged_hash')}")
    sig = (job.get("receipt") or {}).get("signature") or job.get("signature")
    if sig:
        print(f"  signature : {_short_sig(sig)}")
    else:
        print("  signature : MISSING — this merge is UNSIGNED and cannot be verified.")


def _render_batch(job):
    title = job.get("batch_name") or job.get("request_id")
    print(f"=== Batch {title} ===")
    print(f"  status    : {job.get('status')}")
    print(f"  request id: {job.get('request_id')}")
    print(f"  progress  : {job.get('completed')}/{job.get('requested_count')} done, "
          f"{job.get('failed')} failed")
    if job.get("error"):
        print(f"  note      : {job['error']}")
    if job.get("signed"):
        print("  signed    : yes")
    elif job.get("status") == "done":
        print("  signed    : NO — this batch is UNSIGNED (the server has no signing key)")
        print("              and cannot be verified. Ask whoever runs the server to set up")
        print("              a signing key before relying on the output.")
    failed = [it for it in job.get("items", []) if it.get("status") == "failed"]
    if failed:
        total = job.get("failed") or len(failed)
        if total > len(failed):      # a big batch's status lists only the first few hundred
            print(f"  failures (the first {len(failed):,} of {total:,}; retry runs all of them):")
        else:
            print("  failures:")
        for it in failed:
            msg = it.get("error_message") or ""
            hs = it.get("http_status")
            if msg.lower().startswith("aborted") or "cancel" in msg.lower():
                tag = "[not run] "        # cancelled/aborted before it ran
            else:
                tag = f"[{hs}] " if hs is not None else ""
            print(f"    - {it['custom_id']}: {tag}{msg}")


# ── saving files locally (client side) ───────────────────────────────────────
def _safe_name(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", (s or "").strip()).strip("-")[:80]


def _resolve_id(args, identifier, acting):
    """A request id, batch name, query name, or merge name -> a request id. When a name
    belongs to more than one run, reading (`acting` False) takes the newest and says so,
    but changing a run (retry, finalize, cancel) refuses rather than guess."""
    with _client(args) as c:
        r = c.get("/api/resolve-job", params={"q": identifier})
    if r.status_code != 200:
        _die(_api_error(r))
    job = r.json()
    others = job.get("same_name") or []
    if len(others) > 1:
        ids = ", ".join(others)
        if acting:
            _die(f"{len(others)} runs are called {identifier!r} ({ids}). Use the request id "
                 f"of the one you mean.")
        print(f"note: {len(others)} runs are called {identifier!r}, so this is the newest one, "
              f"{job['request_id']}. For another, use its request id ({ids}).",
              file=sys.stderr)
    return job["request_id"]


def _save_locally(args, request_id, out_dir=None):
    """Fetch the finished request's record + receipt and write them into a per-request
    folder, <name>_<request_id> (or just <request_id>), under out_dir, or under
    ./logs/<researcher_id>/ by default (the CLIENT's working directory). The two files
    are called <name>_record.json and <name>_receipt.json, falling back to the request
    id when the run has no name."""
    with _client(args) as c:
        info = c.get(f"/api/job/{request_id}")
        if info.status_code != 200:
            _die(_api_error(info))
        job = info.json()
        req = job.get("request_id") or request_id
        # Mirror the server's folder naming: <name>_<request_id>, where the name is the
        # batch name, query name, or merge name, whichever kind of run this is.
        rec = job.get("record") or {}
        name = _safe_name(job.get("batch_name") or job.get("query_name") or job.get("merge_name")
                          or rec.get("batch_name") or rec.get("query_name") or rec.get("merge_name"))
        folder = f"{name}_{req}" if name else req
        base = out_dir or os.path.join("logs", job.get("researcher_id") or "")
        dest = os.path.join(base, folder)
        os.makedirs(dest, exist_ok=True)
        stem = name or req
        rec_path = os.path.join(dest, f"{stem}_record.json")
        rcpt_path = os.path.join(dest, f"{stem}_receipt.json")
        # Stream each file to disk as the server stores it: a big record is hundreds of MB.
        for which, path in (("record", rec_path), ("receipt", rcpt_path)):
            with c.stream("GET", f"/api/job/{req}/{which}.json") as r:
                if r.status_code != 200:
                    r.read()
                    _die(_api_error(r))
                with open(path + ".part", "wb") as fh:
                    for chunk in r.iter_bytes():
                        fh.write(chunk)
            os.replace(path + ".part", path)
    return rec_path, rcpt_path


def _maybe_autosave(args, request_id):
    """Autosave is on by default (--no-save opts out). Saves into --out-dir if given,
    else ./logs/<researcher_id>/. On save, print the CLIENT-side location; when off,
    print nothing about saving."""
    if not getattr(args, "save", True):
        return
    rec_path, rcpt_path = _save_locally(args, request_id, out_dir=getattr(args, "out_dir", None))
    print(f"  saved     : {os.path.dirname(rec_path)}/  "
          f"({os.path.basename(rec_path)} + {os.path.basename(rcpt_path)})")


# ── commands ──────────────────────────────────────────────────────────────────
def cmd_query(args):
    api_key = _need(args.api_key, "OPENROUTER_API_KEY", "API key")
    rid = _credentials(args)[0]
    prompt = _read_prompt(args.prompt, args.prompt_file)
    if not prompt or not prompt.strip():
        _die("a prompt is required — pass --prompt, --prompt-file FILE, or --prompt-file - (stdin)")
    _check_models({args.model})
    paths = _expand_paths(args.files)
    # Small files go inside the request. Bigger ones are sent first in parts (the connection
    # refuses requests over 100 MB), with the MB-sent line showing, like a batch's files.
    staged = ""
    if sum(os.path.getsize(p) for p in paths) > 20 * 1024 * 1024:
        with _client(args) as c:
            staged = _stage_files_in_chunks(c, paths)
        paths = []

    body = {
        "api_key": api_key,
        "researcher_id": rid,
        "model": args.model,
        "model_params": _model_params(args),
        "prompt": prompt,
        "files": [_file_attachment(p) for p in paths],
        "upload_session": staged,
        "pdf_mode": getattr(args, "pdf_mode", "auto"),
        "query_name": args.query_name or "",
    }
    with _client(args) as c:
        r = c.post("/api/query", json=body)
    if r.status_code != 200:
        _die(_api_error(r))
    request_id = r.json()["request_id"]
    print(f"request_id: {request_id}", file=sys.stderr)
    job = _poll(args, request_id)
    if args.json:
        _print_query_json(args, job, request_id)
        return
    _render_single(job, full=args.full_output, saving=getattr(args, "save", True))
    if job.get("status") == "done":
        _maybe_autosave(args, request_id)


def _print_query_json(args, job, request_id):
    """query --json: one JSON object on stdout, for scripts and coding agents. The
    record and receipt are still saved unless --no-save, and their paths are included."""
    rec = job.get("record") or {}
    out = {"request_id": request_id, "query_name": job.get("query_name") or rec.get("query_name"),
           "status": job.get("status"), "model": rec.get("model"), "output": job.get("output"),
           "hash": rec.get("hash"), "signed": bool((job.get("receipt") or {}).get("signature")),
           "error": job.get("error"), "record_path": None, "receipt_path": None}
    if job.get("status") == "done" and getattr(args, "save", True):
        out["record_path"], out["receipt_path"] = _save_locally(
            args, request_id, out_dir=getattr(args, "out_dir", None))
    print(json.dumps(out, indent=2))
    if job.get("status") != "done":
        sys.exit(1)


def _build_helper_jsonl(prompt, files):
    """'Same prompt for every file' — one request per file, custom_id = file stem."""
    lines, used = [], set()
    for p in files:
        stem = os.path.splitext(os.path.basename(p))[0] or "item"
        cid, i = stem, 2
        while cid in used:
            cid, i = f"{stem}-{i}", i + 1
        used.add(cid)
        lines.append(json.dumps({"custom_id": cid, "prompt": prompt,
                                 "files": [os.path.basename(p)]}))
    return ("\n".join(lines) + "\n").encode("utf-8")


def cmd_batch(args):
    api_key = _need(args.api_key, "OPENROUTER_API_KEY", "API key")
    rid = _credentials(args)[0]
    files = _expand_paths(args.files)
    _refuse_same_names(files)

    if args.jsonl:
        if not os.path.exists(args.jsonl):
            _die(f"jsonl file not found: {args.jsonl}")
        with open(args.jsonl, "rb") as f:
            jsonl_bytes = f.read()
        jsonl_name = os.path.basename(args.jsonl)
        line_models = _check_jsonl_before_upload(jsonl_bytes, files)
        _check_models(line_models | {args.model or ""})
    else:
        # "same prompt for every file" helper mode
        prompt = _read_prompt(args.prompt, args.prompt_file)
        if not prompt or not prompt.strip():
            _die("provide --jsonl FILE, or --prompt/--prompt-file together with --files")
        if not files:
            _die("the --prompt/--prompt-file batch mode needs --files (one request per file)")
        if not args.model:
            _die("--model is required in the --prompt/--files batch mode")
        _check_models({args.model})
        jsonl_bytes = _build_helper_jsonl(prompt, files)
        jsonl_name = "batch.jsonl"

    jsonl_upload = [("jsonl", (jsonl_name, jsonl_bytes, "application/json"))]
    form = {
        "api_key": api_key,
        "researcher_id": rid,
        "model": args.model or "",
        "temperature": "" if args.temperature is None else str(args.temperature),
        "max_tokens": "" if args.max_tokens is None else str(args.max_tokens),
        "model_params": json.dumps(_parse_param_pairs(args.param)),  # extra --param defaults
        "batch_name": args.batch_name or "",
        "pdf_mode": getattr(args, "pdf_mode", "auto"),
    }
    jsonl_too_big = bool(args.jsonl) and len(jsonl_bytes) > UPLOAD_CHUNK_LIMIT
    with _client(args) as c:
        if jsonl_too_big or files:
            # Files always go up through the upload path, which shows MB sent as it goes;
            # sent inside the batch request itself they went up with no progress at all.
            # A big upload takes a while, so check the API key first rather than after it.
            kr = c.post("/api/check-key", json={"api_key": api_key})
            if kr.status_code not in (200, 404):      # 404: an older server without the check
                _die(_api_error(kr) + "\nNothing was uploaded.")
            # Too big for one request under an upstream proxy's body cap (Cloudflare's
            # 100 MB): stage everything in size-bounded requests first, then create the
            # batch from them (this final request carries the JSONL only if it is small).
            form["upload_session"] = _stage_files_in_chunks(
                c, files, jsonl_path=args.jsonl if jsonl_too_big else None)
            print("  creating the batch…", file=sys.stderr)
            r = c.post("/api/batch-query", data=form, files=[] if jsonl_too_big else jsonl_upload)
        else:
            uploads = jsonl_upload + [_upload_tuple("files", p) for p in files]
            r = c.post("/api/batch-query", data=form, files=uploads)
    if r.status_code != 200:
        _die(_api_error(r))
    request_id = r.json()["request_id"]
    # A batch runs in the background; the CLI never blocks. The researcher checks
    # progress and pulls the files later. (The server auto-finalizes if every item
    # succeeds; if some fail, `status` shows it and `retry`/`finalize` handle it.)
    # Suggest the name when there is one: it's what the researcher will remember.
    ref = args.batch_name or request_id
    print(f"Batch submitted — request_id: {request_id}", file=sys.stderr)
    print(f"  it runs in the background. Check it / pull the files with:", file=sys.stderr)
    print(f"    {PROG} status   {ref}", file=sys.stderr)
    print(f"    {PROG} download {ref}   (once it's done)", file=sys.stderr)
    print(request_id)   # stdout: just the id, for scripting


def cmd_status(args):
    with _client(args) as c:
        r = c.get("/api/resolve-job", params={"q": args.identifier})
    if r.status_code != 200:
        _die(_api_error(r))
    job = r.json()
    others = job.get("same_name") or []
    if len(others) > 1:
        print(f"note: {len(others)} runs are called {args.identifier!r}, so this is the newest "
              f"one. For another, use its request id ({', '.join(others)}).", file=sys.stderr)
    if args.watch and job.get("status") not in _terminal(job):
        job = _poll(args, job["request_id"])
    if args.json:
        print(json.dumps(job, indent=2))
        return
    kind = job.get("type")
    if kind == "batch":
        _render_batch(job)
    elif kind == "merged":
        _render_merged(job)
    else:
        _render_single(job, full=args.full_output, saving=False)


def cmd_jobs(args):
    rid = _credentials(args)[0]
    with _client(args) as c:
        r = c.get("/api/jobs", params={"researcher_id": rid})
    if r.status_code != 200:
        _die(_api_error(r))
    jobs = r.json()
    if args.json:
        print(json.dumps(jobs, indent=2))
        return
    if not jobs:
        print("No jobs found for this researcher id.")
        return
    for j in jobs:
        if j.get("type") == "batch":
            name = j.get("batch_name") or "batch"
            extra = f"  {j.get('completed')}/{j.get('requested_count')} done, {j.get('failed')} failed"
        elif j.get("type") == "merged":
            name = j.get("merge_name") or j.get("merged_id") or "merge"
            extra = f"  {j.get('source_count')} source(s), {j.get('item_count')} request(s)"
        else:
            # The query name, when it was given one, is what the researcher will
            # recognise; fall back to the start of the prompt.
            name = j.get("query_name") or j.get("prompt_snippet") or "single query"
            extra = f"  {j.get('model') or ''}"
        print(f"[{(j.get('status') or '?'):16}] {(j.get('type') or '?'):6} {name}{extra}")
        print(f"                   request_id={j.get('request_id')}  ({j.get('created_at')})")


def cmd_retry(args):
    # Resend the key (if we have one) so a batch recovered after a server restart can
    # re-run its un-run items; a normal retry ignores it (the server still holds the key).
    api_key = args.api_key or os.environ.get("OPENROUTER_API_KEY") or ""
    args.request_id = _resolve_id(args, args.request_id, acting=True)
    with _client(args) as c:
        r = c.post(f"/api/batch/{args.request_id}/retry",
                   json={"pdf_mode": args.pdf_mode, "api_key": api_key})
    if r.status_code != 200:
        _die(_api_error(r))
    info = r.json()
    print(f"Retrying {info.get('retrying')} item(s) with pdf_mode={info.get('pdf_mode')} "
          f"(runs in the background).", file=sys.stderr)
    print(f"  check with: {PROG} status {args.request_id}", file=sys.stderr)


def cmd_finalize(args):
    args.request_id = _resolve_id(args, args.request_id, acting=True)
    with _client(args) as c:
        r = c.post(f"/api/batch/{args.request_id}/finalize")
    if r.status_code != 200:
        _die(_api_error(r))
    _render_batch(r.json())   # finalize is synchronous — it returns the done batch
    print(f"  pull the files with: {PROG} download {args.request_id}", file=sys.stderr)


def cmd_cancel(args):
    args.request_id = _resolve_id(args, args.request_id, acting=True)
    with _client(args) as c:
        r = c.post(f"/api/batch/{args.request_id}/cancel")
    if r.status_code != 200:
        _die(_api_error(r))
    print(f"Cancel signalled; in-flight items will drain. "
          f"Check with: {PROG} status {args.request_id}", file=sys.stderr)


def cmd_download(args):
    request_id = _resolve_id(args, args.request_id, acting=False)
    rec_path, rcpt_path = _save_locally(args, request_id, out_dir=args.out_dir)
    print(f"saved:\n  {rec_path}\n  {rcpt_path}")


RESULT_COLUMNS = ["custom_id", "model", "status", "output", "error", "http_status"]


def _result_rows(record, source=None):
    """One row per LLM request in a record, whichever kind it is. Failed batch items are
    included with their error, so nothing silently disappears from an analysis."""
    tag = {"source": source} if source is not None else {}
    if isinstance(record.get("records"), dict) and "merged_hash" in record:      # merged
        rows = []
        for key, sub in record["records"].items():
            rows += _result_rows(sub, source=key)
        return rows
    if "items" in record and "batch_hash" in record:                             # batch
        rows = [{**tag, "custom_id": it.get("custom_id"), "model": it.get("model"),
                 "status": "done", "output": it.get("output"), "error": None,
                 "http_status": None} for it in record.get("items", [])]
        rows += [{**tag, "custom_id": it.get("custom_id"), "model": None, "status": "failed",
                  "output": None, "error": it.get("error_message"),
                  "http_status": it.get("http_status")} for it in record.get("failed_items") or []]
        return rows
    return [{**tag, "custom_id": record.get("query_name") or record.get("request_id"),     # single
             "model": record.get("model"), "status": "done", "output": record.get("output"),
             "error": None, "http_status": None}]


def cmd_results(args):
    """The answers of a finished run as a table, one row per request, for analysis. Reads
    the signed record itself, so the rows are exactly what was signed."""
    request_id = _resolve_id(args, args.identifier, acting=False)
    with _client(args) as c:
        r = c.get(f"/api/job/{request_id}/download")
    if r.status_code == 409:
        _die(f"{args.identifier} isn't finished yet. Check it with `{PROG} status "
             f"{args.identifier}`, and if some requests failed, retry or finalize it first.")
    if r.status_code != 200:
        _die(_api_error(r))
    rows = _result_rows(r.json().get("record") or {})
    cols = (["source"] if any("source" in row for row in rows) else []) + RESULT_COLUMNS

    out = args.out
    if out and out.lower().endswith(".csv"):
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
    else:
        text = "".join(json.dumps({k: row.get(k) for k in cols}, ensure_ascii=False) + "\n"
                       for row in rows)
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write(text)
        else:
            sys.stdout.write(text)
    failed = sum(1 for row in rows if row["status"] == "failed")
    print(f"{len(rows)} request(s), {failed} failed, from {request_id}"
          + (f", written to {out}" if out else ""), file=sys.stderr)


def cmd_merge(args):
    """Combine several signed runs into ONE new signed record. Sources can be past runs
    the server still holds (--jobs), record+receipt files you already downloaded
    (--records), or both in the same command."""
    rid = _credentials(args)[0]
    jobs = args.jobs or []
    records = _expand_paths(args.records)
    if len(jobs) + len(records) < 2:
        _die("nothing to merge — pass --jobs with at least two runs, or --records with "
             "a record and its receipt (or a mix of both)")

    body = {
        "researcher_id": rid,
        "jobs": jobs,
        "files": [_file_attachment(p) for p in records],
        "merge_name": args.name or "",
    }
    print("  merging: checking every record and receipt, then signing…", file=sys.stderr)
    with _client(args) as c:
        r = c.post("/api/merge", json=body)
        if r.status_code == 202:
            # A big merge: the server answered before finishing; check on it until it does.
            request_id, started = r.json()["request_id"], time.time()
            while True:
                sys.stderr.write(f"\r  still merging ({request_id}): {int(time.time() - started)} s. "
                                 f"A big merge can take a few minutes.   ")
                sys.stderr.flush()
                time.sleep(3)
                jr = c.get(f"/api/job/{request_id}")
                if jr.status_code != 200:
                    sys.stderr.write("\n")
                    _die(_api_error(jr))
                job = jr.json()
                if job.get("status") != "running":
                    break
            sys.stderr.write("\n")
            if job.get("status") == "error":
                _die(f"Merge refused: {job.get('error')}")
            data = {**job, "merged_id": job.get("merged_id"), "item_count": job.get("item_count"),
                    "source_count": job.get("source_count")}
            r = None
    if r is not None and r.status_code != 200:
        _die(_api_error(r))
    if r is not None:
        data = r.json()

    print(f"Merged {data['source_count']} record(s) holding {data['item_count']} "
          f"LLM request(s).")
    print(f"  merged id : {data['merged_id']}")
    print(f"  request id: {data['request_id']}")
    print(f"  hash      : {(data.get('record') or {}).get('merged_hash')}")
    if not (data.get("receipt") or {}).get("signature"):
        print("  signature : MISSING — this merge is UNSIGNED and cannot be verified.")
    # Saved server-side too, so it behaves like any other run from here on.
    _maybe_autosave(args, data["request_id"])


# ── Researcher IDs ────────────────────────────────────────────────────────────
def _new_password(args, confirm=True):
    """A password from $PROVENANCE_PASSWORD, or typed in twice without echoing."""
    pw = os.environ.get("PROVENANCE_PASSWORD") or getattr(args, "password", None)
    if pw:
        print("Using the password in PROVENANCE_PASSWORD.", file=sys.stderr)
        return pw
    if not sys.stdin.isatty():
        _die("No password. Set PROVENANCE_PASSWORD, since there's no terminal to type it into.")
    pw = getpass.getpass("Choose a password (at least 8 characters): ")
    if confirm and getpass.getpass("Type it again: ") != pw:
        _die("The two passwords don't match.")
    return pw


def _ask_code(args, sent_to):
    if args.code:
        return args.code
    if not sys.stdin.isatty():
        _die(f"A code was sent to {sent_to}. Run the same command again with --code <the code>.")
    return input(f"We sent a 6 digit code to {sent_to}. Enter it here: ").strip()


def _signed_in_lines(rid):
    print(f"\nDone. To use {rid} in this terminal, run these, with your own password in the "
          f"second one:")
    print(f"    export RESEARCHER_ID={rid}")
    print(f"    export PROVENANCE_PASSWORD='your password'")


def cmd_register(args):
    """Make a new Researcher ID. Normally the recovery email is confirmed with a code.
    --no-verify skips the code, so an AI agent can make an ID with no one to read email;
    the email is kept but unconfirmed, so a typo means the password can't be recovered."""
    rid = _need(args.researcher_id, "RESEARCHER_ID", "researcher_id")
    email = _need(args.email, "PROVENANCE_EMAIL", "a recovery email")
    with _client(args, signed_in=False) as c:
        r = c.get("/api/account/exists", params={"researcher_id": rid})
        if r.status_code != 200:
            _die(_api_error(r))
        if r.json().get("exists"):
            _die(f"{rid} already exists. If it's yours, sign in with it. If you forgot the "
                 f"password, reset it with {PROG} reset-password.")
        password = _new_password(args)
        code = ""
        if not args.no_verify:
            if not args.code:
                r = c.post("/api/account/code",
                           json={"researcher_id": rid, "purpose": "create", "email": email})
                if r.status_code != 200:
                    _die(_api_error(r))
                code = _ask_code(args, r.json()["sent_to"])
            else:
                code = args.code
        r = c.post("/api/account/create", json={"researcher_id": rid, "email": email,
                                                "password": password, "code": code})
    if r.status_code != 200:
        _die(_api_error(r))
    print(f"Created {rid}." + ("" if code else " The recovery email wasn't confirmed, so check "
                                                "it's right."))
    if not (os.environ.get("RESEARCHER_ID") == rid and os.environ.get("PROVENANCE_PASSWORD")):
        _signed_in_lines(rid)


def cmd_reset_password(args):
    rid = _need(args.researcher_id, "RESEARCHER_ID", "researcher_id")
    with _client(args, signed_in=False) as c:
        if not args.code:
            r = c.post("/api/account/code", json={"researcher_id": rid, "purpose": "reset"})
            if r.status_code != 200:
                _die(_api_error(r))
            code = _ask_code(args, r.json()["sent_to"])
        else:
            code = args.code
        if sys.stdin.isatty():
            password = getpass.getpass("New password (at least 8 characters): ")
            if getpass.getpass("Type it again: ") != password:
                _die("The two passwords don't match.")
        else:
            password = _need(os.environ.get("PROVENANCE_NEW_PASSWORD"), "PROVENANCE_NEW_PASSWORD",
                             "a new password")
        r = c.post("/api/account/reset",
                   json={"researcher_id": rid, "password": password, "code": code})
    if r.status_code != 200:
        _die(_api_error(r))
    print(f"The password for {rid} is changed. Anywhere it was signed in has been signed out.")
    _signed_in_lines(rid)


def cmd_whoami(args):
    with _client(args) as c:
        r = c.get("/api/whoami")
    if r.status_code != 200:
        _die(_api_error(r))
    print(f"Signed in as {r.json()['researcher_id']} on {args.server}")


# ── argument parsing ──────────────────────────────────────────────────────────
def build_parser():
    p = argparse.ArgumentParser(
        prog=PROG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="CLI client for the LLM Provenance Logger server.\n"
                    "To verify results, run verify.py directly; to combine signed "
                    "records, run merge.py (both are standalone, no server needed).")
    p.add_argument("--server", default=DEFAULT_SERVER,
                   help=f"server base URL (default {DEFAULT_SERVER}, or $PROVENANCE_SERVER)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def signin(sp):
        sp.add_argument("--researcher-id", help="researcher id (or $RESEARCHER_ID)")
        sp.add_argument("--password", help="password (better: $PROVENANCE_PASSWORD, since a flag "
                                           "is visible to other programs on this machine)")

    def creds(sp):
        sp.add_argument("--api-key", help="OpenRouter API key (or $OPENROUTER_API_KEY)")
        signin(sp)

    rg = sub.add_parser("register", help="make a new Researcher ID with a password and recovery email")
    rg.add_argument("--researcher-id", help="the new Researcher ID (or $RESEARCHER_ID)")
    rg.add_argument("--email", help="recovery email (or $PROVENANCE_EMAIL)")
    rg.add_argument("--code", help="the code from the email, to finish without a prompt")
    rg.add_argument("--no-verify", action="store_true",
                    help="don't confirm the email with a code (for AI agents). The password "
                         "comes from $PROVENANCE_PASSWORD; a mistyped email can't be used to "
                         "recover it.")
    rg.set_defaults(func=cmd_register)

    rp = sub.add_parser("reset-password", help="set a new password using a code sent to the recovery email")
    rp.add_argument("--researcher-id", help="the Researcher ID (or $RESEARCHER_ID)")
    rp.add_argument("--code", help="the code from the email, to finish without a prompt")
    rp.set_defaults(func=cmd_reset_password)

    wh = sub.add_parser("whoami", help="check which Researcher ID you're signed in as")
    signin(wh)
    wh.set_defaults(func=cmd_whoami)

    q = sub.add_parser("query", help="run a single prompt")
    creds(q)
    q.add_argument("--model", required=True)
    q.add_argument("--prompt", help="prompt text (or use --prompt-file)")
    q.add_argument("--prompt-file", help="read the prompt from a file, or '-' for stdin")
    q.add_argument("--query-name", default="",
                   help="optional label for this query, the single-query counterpart of "
                        "--batch-name. Names the log folder and can be passed to `status` "
                        "instead of the request id.")
    q.add_argument("--files", nargs="*",
                   help="files to attach (pdf/image/text). A folder means every file in it.")
    q.add_argument("--temperature", type=float, help="sampling temperature (forwarded to the model)")
    q.add_argument("--max-tokens", type=int, help="max output tokens (forwarded to the model)")
    q.add_argument("--param", action="append", metavar="NAME=VALUE",
                   help="any other OpenRouter parameter, e.g. --param top_p=0.9 --param seed=42 "
                        "(repeatable; value is read as JSON so numbers/booleans/arrays keep their type)")
    q.add_argument("--pdf-mode", choices=PDF_MODES, default="auto",
                   help="how an attached PDF is sent: auto (default, OpenRouter decides: the "
                        "model's own reader, else Mistral OCR), native, cloudflare (free), "
                        "mistral (paid ~$2/1000 pages), text (local extraction). Recorded and signed.")
    q.add_argument("--full-output", action="store_true",
                   help="print the model's whole answer instead of the first "
                        f"{OUTPUT_PREVIEW_LINES} lines (the full text is saved either way)")
    q.add_argument("-o", "--out-dir",
                   help="directory to auto-save into (default: ./logs/<researcher_id>/)")
    q.add_argument("--no-save", dest="save", action="store_false", default=True,
                   help="do NOT auto-save the record + receipt locally")
    q.add_argument("--json", action="store_true",
                   help="print one JSON object (request id, full output, hash, saved file "
                        "paths) instead of the readable summary")
    q.set_defaults(func=cmd_query)

    b = sub.add_parser("batch", help="run a batch (JSONL, or one prompt over many files)")
    creds(b)
    b.add_argument("--jsonl", help="path to a batch JSONL file (one request per line)")
    b.add_argument("--prompt", help="same-prompt-per-file mode: prompt text")
    b.add_argument("--prompt-file", help="same-prompt-per-file mode: prompt from a file, or '-'")
    b.add_argument("--files", nargs="*",
                   help="files (referenced by the JSONL, or one request each). A folder means "
                        "every file in it, and several folders can be given at once.")
    b.add_argument("--model", default="", help="default model (overridable per JSONL line)")
    b.add_argument("--temperature", type=float, help="sampling temperature (forwarded to the model)")
    b.add_argument("--max-tokens", type=int, help="max output tokens (forwarded to the model)")
    b.add_argument("--param", action="append", metavar="NAME=VALUE",
                   help="default OpenRouter parameter for every item, e.g. --param top_p=0.9 "
                        "(repeatable; a JSONL line's own \"model_params\" overrides it)")
    b.add_argument("--batch-name", default="", help="optional label for My Jobs / status")
    b.add_argument("--pdf-mode", choices=PDF_MODES, default="auto",
                   help="how attached PDFs are sent, for every item in the batch. Same choices "
                        "as query; see --help there. Recorded and signed with each record.")
    b.set_defaults(func=cmd_batch)

    s = sub.add_parser("status", help="check a request by id, batch name, or query name")
    s.add_argument("identifier", help="a request_id, a batch name, or a query name")
    s.add_argument("--watch", action="store_true", help="poll until the request finishes")
    s.add_argument("--full-output", action="store_true",
                   help="for a single query, print the whole answer instead of a preview")
    s.add_argument("--json", action="store_true")
    signin(s)
    s.set_defaults(func=cmd_status)

    j = sub.add_parser("jobs", help="list all of your requests")
    signin(j)
    j.add_argument("--json", action="store_true")
    j.set_defaults(func=cmd_jobs)

    rt = sub.add_parser("retry", help="re-run the failed items of a batch (runs in background)")
    rt.add_argument("request_id", metavar="ID_OR_NAME", help="a request id or batch name")
    rt.add_argument("--pdf-mode", choices=PDF_MODES, default="auto",
                    help="PDF method for the re-run (auto/native/cloudflare/mistral/text)")
    rt.add_argument("--api-key", help="OpenRouter API key (or $OPENROUTER_API_KEY); only needed to "
                    "retry a batch recovered after a server restart")
    signin(rt)
    rt.set_defaults(func=cmd_retry)

    fn = sub.add_parser("finalize", help="sign the successful items of a batch")
    fn.add_argument("request_id", metavar="ID_OR_NAME", help="a request id or batch name")
    signin(fn)
    fn.set_defaults(func=cmd_finalize)

    cn = sub.add_parser("cancel", help="abort a running batch")
    cn.add_argument("request_id", metavar="ID_OR_NAME", help="a request id or batch name")
    signin(cn)
    cn.set_defaults(func=cmd_cancel)

    mg = sub.add_parser("merge", help="combine several signed runs into one signed record")
    signin(mg)
    mg.add_argument("--jobs", nargs="*", default=[], metavar="ID_OR_NAME",
                    help="past runs to merge, by request id, batch name, or query name. "
                         "A name shared by more than one run is refused (merging signs, so "
                         "it will not guess which you meant) — use their request ids.")
    mg.add_argument("--records", nargs="*", default=[], metavar="FILE",
                    help="record and receipt files to merge, for runs the server no longer "
                         "has. Pass both files of each pair; which is which is worked out "
                         "from their contents. A folder means every file in it, so a "
                         "saved run's folder can be passed as it is. Combines with --jobs.")
    mg.add_argument("--merge-name", "--name", dest="name", default="",
                    help="optional name for the NEW merged record, like --batch-name for a "
                         "batch. Not the names of the runs going in, which go after --jobs.")
    mg.add_argument("-o", "--out-dir",
                    help="directory to save into (default: ./logs/<researcher_id>/)")
    mg.add_argument("--no-save", dest="save", action="store_false", default=True,
                    help="do NOT save the merged record + receipt locally")
    mg.set_defaults(func=cmd_merge)

    rs = sub.add_parser("results", help="a finished run's answers as JSONL or CSV, one row per request")
    rs.add_argument("identifier", metavar="ID_OR_NAME",
                    help="a request id, or the run's batch, query, or merge name")
    rs.add_argument("-o", "--out", metavar="FILE",
                    help="write to FILE (.csv for CSV, anything else for JSONL). "
                         "Without it, JSONL goes to stdout.")
    signin(rs)
    rs.set_defaults(func=cmd_results)

    d = sub.add_parser("download", help="save a finished request's record + receipt as loose files")
    d.add_argument("request_id", metavar="ID_OR_NAME",
                   help="a request id, or the run's batch, query, or merge name (the newest "
                        "run, if several share it)")
    d.add_argument("-o", "--out-dir",
                   help="directory to save into (default: ./logs/<researcher_id>/)")
    signin(d)
    d.set_defaults(func=cmd_download)

    return p


def main():
    args = build_parser().parse_args()
    try:
        args.func(args)
    except httpx.HTTPError as e:
        _die(f"Lost the connection to {args.server} ({e or type(e).__name__}). Check your internet "
             f"connection. If you were submitting something, it may have gone through, so look "
             f"with  {PROG} jobs  before submitting it again.")
    except KeyboardInterrupt:
        _die("interrupted", code=130)


if __name__ == "__main__":
    main()
