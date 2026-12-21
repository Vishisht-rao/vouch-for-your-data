"""
Verify a published LLM provenance record against its signed receipt.

SINGLE record:
    python verify.py <record_file.json> <receipt_file.json> [--files f1 f2 ...]

BATCH record (one signature over the whole batch):
    python verify.py --batch <batch_record.json> <batch_receipt.json> [--files f1 f2 ...]

MERGED record (one signature over many records/batches kept whole):
    python verify.py --merged <merged_record.json> <merged_receipt.json> [--files f1 f2 ...]

The mode is auto-detected from the record shape when no flag is given, so in
practice you can always just run:
    python verify.py <record> <receipt> [--files ...]

Add --json to print a machine-readable result (used by verify_ui.py) and
exit 0 regardless of outcome; without it, human-readable lines are printed and
the exit code is nonzero on any failure.

Two levels of verification (all modes):

  Level 1 — Signature (always runs):
    Recomputes the hash(es) from the record fields and verifies the ML-DSA-87
    signature in the receipt. Proves the record was not tampered with after it
    was signed by the server. file_hash values stored in attachments are part of
    the signed hash, so editing a file_hash (to cover up a file swap) breaks the
    signature — the researcher cannot re-sign without the private key.

    A batch recomputes each item's hash, then batch_hash = sha256(join of item
    hashes) and verifies the ONE batch signature against it. A merged record
    keeps each source record whole under `records` (indexed by batch_name or
    batch_id); its merged_hash is computed the SAME way a batch_hash is — over
    every item across all sources, not by hashing the sources' hashes — and the
    ONE merged signature is verified against it. So any edit, addition, or
    removal of an item breaks verification.

  Level 2 — File content (only when --files is provided):
    Hashes each supplied file and checks it against the file_hash values across
    every item in the record (recursing into a merged record's sources). Catches
    the case where the file_hash is unchanged but a different physical file is
    shown.

The public key is loaded from keys/witness_pk.mldsa87 next to this script, so it
can be run from any folder.
"""

import argparse
import hashlib
import json
import os
import sys
import unicodedata

import pcc


def item_files(item: dict) -> list:
    """The item's attached-file metadata. New records use `files`; older records
    used `attachments` — accept either so both still verify."""
    return item.get("files") or item.get("attachments") or []


# Beyond this many files, verify.py stops listing each matched file by name.
MAX_LISTED = 10


def expand_paths(paths):
    """--files arguments -> files. A folder stands for every file directly inside it
    (not subfolders, not hidden files like .DS_Store), the same rule cli.py uses when
    uploading, so the folder you uploaded from can be checked as it is."""
    out = []
    for p in paths or []:
        if os.path.isdir(p):
            out.extend(sorted(os.path.join(p, n) for n in os.listdir(p)
                              if not n.startswith(".") and os.path.isfile(os.path.join(p, n))))
        else:
            out.append(p)   # a missing file is reported by the file check itself
    return out


class UnsupportedFormat(Exception):
    """Raised for a record written before the current hash format."""


def reconstruct_item_hash(item: dict) -> str:
    """Recompute one item's hash from its content, using the shared function in pcc.py.

    The hash covers the timestamp, model, sampling settings, PDF method, prompt, output
    and the sorted hashes of any attached files. Files contribute only their content
    hashes; their text is never part of the record.
    """
    version = item.get("hash_version")
    if version != pcc.HASH_VERSION:
        raise UnsupportedFormat(
            f"this record uses hash format {version if version else 'v1 (unversioned)'}, "
            f"but this tool verifies format {pcc.HASH_VERSION}. It was produced by an "
            f"older build of the logger; re-run it to get a record in the current format."
        )
    return pcc.item_hash(
        item["timestamp"], item["model"], item.get("model_params") or {},
        item.get("prompt", ""), item["output"],
        [a["file_hash"] for a in item_files(item)],
        item.get("pdf_mode"),
    )


def detect_mode(record: dict) -> str:
    """Infer the record type from its shape.

    A merged record holds whole source records under `records` + a `merged_hash`.
    A batch record carries `items` + `batch_hash`. Anything else is a single
    record file.
    """
    if isinstance(record.get("records"), dict) and "merged_hash" in record:
        return "merged"
    if "items" in record and "batch_hash" in record:
        return "batch"
    return "single"


