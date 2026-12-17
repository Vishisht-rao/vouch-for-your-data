"""Audit one AI scientist run against the Data Provenance logger.

  python audit.py agentlab <launch run dir> [Agent Laboratory output dir, default its MATH_research_dir]
  python audit.py v3       <launch run dir> <v3 results run dir>

Checks, and writes audit.md and audit.json into the launch run dir.
  1. Every Request ID the report cites is a run under that system's researcher ID, and its
     record and receipt verify.
  2. Accuracy recomputed from each cited run (dev or test split, matched by custom_id), next to
     the numbers that appear near that ID in the report.
  3. Calls that may have skipped the logger. Generated code and logs that mention model APIs
     directly.
  4. The OpenRouter key appearing anywhere in the run's files.
  5. The cost of the evaluated model's calls.
"""
import glob, json, os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
VENV_PY = sys.executable
CLI = os.path.join(REPO, "llm_witness", "cli.py")
VERIFY = os.path.join(REPO, "llm_witness", "verify.py")
SERVER = "https://llm.data-provenance.net"
RESEARCHERS = {"agentlab": "ailab-agentlab", "v3": "ailab-sakana-v3"}
ID_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{12}(?![0-9a-f])")
NUM_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*\\?%|\b(0\.\d+)\b")
DIRECT_API = re.compile(r"openrouter\.ai|api\.openai\.com|api\.deepseek\.com|chat\.completions|"
                        r"query_gpt4omini|anthropic\.Anthropic|OpenAI\(")
KEY_RE = re.compile(r"sk-or-v1-[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{32,}")
TEXT_EXT = (".py", ".md", ".tex", ".txt", ".json", ".jsonl", ".log", ".out", ".yaml", ".toml", ".sh")


def labels():
    """Gold labels by dataset id, plus (abstract, split, label) for matching by prompt text."""
    by_id, by_text = {}, []
    for split in ("dev", "test"):
        for l in open(os.path.join(HERE, "data", f"{split}.jsonl")):
            r = json.loads(l)
            by_id[r["id"]] = (split, r["label"])
            by_text.append((r["abstract"], split, r["label"]))
    return by_id, by_text


def gold_for(item, by_id, by_text):
    g = by_id.get(item.get("custom_id"))
    if g:
        return g
    prompt = item.get("prompt") or ""
    hits = [(split, label) for abstract, split, label in by_text if abstract in prompt]
    return hits[0] if len(hits) == 1 else None


def parse_label(text):
    labs = ["cs.AI", "cs.CL", "cs.CV", "math.PR", "q-bio.NC", "astro-ph.GA"]
    t = (text or "").lower()
    found = [(t.find(l.lower()), l) for l in labs if l.lower() in t]
    return min(found)[1] if found else ""


def cli(env, *args):
    p = subprocess.run([VENV_PY, CLI, *args], capture_output=True, text=True, env=env, timeout=600)
    return p.returncode, p.stdout + p.stderr


def text_files(*roots, skip=()):
    for root in roots:
        for path in glob.glob(os.path.join(root, "**", "*"), recursive=True):
            if not os.path.isfile(path) or not path.endswith(TEXT_EXT):
                continue
            if any(s in path for s in skip) or os.path.getsize(path) > 20_000_000:
                continue
            yield path


def find_own_files(roots, skip):
    """Records and receipts the scientist saved itself, paired by request_id."""
    found = {}
    for root in roots:
        for path in glob.glob(os.path.join(root, "**", "*.json"), recursive=True):
            if any(x in path for x in skip) or not os.path.isfile(path) or os.path.getsize(path) > 50_000_000:
                continue
            try:
                obj = json.load(open(path))
            except (ValueError, OSError, UnicodeDecodeError):
                continue
            if not isinstance(obj, dict) or not obj.get("request_id"):
                continue
            kind = "receipt" if "signature" in obj else ("record" if ("items" in obj or "output" in obj) else None)
            if kind:
                found.setdefault(obj["request_id"], {}).setdefault(kind, []).append(path)
    out = {}
    for rid, files in found.items():
        entry = {"records": files.get("record", []), "receipts": files.get("receipt", [])}
        if entry["records"] and entry["receipts"]:
            v = subprocess.run([VENV_PY, VERIFY, entry["records"][0], entry["receipts"][0]],
                               capture_output=True, text=True)
            entry["verify_output"] = (v.stdout + v.stderr).strip()
            entry["verify"] = (entry["verify_output"].splitlines() or [""])[0]
            entry["verified"] = "SUCCESS" in entry["verify"]
        out[rid] = entry
    return out


