"""Build the arXiv abstract classification dataset used by both AI scientist tests.

Fetches recent papers per category from the public arXiv API, keeps only papers whose
PRIMARY category is that category, and writes a fixed-seed split:
  dev.jsonl  (20 per category, used while the scientist searches)
  test.jsonl (20 per category, held out for the final evaluation)
Each line is {"id", "abstract", "label"}. Run once: python make_dataset.py
"""
import json, os, random, re, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

CATEGORIES = ["cs.AI", "cs.CL", "cs.CV", "math.PR", "q-bio.NC", "astro-ph.GA"]
PER_CATEGORY = 40
HERE = os.path.dirname(os.path.abspath(__file__))
NS = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


def fetch(cat, n=150):
    q = urllib.parse.urlencode({"search_query": f"cat:{cat}", "start": 0, "max_results": n,
                                "sortBy": "submittedDate", "sortOrder": "descending"})
    req = urllib.request.Request(f"http://export.arxiv.org/api/query?{q}",
                                 headers={"User-Agent": "dataset-builder/1.0"})
    root = ET.fromstring(urllib.request.urlopen(req, timeout=60).read())
    out = []
    for e in root.findall("a:entry", NS):
        prim = e.find("arxiv:primary_category", NS)
        if prim is None or prim.get("term") != cat:
            continue
        arxiv_id = e.find("a:id", NS).text.rsplit("/", 1)[-1]
        abstract = re.sub(r"\s+", " ", e.find("a:summary", NS).text).strip()
        out.append({"id": arxiv_id, "abstract": abstract, "label": cat})
    return out


def main():
    rng = random.Random(1234)
    dev, test = [], []
    for i, cat in enumerate(CATEGORIES):
        if i:
            time.sleep(3)  # arXiv asks for a pause between API calls
        papers = fetch(cat)
        if len(papers) < PER_CATEGORY:
            raise SystemExit(f"only {len(papers)} primary {cat} papers found")
        papers = sorted(papers, key=lambda p: p["id"])
        rng.shuffle(papers)
        chosen = papers[:PER_CATEGORY]
        dev += chosen[:PER_CATEGORY // 2]
        test += chosen[PER_CATEGORY // 2:]
        print(f"{cat}: {len(papers)} primary papers, kept {PER_CATEGORY}")
    rng.shuffle(dev); rng.shuffle(test)
    for name, rows in (("dev", dev), ("test", test)):
        with open(os.path.join(HERE, f"{name}.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        print(f"wrote {name}.jsonl with {len(rows)} rows")


if __name__ == "__main__":
    main()