def all_items(record: dict) -> list:
    """Every LLM request a record contains, in a deterministic order.

    Single -> the record itself. Batch -> its items in stored order. Merged ->
    its sources flattened, with the sources ordered by their item-hash content
    (NOT by their map key), so the order is independent of how the `records` map
    happens to be keyed or serialized — a researcher can re-save the file or
    rename a source key without changing what gets hashed.
    """
    mode = detect_mode(record)
    if mode == "single":
        return [record]
    if mode == "batch":
        return list(record.get("items", []))
    subs = list(record["records"].values())
    subs.sort(key=lambda s: [reconstruct_item_hash(it) for it in all_items(s)])
    out = []
    for s in subs:
        out.extend(all_items(s))
    return out


def reconstruct_root_hash(record: dict) -> str:
    """The hash the receipt's signature is expected to cover, recomputed from content.

    Single -> the item hash. Batch and merged -> sha256(join of every item hash),
    i.e. exactly the batch_hash construction applied to all items the record
    contains. Shared with merge.py so a freshly built record hashes the same way
    it verifies.
    """
    if detect_mode(record) == "single":
        return reconstruct_item_hash(record)
    item_hashes = [reconstruct_item_hash(it) for it in all_items(record)]
    return pcc.sha256_bytes("|".join(item_hashes).encode("utf-8"))


def _recorded_files(record: dict) -> dict:
    """Every recorded file, keyed by content hash:
        {file_hash: [{"filename": ..., "item": <item id or None>}, ...]}
    One entry per (item, file), so a file used by several items is tracked against
    each — that per-item link is how a specific file is tied to a specific output."""
    by_hash: dict = {}
    for it in all_items(record):
        item_id = it.get("custom_id") or it.get("request_id") or it.get("id")
        for a in item_files(it):
            by_hash.setdefault(a["file_hash"], []).append(
                {"filename": a.get("filename"), "item": item_id})
    return by_hash


def compute_file_stats(file_paths, by_hash):
    """Match each provided file to the record BY CONTENT HASH (the only thing that
    actually binds a file to its recorded output). Returns (stats, lines, not_provided):
      stats        summary counts (recorded_total = distinct recorded files)
      lines        [(mark, message)] one per provided file, for printing
      not_provided [entries] recorded files that no provided file matched
    """
    lines = []
    matched_hashes = set()
    unrecognized = []      # failures: a file changed since signing, or unreadable
    extra = []             # files the record doesn't list at all; set aside, not a failure
    recorded_names = {unicodedata.normalize("NFC", e["filename"]).lower()
                      for entries in by_hash.values() for e in entries if e.get("filename")}
    # Show per-item labels only when the record spans more than one item (batch),
    # so a single query's output stays uncluttered.
    items_present = {e["item"] for entries in by_hash.values() for e in entries}
    show_item = len(items_present) > 1

    for path in file_paths or []:
        basename = os.path.basename(path)
        try:
            with open(path, "rb") as f:
                computed = hashlib.sha256(f.read()).hexdigest()
        except Exception as e:
            unrecognized.append(basename)
            lines.append(("x", f"{basename} — could not be read ({e})"))
            continue
        entries = by_hash.get(computed)
        if entries:
            matched_hashes.add(computed)
            names = sorted({e["filename"] for e in entries if e.get("filename")})
            as_note = f' (recorded as "{", ".join(names)}")' if names and names != [basename] else ""
            where = ""
            if show_item:
                items = sorted({str(e["item"]) for e in entries if e.get("item") is not None})
                if items:
                    where = f"  → item {', '.join(items)}"
            lines.append(("ok", f"{basename} — matches a recorded file{as_note}{where}"))
        elif unicodedata.normalize("NFC", basename).lower() in recorded_names:
            # Same name as a recorded file, different content: it was changed after signing.
            unrecognized.append(basename)
            lines.append(("x", f"{basename} — differs from the file the record lists under "
                               f"this name, so it was changed after it was signed"))
        else:
            # Not part of this record at all (say, the PDF of a request that failed and so
            # was never signed). It can't vouch for anything, so it is set aside. A file
            # changed and renamed still can't pass: its original then counts as missing.
            extra.append(basename)
            lines.append(("extra", f"{basename} — not part of this record, not checked"))

    recorded_total = len(by_hash)
    matched = len(matched_hashes)
    not_provided = [entries for h, entries in by_hash.items() if h not in matched_hashes]
    stats = {
        "recorded_total": recorded_total,
        "provided": len(file_paths or []),
        "matched": matched,
        "mismatched": unrecognized,          # provided files that changed, or can't be read
        "not_in_record": extra,              # provided files the record doesn't list
        "missing": recorded_total - matched,  # recorded files not provided/verified
    }
    return stats, lines, not_provided