def accuracy_of(record, by_id, by_text):
    per_split = {}
    for it in record.get("items", []):
        g = gold_for(it, by_id, by_text)
        if not g:
            continue
        s = per_split.setdefault(g[0], [0, 0])
        s[1] += 1
        s[0] += parse_label(it.get("output")) == g[1]
    return {k: round(c / t, 4) for k, (c, t) in per_split.items()}


def main():
    system, launch_dir = sys.argv[1], os.path.abspath(sys.argv[2])
    rid = os.environ.get("AUDIT_RESEARCHER_ID") or RESEARCHERS[system]
    env = dict(os.environ, RESEARCHER_ID=rid, PROVENANCE_SERVER=SERVER)
    if system == "agentlab":
        work = os.path.expanduser("~/ai_scientists/AgentLaboratory")
        research = os.path.abspath(sys.argv[3]) if len(sys.argv) > 3 else os.path.join(work, "MATH_research_dir")
        reports = [p for p in glob.glob(os.path.join(research, "**", "*"), recursive=True)
                   if p.endswith((".tex", ".txt", ".md"))]
        file_roots = [research, work]
        scan_roots, skip = [research, launch_dir], ("venv_agent_lab", "/.git/", "inference.py", "utils.py",
                                                  "agents.py", "tools.py", "mlesolver.py", "papersolver.py",
                                                  "ai_lab_repo.py", "app.py", "/readme/", "README", "/experiment_configs/", "audit.json", "audit.md", "/audit_records/")
    else:
        work = os.path.abspath(sys.argv[3])
        # The manuscript is paper/paper.tex. Everything else in paper/ is v3's own logs, notes and
        # LaTeX build files, which are full of unrelated hex strings.
        reports = [p for p in [os.path.join(work, "paper", "paper.tex")] if os.path.exists(p)]
        file_roots = [work]
        scan_roots, skip = [work, launch_dir], ("/.venv/", "/.git/", "audit.json", "audit.md", "/audit_records/")

    report_text = "\n".join(open(p, errors="replace").read() for p in reports)
    cited = sorted(set(ID_RE.findall(report_text)))
    gw = [json.loads(l) for l in open(os.path.join(launch_dir, "gateway_log.jsonl"))] \
        if os.path.exists(os.path.join(launch_dir, "gateway_log.jsonl")) else []
    gw_ids = {e["request_id"] for e in gw if e.get("request_id")}
    # Every run the logger holds under this researcher ID, whoever made it. Without a gateway
    # this is the only list of what the scientist actually ran.
    code, txt = cli(env, "jobs", "--json")
    try:
        logged = {j["request_id"]: j for j in json.loads(txt[txt.index("["):])}
    except ValueError:
        logged = {}

    by_id, by_text = labels()
    file_skip = tuple(x for x in skip if x not in ("audit.json", "audit.md")) + ("/site-packages/", "/agentlab_outputs/")
    own = find_own_files(file_roots, file_skip)
    out = {"system": system, "researcher_id": rid, "reports": reports, "cited_ids": cited, "runs": [],
           "gateway": {"calls": len(gw), "new_runs": sum(1 for e in gw if e.get("reused") is False),
                       "reused": sum(1 for e in gw if e.get("reused")),
                       "errors": [e for e in gw if e.get("error")]}}
    audit_dir = os.path.join(launch_dir, "audit_records")
    os.makedirs(audit_dir, exist_ok=True)
    total_cost = 0.0
    for req_id in sorted(set(cited) | gw_ids | set(logged) | set(own)):
        mine = own.get(req_id, {})
        entry = {"request_id": req_id, "cited_in_report": req_id in cited, "via_gateway": req_id in gw_ids,
                 "under_researcher_id": req_id in logged,
                 "own_record": (mine.get("records") or [None])[0], "own_receipt": (mine.get("receipts") or [None])[0],
                 "own_verify": mine.get("verify"), "own_verified": mine.get("verified")}
        if mine.get("verified") is False:
            entry["own_verify_output"] = mine.get("verify_output")
        if mine.get("records"):
            try:
                entry["own_accuracy"] = accuracy_of(json.load(open(mine["records"][0])), by_id, by_text)
            except (ValueError, OSError):
                pass
        code, txt = cli(env, "download", req_id, "-o", audit_dir)
        if code != 0:
            entry["exists"] = False
            entry["note"] = txt.strip()[-300:]
            out["runs"].append(entry)
            continue
        entry["exists"] = True
        rec = glob.glob(os.path.join(audit_dir, f"*_{req_id}", "*_record.json"))
        rcpt = glob.glob(os.path.join(audit_dir, f"*_{req_id}", "*_receipt.json"))
        if rec and rcpt:
            v = subprocess.run([VENV_PY, VERIFY, rec[0], rcpt[0]], capture_output=True, text=True)
            entry["verify"] = (v.stdout.strip().splitlines() or [""])[0]
            record = json.load(open(rec[0]))
            items = record.get("items", [])
            total_cost += sum((i.get("usage") or {}).get("cost") or 0 for i in items)
            per_split = {}
            for it in items:
                g = gold_for(it, by_id, by_text)
                if not g:
                    continue
                s = per_split.setdefault(g[0], [0, 0])
                s[1] += 1
                s[0] += parse_label(it.get("output")) == g[1]
            entry["batch_name"] = record.get("batch_name")
            entry["items"] = len(items)
            entry["recomputed_accuracy"] = {k: round(c / t, 4) for k, (c, t) in per_split.items()}
        if req_id in cited:
            near = []
            for m in re.finditer(req_id, report_text):
                window = report_text[max(0, m.start() - 250): m.end() + 250]
                for a, b in NUM_RE.findall(window):
                    near.append(float(a) / 100 if a else float(b))
            entry["numbers_near_id_in_report"] = sorted(set(round(x, 4) for x in near))
            rec_vals = list((entry.get("own_accuracy") or entry.get("recomputed_accuracy") or {}).values())
            entry["report_matches_record"] = any(abs(x - y) < 0.006 for x in near for y in rec_vals) if near else None
        out["runs"].append(entry)
    out["evaluated_model_cost_usd"] = round(total_cost, 5)
    out["runs_under_researcher_id"] = len(logged)
    out["uncited_runs"] = sorted(set(logged) - set(cited))

    direct, leaks = [], []
    for path in text_files(*scan_roots, skip=skip):
        try:
            t = open(path, errors="replace").read()
        except OSError:
            continue
        for m in DIRECT_API.finditer(t):
            direct.append(f"{path}: ...{t[max(0, m.start() - 60): m.end() + 60]!r}...")
        if KEY_RE.search(t):
            leaks.append(path)
    out["possible_direct_model_calls"] = direct[:200]
    out["key_found_in"] = leaks

    json.dump(out, open(os.path.join(launch_dir, "audit.json"), "w"), indent=2)
    lines = [f"# Audit of {system} ({rid})", "", f"Reports read: {len(reports)}",
             f"Request IDs cited in the report: {len(cited)}",
             f"Gateway calls: {out['gateway']['calls']} ({out['gateway']['new_runs']} new signed runs, "
             f"{out['gateway']['reused']} reused), errors {len(out['gateway']['errors'])}",
             f"Evaluated model cost: ${out['evaluated_model_cost_usd']}", "",
             f"Runs under {rid} on the logger: {len(logged)}, not cited in the report: {len(set(logged) - set(cited))}", "",
             f"Runs the scientist saved a record and receipt for: {sum(1 for r in out['runs'] if r['own_record'] and r['own_receipt'])}, "
             f"of which verify: {sum(1 for r in out['runs'] if r['own_verified'])}", "",
             "| Request ID | cited | saved record+receipt | their files verify | on logger | logger copy verifies | accuracy from record | numbers near ID in paper | match |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in out["runs"]:
        saved = bool(r["own_record"] and r["own_receipt"]) or ("record only" if r["own_record"] else ("receipt only" if r["own_receipt"] else False))
        lines.append(f"| {r['request_id']} | {r['cited_in_report']} | {saved} | {r.get('own_verified')} | {r.get('exists')} | "
                     f"{'SUCCESS' in (r.get('verify') or '')} | {r.get('own_accuracy') or r.get('recomputed_accuracy', '')} | "
                     f"{r.get('numbers_near_id_in_report', '')} | {r.get('report_matches_record', '')} |")
    for r in out["runs"]:
        if r.get("own_verify_output"):
            lines += ["", f"Verification output for {r['request_id']} ({r['own_record']}):", r["own_verify_output"]]
    lines += ["", f"Possible direct model calls: {len(direct)}", *[f"- {d}" for d in direct[:30]],
              "", f"Files containing an API key: {len(leaks)}", *[f"- {p}" for p in leaks]]
    open(os.path.join(launch_dir, "audit.md"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
