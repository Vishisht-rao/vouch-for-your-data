#!/usr/bin/env python3
"""Recreate the raw-input datasets used for later LLM evaluation experiments.

Produces:
  arxiv_classification_test/{cs.AI,math.PR,physics.optics,q-bio.NC}/<arxiv_id>.pdf   (25 each)
  movie_sentiment_test/{positive,negative}/<original_name>.txt                      (100 each)

Only the Python standard library is used, plus the `curl` CLI for PDF downloads.

Reproducibility:
  * arXiv candidates come from a FIXED submission-date window (see ARXIV_DATE_WINDOW),
    are filtered to papers whose *primary* category is the target, sorted by ID, and
    shuffled with random.Random(42). PDFs are downloaded in that order until 25 valid
    ones exist; failures are replaced by the next candidate. Version v1 of each paper
    is downloaded, so file contents do not change if authors later post revisions.
  * Movie reviews: 100 files per class sampled with random.Random(42) from the sorted
    file list of the Cornell polarity v2.0 dataset; files are copied byte-for-byte.

Usage:
  python3 download_datasets.py            # build (re-uses anything already valid)
  python3 download_datasets.py --clean    # wipe outputs and rebuild from scratch
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import http.client
import random
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

# --------------------------------------------------------------------------- config

ROOT = Path(__file__).resolve().parent
ARXIV_DIR = ROOT / "arxiv_classification_test"
MOVIE_DIR = ROOT / "movie_sentiment_test"
CACHE_DIR = ROOT / ".cache"

SEED = 42
USER_AGENT = "ProvenanceEvalDatasetBuilder/1.0 (academic research dataset script)"

ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_PDF = "https://arxiv.org/pdf/{id}v1"
ARXIV_CATEGORIES = {
    "cs.AI": "Artificial Intelligence",
    "math.PR": "Probability",
    "physics.optics": "Optics",
    "q-bio.NC": "Neurons and Cognition",
}
ARXIV_PER_CATEGORY = 25
ARXIV_DATE_WINDOW = ("202401010000", "202403312359")  # submittedDate, inclusive
ARXIV_PAGE_SIZE = 100
ARXIV_MAX_PAGES = 5          # up to 500 raw results scanned per category
ARXIV_MIN_POOL = 120         # stop paging once this many primary-category candidates exist
API_DELAY_S = 3.0            # arXiv API guidance: >= 3 s between calls
PDF_DELAY_S = 3.0            # pause between PDF downloads
MIN_PDF_BYTES = 10_000

MOVIE_URL = "https://www.cs.cornell.edu/people/pabo/movie-review-data/review_polarity.tar.gz"
MOVIE_PER_CLASS = 100
MOVIE_CLASSES = {"positive": "pos", "negative": "neg"}  # output folder -> folder in tarball

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "os": "http://a9.com/-/spec/opensearch/1.1/",
}

# --------------------------------------------------------------------------- http


def http_get(url: str, *, retries: int = 4, timeout: int = 60) -> bytes:
    """Small GETs (arXiv API, movie tarball) with exponential backoff on transient errors."""
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (400, 403, 404, 410):  # permanent; no point retrying
                break
        except (OSError, http.client.HTTPException) as e:
            last_err = e
        wait = 5 * (2 ** attempt)
        print(f"    retry {attempt + 1}/{retries} after error ({last_err}); sleeping {wait}s")
        time.sleep(wait)
    raise RuntimeError(f"GET failed: {url}: {last_err}")


def download_pdf(url: str, dest: Path) -> str | None:
    """Download with curl; returns an error message, or None on success.

    PDFs go through curl rather than urllib: with urllib, arXiv's CDN intermittently
    answered uncached PDFs with HTTP 406 and cut large transfers off mid-stream,
    while curl fetched the same URLs reliably.
    """
    cmd = ["curl", "--silent", "--show-error", "--fail", "--location",
           "--retry", "3", "--retry-delay", "5",
           "--user-agent", USER_AGENT, "--output", str(dest), url]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return "curl timed out"
    if res.returncode:
        return res.stderr.strip() or f"curl exit {res.returncode}"
    return None


# --------------------------------------------------------------------------- arXiv


def is_valid_pdf(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < MIN_PDF_BYTES:
        return False
    with path.open("rb") as f:
        head = f.read(5)
        f.seek(max(0, path.stat().st_size - 2048))
        tail = f.read()
    return head == b"%PDF-" and b"%%EOF" in tail


def fetch_candidates(category: str) -> list[dict]:
    """Return primary-category papers from the fixed date window, sorted by arXiv ID."""
    start_d, end_d = ARXIV_DATE_WINDOW
    query = f"cat:{category} AND submittedDate:[{start_d} TO {end_d}]"
    pool: dict[str, dict] = {}
    for page in range(ARXIV_MAX_PAGES):
        params = urllib.parse.urlencode({
            "search_query": query,
            "start": page * ARXIV_PAGE_SIZE,
            "max_results": ARXIV_PAGE_SIZE,
            "sortBy": "submittedDate",
            "sortOrder": "ascending",
        })
        for _ in range(3):
            root = ET.fromstring(http_get(f"{ARXIV_API}?{params}"))
            time.sleep(API_DELAY_S)
            total = int(root.findtext("os:totalResults", "0", NS))
            entries = root.findall("atom:entry", NS)
            # The API occasionally returns an empty page mid-result-set; retry those.
            if entries or page * ARXIV_PAGE_SIZE >= total:
                break
            print(f"    empty page {page} (total={total}); retrying")
        for e in entries:
            m = re.search(r"abs/([^v/]+(?:/\d+)?)v\d+$", e.findtext("atom:id", "", NS))
            prim = e.find("arxiv:primary_category", NS)
            if not m or prim is None or prim.get("term") != category:
                continue
            aid = m.group(1)
            pool[aid] = {
                "arxiv_id": aid,
                "primary_category": category,
                "title": " ".join(e.findtext("atom:title", "", NS).split()),
                "published": e.findtext("atom:published", "", NS),
            }
        print(f"    page {page}: {len(entries)} entries, {len(pool)} primary so far (total={total})")
        if len(pool) >= ARXIV_MIN_POOL or (page + 1) * ARXIV_PAGE_SIZE >= total:
            break
    return [pool[k] for k in sorted(pool)]


def build_arxiv(seen_ids: set[str]) -> list[dict]:
    manifest = []
    for category in ARXIV_CATEGORIES:
        print(f"\n[arXiv] {category}")
        out_dir = ARXIV_DIR / category
        out_dir.mkdir(parents=True, exist_ok=True)

        candidates = fetch_candidates(category)
        random.Random(SEED).shuffle(candidates)
        if len(candidates) < ARXIV_PER_CATEGORY:
            raise RuntimeError(f"only {len(candidates)} candidates for {category}")

        chosen: list[dict] = []
        for cand in candidates:
            if len(chosen) == ARXIV_PER_CATEGORY:
                break
            aid = cand["arxiv_id"]
            if aid in seen_ids:  # guard against duplicates across categories
                continue
            dest = out_dir / f"{aid.replace('/', '_')}.pdf"
            if not is_valid_pdf(dest):
                url = ARXIV_PDF.format(id=aid)
                print(f"  downloading {aid} ({len(chosen) + 1}/{ARXIV_PER_CATEGORY})")
                tmp = dest.with_suffix(".part")
                err = download_pdf(url, tmp)
                time.sleep(PDF_DELAY_S)
                if err is None and not is_valid_pdf(tmp):
                    err = "response is not a valid PDF"
                if err:
                    print(f"  ! skipping {aid}: {err}")
                    tmp.unlink(missing_ok=True)
                    continue
                tmp.replace(dest)
            seen_ids.add(aid)
            chosen.append({**cand, "file": dest.name, "pdf_url": ARXIV_PDF.format(id=aid),
                           "bytes": dest.stat().st_size,
                           "sha256": hashlib.sha256(dest.read_bytes()).hexdigest()})

        if len(chosen) < ARXIV_PER_CATEGORY:
            raise RuntimeError(f"could only obtain {len(chosen)} PDFs for {category}")

        # Drop anything in the folder that is not part of the selection (e.g. stale runs).
        keep = {c["file"] for c in chosen}
        for p in out_dir.iterdir():
            if p.name not in keep:
                print(f"  removing stale file {p.name}")
                p.unlink()
        manifest.extend(chosen)
    return manifest


# --------------------------------------------------------------------------- movie reviews


def build_movies() -> list[dict]:
    print("\n[movie reviews]")
    CACHE_DIR.mkdir(exist_ok=True)
    tarball = CACHE_DIR / "review_polarity.tar.gz"
    if not tarball.exists():
        print(f"  downloading {MOVIE_URL}")
        tarball.write_bytes(http_get(MOVIE_URL, timeout=300))
    extract_dir = CACHE_DIR / "review_polarity"
    if not (extract_dir / "txt_sentoken").is_dir():
        print("  extracting")
        with tarfile.open(tarball) as tf:
            tf.extractall(extract_dir, filter="data")

    manifest = []
    for out_name, src_name in MOVIE_CLASSES.items():
        src_dir = extract_dir / "txt_sentoken" / src_name
        files = sorted(p.name for p in src_dir.glob("*.txt"))
        picked = sorted(random.Random(SEED).sample(files, MOVIE_PER_CLASS))
        out_dir = MOVIE_DIR / out_name
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True)
        for name in picked:
            shutil.copyfile(src_dir / name, out_dir / name)  # byte-for-byte copy
            manifest.append({"label": out_name, "file": name, "source_path": f"txt_sentoken/{src_name}/{name}",
                             "sha256": hashlib.sha256((out_dir / name).read_bytes()).hexdigest()})
        print(f"  {out_name}: sampled {len(picked)} of {len(files)} files")
    return manifest


# --------------------------------------------------------------------------- output


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def validate() -> bool:
    ok = True
    print("\n=== Validation ===")
    total = 0
    for cat in ARXIV_CATEGORIES:
        d = ARXIV_DIR / cat
        files = list(d.iterdir()) if d.is_dir() else []
        pdfs = [p for p in files if p.suffix == ".pdf" and is_valid_pdf(p)]
        good = len(pdfs) == ARXIV_PER_CATEGORY and len(files) == len(pdfs)
        ok &= good
        total += len(pdfs)
        print(f"  {'OK  ' if good else 'FAIL'} arxiv/{cat:<15} {len(pdfs):>3} valid PDFs")
    print(f"       arxiv total          {total:>3}")
    total = 0
    for label in MOVIE_CLASSES:
        d = MOVIE_DIR / label
        files = list(d.iterdir()) if d.is_dir() else []
        txts = [p for p in files if p.suffix == ".txt" and p.stat().st_size > 0]
        good = len(txts) == MOVIE_PER_CLASS and len(files) == len(txts)
        ok &= good
        total += len(txts)
        print(f"  {'OK  ' if good else 'FAIL'} movie/{label:<15} {len(txts):>3} .txt files")
    print(f"       movie total          {total:>3}")
    print("ALL CHECKS PASSED" if ok else "VALIDATION FAILED")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clean", action="store_true", help="delete existing outputs first")
    ap.add_argument("--skip-arxiv", action="store_true")
    ap.add_argument("--skip-movies", action="store_true")
    args = ap.parse_args()

    if args.clean:
        for d in [*(ARXIV_DIR / c for c in ARXIV_CATEGORIES), *(MOVIE_DIR / c for c in MOVIE_CLASSES)]:
            shutil.rmtree(d, ignore_errors=True)

    if not args.skip_arxiv:
        write_csv(ARXIV_DIR / "manifest.csv", build_arxiv(set()))
    if not args.skip_movies:
        write_csv(MOVIE_DIR / "manifest.csv", build_movies())

    return 0 if validate() else 1


if __name__ == "__main__":
    sys.exit(main())