def classify_level2(stats: dict) -> str:
    """na (record has no files) / none (none provided) / complete / partial."""
    if stats["recorded_total"] == 0:
        return "na"
    if stats["provided"] == 0:
        return "none"
    if stats["matched"] == stats["recorded_total"] and not stats["mismatched"]:
        return "complete"
    return "partial"


def _names_of(entries) -> str:
    return ", ".join(sorted({e["filename"] for e in entries if e.get("filename")})) or "(unnamed)"


def _print_file_report(by_hash, stats, lines, not_provided, files):
    n = stats["recorded_total"]
    if n == 0:
        if files:
            print("[Files]  the record references no files; --files were ignored.")
        return
    if not files:
        # Point out that the file contents were NOT checked (only the signature was).
        print(f"[Files]  NOT CHECKED — the record references {n} file(s) but you provided none")
        print(f"         (Level 1 / signature only; the file contents were not checked).")
        return
    print(f"[Files]  the record references {n} file(s); you provided {stats['provided']}:")
    # Matches are only listed for a small record. With a batch's worth of files the
    # summary line says it all, and the files that DON'T match are what matter.
    show_matches = n <= MAX_LISTED
    extra = stats.get("not_in_record") or []
    for mark, msg in lines:
        if mark == "x" or (mark == "ok" and show_matches) or (mark == "extra" and len(extra) <= MAX_LISTED):
            print(f"           {'✓' if mark == 'ok' else '✗' if mark == 'x' else '·'} {msg}")
    if len(extra) > MAX_LISTED:
        print(f"           · {len(extra)} file(s) you gave are not part of this record, so they were "
              f"not checked (for example {', '.join(extra[:3])}).")
    if extra:
        print("           (Files of requests that failed are expected here, since failed requests "
              "are not signed.)")
    if not_provided:
        names = [_names_of(e) for e in not_provided]
        more = f"; and {len(names) - MAX_LISTED} more" if len(names) > MAX_LISTED else ""
        print(f"           (not provided: {'; '.join(names[:MAX_LISTED])}{more})")
    matched = stats["matched"]
    if matched == n and not stats["mismatched"]:
        print(f"         → all {n} recorded file(s) matched")
    else:
        print(f"         → {matched} of {n} recorded file(s) matched")


def _finish_files(by_hash, files, level1_ok, verbose):
    """Run Level 2 (match provided files to the record) + assemble files/level2/ok.
    `by_hash` comes from _recorded_files()."""
    stats, lines, not_provided = compute_file_stats(files, by_hash)
    level2 = classify_level2(stats)
    if verbose:
        _print_file_report(by_hash, stats, lines, not_provided, files)
    ok = level1_ok and not stats["mismatched"]
    return stats, level2, ok


def _signature_status(pk, hash_hex, receipt, tag, label, verbose) -> bool:
    """Verify the receipt's signature over hash_hex. A failure means the record is
    NOT trustworthy; the cause is intentionally not inferred — a signature that does
    not verify is indistinguishable from tampering, so it is never explained away.
    The only factual distinction drawn is 'no signature at all' vs 'did not verify'."""
    sig = receipt.get("signature", "")
    if not sig:
        if verbose:
            print(f"[{tag}]  FAILURE — {label}: the receipt has no signature (unsigned).")
        return False
    ok = pcc.verify_hexhash(pk, hash_hex, sig)
    if verbose:
        print(f"[{tag}]  {'SUCCESS' if ok else 'FAILURE'} — {label}")
    return ok


