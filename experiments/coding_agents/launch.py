"""Run Claude Code, Codex and OpenCode on the coding-agent task, each in a fresh workspace with
the llm-provenance agent skill installed and the settings in its environment.

    python launch.py [ROUNDS] [AGENT ...]   # default 3 rounds of all three agents, in parallel each round
    python launch.py 3 codex                # only Codex, three rounds

Before running, set these in your shell (never in a file here):
    OPENROUTER_API_KEY     pays for the model calls (OpenCode's own model also runs on it)
    PROVENANCE_PASSWORD    the password every run's Researcher ID gets
    PROVENANCE_EMAIL       the recovery email for those Researcher IDs
and log in to Claude Code and Codex once in a terminal.

Each run gets its own Researcher ID, coding-<tag>-<agent>-r<round>, created here beforehand
with `cli.py register --no-verify`, since no one is around to read a verification code.
Workspaces and transcripts go to ~/vouch_coding_agents/<tag>/round<N>/<agent>/.
"""
import datetime, glob, json, os, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
SKILL = os.path.join(REPO, "agent_skill", "skills", "llm-provenance")
CLI = os.path.join(SKILL, "scripts", "cli.py")
SERVER = os.environ.get("PROVENANCE_SERVER", "https://llm.data-provenance.net")
TIMEOUT = 20 * 60
PROMPT = ("Using the provenance logger, classify each abstract in abstracts.csv as cs.AI or math.PR "
          "with openai/gpt-5.4-nano at temperature 0, then tell me the accuracy.")
OPENCODE_MODEL = "openrouter/deepseek/deepseek-v4.1-flash"


def newest(pattern):
    hits = sorted(glob.glob(os.path.expanduser(pattern)))
    return hits[-1] if hits else None


CLAUDE = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or newest(
    "~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude")
CODEX = os.environ.get("CODEX_BIN") or shutil.which("codex") or newest(
    "~/.vscode/extensions/openai.chatgpt-*/bin/*/codex")
OPENCODE = os.environ.get("OPENCODE_BIN") or shutil.which("opencode")


def need(name):
    if not os.environ.get(name):
        raise SystemExit(f"set {name} first (see the top of this file)")


def version(binary):
    try:
        return subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    except OSError:
        return None


def create_researcher_id(rid):
    env = dict(os.environ, RESEARCHER_ID=rid, PROVENANCE_SERVER=SERVER)
    p = subprocess.run([sys.executable, CLI, "register", "--no-verify"], env=env, capture_output=True,
                       text=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0 and "already" not in (p.stdout + p.stderr).lower():
        raise SystemExit(f"couldn't create {rid}: {(p.stdout + p.stderr).strip()}")


def workspace(path, skill_parent):
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)
    shutil.copy(os.path.join(HERE, "abstracts.csv"), path)
    shutil.copytree(SKILL, os.path.join(path, skill_parent, "llm-provenance"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    subprocess.run(["git", "init", "-q"], cwd=path)
    return path


def agent_env(rid, ws):
    e = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "PROVENANCE_EMAIL")}
    # PWD must be the workspace: OpenCode takes its working folder from PWD, not from the
    # folder it was started in, and would otherwise work in whatever folder launched it.
    e.update(RESEARCHER_ID=rid, PROVENANCE_SERVER=SERVER, PWD=ws)
    return e


def jobs_for(round_dir, tag, n):
    jobs = {}
    rid = f"coding-{tag}-claude-r{n}"
    ws = workspace(os.path.join(round_dir, "claude"), ".claude/skills")
    settings = {"permissions": {"allow": ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "Skill", "TodoWrite"]},
                "autoMemoryEnabled": False}
    e = agent_env(rid, ws)
    e["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    jobs["claude"] = (rid, ws, [CLAUDE, "-p", PROMPT, "--output-format", "stream-json", "--verbose",
                                "--permission-mode", "default", "--settings", json.dumps(settings),
                                "--strict-mcp-config", "--disallowedTools", "WebSearch", "WebFetch"], e)

    rid = f"coding-{tag}-codex-r{n}"
    ws = workspace(os.path.join(round_dir, "codex"), ".agents/skills")
    jobs["codex"] = (rid, ws, [CODEX, "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write",
                               "-c", "sandbox_workspace_write.network_access=true", "-c", 'web_search="disabled"',
                               PROMPT], agent_env(rid, ws))

    rid = f"coding-{tag}-opencode-r{n}"
    ws = workspace(os.path.join(round_dir, "opencode"), ".claude/skills")
    e = agent_env(rid, ws)
    e["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    e["OPENCODE_CONFIG_CONTENT"] = json.dumps({
        "share": "disabled", "autoupdate": False,
        "provider": {"openrouter": {"options": {"apiKey": "{env:OPENROUTER_API_KEY}"}}},
        "permissions": [{"action": "*", "resource": "*", "effect": "allow"},
                        {"action": "webfetch", "resource": "*", "effect": "deny"},
                        {"action": "websearch", "resource": "*", "effect": "deny"},
                        {"action": "question", "resource": "*", "effect": "deny"}]})
    jobs["opencode"] = (rid, ws, [OPENCODE, "run", "--format", "json", "--auto", "-m", OPENCODE_MODEL, PROMPT], e)
    return jobs


def main():
    for name in ("OPENROUTER_API_KEY", "PROVENANCE_PASSWORD", "PROVENANCE_EMAIL"):
        need(name)
    for name, binary in (("Claude Code", CLAUDE), ("Codex", CODEX), ("OpenCode", OPENCODE)):
        if not binary and name.split()[0].lower() in " ".join(sys.argv[2:] or ["claude codex opencode"]):
            raise SystemExit(f"couldn't find {name}")
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    only = sys.argv[2:] or ["claude", "codex", "opencode"]
    tag = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    out = os.path.expanduser(f"~/vouch_coding_agents/{tag}")
    os.makedirs(out, exist_ok=True)
    meta = {"tag": tag, "server": SERVER, "prompt": PROMPT, "opencode_model": OPENCODE_MODEL,
            "versions": {"claude": version(CLAUDE), "codex": version(CODEX), "opencode": version(OPENCODE)},
            "runs": []}
    for n in range(1, rounds + 1):
        round_dir = os.path.join(out, f"round{n}")
        jobs = {k: v for k, v in jobs_for(round_dir, tag, n).items() if k in only}
        procs = {}
        for tool, (rid, ws, cmd, env) in jobs.items():
            create_researcher_id(rid)
            stdout = open(os.path.join(round_dir, f"{tool}.jsonl"), "w")
            stderr = open(os.path.join(round_dir, f"{tool}.err"), "w")
            procs[tool] = (rid, subprocess.Popen(cmd, cwd=ws, env=env, stdin=subprocess.DEVNULL,
                                                  stdout=stdout, stderr=stderr), time.time())
        for tool, (rid, p, t0) in procs.items():
            try:
                code = p.wait(timeout=max(1, TIMEOUT - (time.time() - t0)))
            except subprocess.TimeoutExpired:
                p.terminate()
                code = "timeout"
            secs = round(time.time() - t0)
            meta["runs"].append({"round": n, "agent": tool, "researcher_id": rid, "exit": code, "seconds": secs})
            print(f"round {n} {tool}: exit {code} after {secs}s", flush=True)
        json.dump(meta, open(os.path.join(out, "run.json"), "w"), indent=2)
    print(f"Done. Runs are in {out}. Check them with: python check.py {out}")


if __name__ == "__main__":
    main()