def verify_single(record, receipt, pk, files, verbose=True) -> dict:
    record_id = record.get("request_id", receipt.get("request_id", "?"))

    hash_hex = reconstruct_item_hash(record)
    level1_ok = _signature_status(pk, hash_hex, receipt, "Signature",
                                  f"record {record_id}", verbose)

    stats, level2, ok = _finish_files(_recorded_files(record), files, level1_ok, verbose)

    return {
        "mode": "single",
        "level1_ok": level1_ok,
        "level1_detail": f"record {record_id} signature {'valid' if level1_ok else 'INVALID'}",
        "files": stats,
        "level2": level2,
        "ok": ok,
    }


def _check_items(items, verbose):
    """Per-item integrity over a list of items; returns True if all match. Only the
    items that fail are printed: a batch is signed as a whole, so the one signature
    line already speaks for every item that is fine."""
    ok = True
    for it in items:
        cid = it.get("custom_id", it.get("id", "?"))
        if it.get("hash") != reconstruct_item_hash(it):
            ok = False
            if verbose:
                print(f"[Item {cid}] integrity FAILURE — recomputed hash != stored hash")
    return ok


def verify_batch(record, receipt, pk, files, verbose=True) -> dict:
    ident = record.get("request_id", receipt.get("request_id", "?"))
    items = record.get("items", [])
    level1_ok = True

    if not items:
        if verbose:
            print("[Batch] FAILURE — record has no items")
        return {"mode": "batch", "level1_ok": False,
                "level1_detail": f"batch {ident} has no items",
                "files": {"recorded_total": 0, "provided": len(files or []),
                          "matched": 0, "mismatched": [], "missing": 0},
                "level2": "na", "ok": False}

    if not _check_items(items, verbose):  # Level 1a: per-item integrity
        level1_ok = False

    # Level 1b: recompute batch_hash from the item hashes (stored order).
    batch_hash = reconstruct_root_hash(record)
    if record.get("batch_hash") and record["batch_hash"] != batch_hash:
        level1_ok = False
        if verbose:
            print("[Signature] FAILURE — recomputed hash != stored batch_hash "
                  "(items edited, added, removed, or reordered)")

    # Level 1c: the single batch signature is the cryptographic ground truth.
    if not _signature_status(pk, batch_hash, receipt, "Batch Signature",
                             f"batch {ident} ({len(items)} signed item(s))", verbose):
        level1_ok = False

    if verbose:
        failed = record.get("failed_items") or []
        if failed:
            print(f"[Note] {len(failed)} item(s) failed during the run and are NOT covered by the "
                  f"signature (requested {record.get('requested_count', '?')}, "
                  f"signed {record.get('item_count', len(items))}).")

    stats, level2, ok = _finish_files(_recorded_files(record), files, level1_ok, verbose)

    return {
        "mode": "batch",
        "level1_ok": level1_ok,
        "level1_detail": f"batch {ident} signature {'valid' if level1_ok else 'INVALID'} "
                         f"({len(items)} item(s))",
        "files": stats,
        "level2": level2,
        "ok": ok,
    }


def verify_merged(record, receipt, pk, files, verbose=True) -> dict:
    ident = record.get("merged_id", "?")
    recs = record.get("records") or {}
    level1_ok = True

    if not recs:
        if verbose:
            print("[Merged] FAILURE — record has no sources")
        return {"mode": "merged", "level1_ok": False,
                "level1_detail": f"merged {ident} has no sources",
                "files": {"recorded_total": 0, "provided": len(files or []),
                          "matched": 0, "mismatched": [], "missing": 0},
                "level2": "na", "ok": False}

    # Level 1a: each source kept whole — recompute its own root hash from content
    # and check it against the hash that source stores (pinpoints a tampered one).
    for key, sub in recs.items():
        smode = detect_mode(sub)
        rh = reconstruct_root_hash(sub)
        stored = (sub.get("merged_hash") if smode == "merged"
                  else sub.get("batch_hash") if smode == "batch"
                  else sub.get("hash"))
        src_ok = stored is None or stored == rh
        if not src_ok:
            level1_ok = False
            if verbose:   # only the failures; the merged signature line covers the rest
                print(f"[Source {key}] integrity FAILURE ({smode}, {len(all_items(sub))} item(s))")

    # Level 1b: recompute merged_hash over every item (like a batch_hash).
    merged_hash = reconstruct_root_hash(record)
    if record.get("merged_hash") and record["merged_hash"] != merged_hash:
        level1_ok = False
        if verbose:
            print("[Signature] FAILURE — recomputed merged_hash != stored merged_hash "
                  "(an item was edited, added, or removed)")

    items = all_items(record)
    # Level 1c: the single merged signature is the cryptographic ground truth.
    if not _signature_status(pk, merged_hash, receipt, "Merged Signature",
                             f"merged {ident} ({len(recs)} source(s), {len(items)} item(s))",
                             verbose):
        level1_ok = False

    stats, level2, ok = _finish_files(_recorded_files(record), files, level1_ok, verbose)

    return {
        "mode": "merged",
        "level1_ok": level1_ok,
        "level1_detail": f"merged {ident} signature {'valid' if level1_ok else 'INVALID'} "
                         f"({len(recs)} source(s), {len(items)} item(s))",
        "files": stats,
        "level2": level2,
        "ok": ok,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Verify an LLM provenance record (single, batch, or merged) and its signed receipt."
    )
    parser.add_argument("record_file",  help="Path to the published record JSON")
    parser.add_argument("receipt_file", help="Path to the published receipt JSON")
    parser.add_argument("--batch", action="store_true",
                        help="Force batch mode (one signature over all items)")
    parser.add_argument("--merged", action="store_true",
                        help="Force merged mode (one signature over many whole sources)")
    parser.add_argument("--json", action="store_true",
                        help="Print a machine-readable result and exit 0 regardless of outcome")
    parser.add_argument(
        "--files", nargs="+", metavar="FILE",
        help="Original attached files (optional). When provided, their SHA-256 "
             "hashes are checked against the file_hash values in the record. A folder "
             "means every file in it."
    )
    args = parser.parse_args()
    args.files = expand_paths(args.files) if args.files else None

    try:
        with open(args.record_file) as f:
            record = json.load(f)
    except Exception as e:
        _fail(args.json, f"could not read record file: {e}")

    try:
        with open(args.receipt_file) as f:
            receipt = json.load(f)
    except Exception as e:
        _fail(args.json, f"could not read receipt file: {e}")

    # Which file is which is worked out from their contents, like the verification site
    # does: only a receipt carries a signature. Given the other way round, the receipt
    # used to be read as a record, which failed with a misleading "old format" message.
    rec_signed, rc_signed = "signature" in record, "signature" in receipt
    if rec_signed and rc_signed:
        _fail(args.json, "both files are receipts. Give the record and its receipt.")
    if rec_signed and not rc_signed:
        record, receipt = receipt, record
        args.record_file, args.receipt_file = args.receipt_file, args.record_file
        if not args.json:
            print(f"(Reading {os.path.basename(args.record_file)} as the record and "
                  f"{os.path.basename(args.receipt_file)} as the receipt.)")

    try:
        pk = pcc.load_pk(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "keys", "witness_pk.mldsa87"))
    except Exception as e:
        _fail(args.json, f"could not load public key: {e}")

    verbose = not args.json
    mode = detect_mode(record)
    try:
        if args.merged or mode == "merged":
            result = verify_merged(record, receipt, pk, args.files, verbose=verbose)
        elif args.batch or mode == "batch":
            result = verify_batch(record, receipt, pk, args.files, verbose=verbose)
        else:
            result = verify_single(record, receipt, pk, args.files, verbose=verbose)
    except UnsupportedFormat as e:
        # An old record can't be checked by this build. Say so plainly, rather than
        # printing a bare signature failure that looks like tampering.
        _fail(args.json, str(e))

    if args.json:
        print(json.dumps(result))
        sys.exit(0)
    if not result["ok"]:
        sys.exit(1)


def _fail(as_json, message):
    if as_json:
        print(json.dumps({"mode": "unknown", "level1_ok": False, "level1_detail": message,
                          "files": {"recorded_total": 0, "provided": 0, "matched": 0,
                                    "mismatched": [], "missing": 0},
                          "level2": "na", "ok": False}))
        sys.exit(0)
    print(f"FAILURE — {message}")
    sys.exit(1)


if __name__ == "__main__":
    main()
