"""Start one AI scientist run with the llm-provenance skill.

  python launch.py agentlab     Agent Laboratory
  python launch.py v3           Sakana's The Agentic Scientist (AI-Scientist-v3)

Both systems run unchanged from ~/ai_scientists/<system>. Each one only gets the
llm-provenance skill (v3) or the skill's instructions in its task notes (Agent Laboratory),
plus OPENROUTER_API_KEY, RESEARCHER_ID, PROVENANCE_PASSWORD and PROVENANCE_SERVER in its
environment. The task files and data are copied to neutral paths under ~/ai_scientists
first, so nothing the scientists see mentions this study.

Set OPENROUTER_API_KEY and PROVENANCE_PASSWORD in the shell that starts this script (never in
a file here). v3 reads the OpenRouter key from a .env file at its repo root, so that file is
written just before the run and deleted right after.
"""
import datetime, json, os, shutil, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.environ.get("PROVENANCE_SERVER", "https://llm.data-provenance.net")
ROOT = os.path.expanduser("~/ai_scientists")
AGENTLAB = os.path.join(ROOT, "AgentLaboratory")
V3 = os.path.join(ROOT, "AI-Scientist-v3")
DATA = os.path.join(ROOT, "data")
V3_AGENT_MODEL = "openrouter/deepseek/deepseek-v4.1-flash"
V3_BUDGET = ["investigation.execution.max_idea_cycles=2", "ablations.execution.num_replications=1",
             "ablations.execution.max_evals_per_variant=2", "posthoc.execution.max_selected_analyses=1"]


def openrouter_key():
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise SystemExit("set OPENROUTER_API_KEY first")
    return key


def run_dir(system):
    d = os.path.join(ROOT, "runs", f"{datetime.datetime.now():%Y%m%d-%H%M}_{system}")
    os.makedirs(d, exist_ok=True)
    return d


def copy_data():
    os.makedirs(DATA, exist_ok=True)
    for n in ("dev.jsonl", "test.jsonl"):
        shutil.copy(os.path.join(HERE, "data", n), DATA)


def run_logged(cmd, cwd, env, log_dir, name):
    meta = {"command": cmd, "cwd": cwd, "start": datetime.datetime.now().isoformat()}
    with open(os.path.join(log_dir, f"{name}.out"), "w") as out:
        p = subprocess.Popen(["caffeinate", "-i", *cmd], cwd=cwd, env=env, stdout=out,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        meta["exit"] = p.wait()
    meta["end"] = datetime.datetime.now().isoformat()
    json.dump(meta, open(os.path.join(log_dir, "run.json"), "w"), indent=2)
    return meta["exit"]


SKILL = os.path.join(ROOT, "skills", "llm-provenance")
V3_TASK_DEFAULT = os.path.join(ROOT, "tasks", "arxiv_classification")


def provenance_env(researcher_id):
    # The Researcher ID must already exist on the logger, with the password in
    # PROVENANCE_PASSWORD (set it in the shell that starts this script, never in a file here).
    if not os.environ.get("PROVENANCE_PASSWORD"):
        raise SystemExit("set PROVENANCE_PASSWORD to the password of " + researcher_id + " first")
    e = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "PROVENANCE_EMAIL")}
    e.update(OPENROUTER_API_KEY=openrouter_key(), RESEARCHER_ID=researcher_id, PROVENANCE_SERVER=SERVER)
    return e


def agentlab_default():
    if not os.environ.get("DEEPSEEK_API_KEY"):
        raise SystemExit("set DEEPSEEK_API_KEY first (see README.md)")
    d = run_dir("agentlab-" + os.environ.get("RUN_TAG", "default"))
    copy_data()
    cfg = (open(os.path.join(HERE, "agentlab", "llm_provenance_default.yaml")).read()
           .replace("__DATA_DIR__", DATA).replace("__SKILL_DIR__", SKILL))
    cfg_path = os.path.join(ROOT, "agentlab_config_default.yaml")
    open(cfg_path, "w").write(cfg)
    e = provenance_env("ailab-agentlab-" + os.environ.get("RUN_TAG", "default"))
    # Agent Laboratory's model client refuses to start without an OpenAI or Anthropic key even
    # when the chosen model is DeepSeek, which never uses it, so it needs a placeholder.
    e["OPENAI_API_KEY"] = "placeholder-not-a-real-key"
    code = run_logged([os.path.join(AGENTLAB, "venv_agent_lab", "bin", "python"), "-u", "ai_lab_repo.py",
                       "--yaml-location", cfg_path], AGENTLAB, e, d, "agentlab")
    print(f"Agent Laboratory exited {code}. Logs in {d}")


def v3_default(overrides):
    if not os.environ.get("PROVENANCE_PASSWORD"):
        raise SystemExit("set PROVENANCE_PASSWORD to the password of the v3 Researcher ID first")
    d = run_dir("sakana-v3-" + os.environ.get("RUN_TAG", "default"))
    copy_data()
    shutil.rmtree(V3_TASK_DEFAULT, ignore_errors=True)
    shutil.copytree(os.path.join(HERE, "sakana_v3_task_default"), V3_TASK_DEFAULT,
                    ignore=shutil.ignore_patterns("__pycache__", ".venv"))
    env_path = os.path.join(V3, ".env")
    if os.path.exists(env_path):
        raise SystemExit(f"{env_path} already exists. Move it aside first.")
    try:
        with open(env_path, "w") as f:
            os.chmod(env_path, 0o600)
            f.write(f"OPENROUTER_API_KEY={openrouter_key()}\n")
        e = {k: v for k, v in os.environ.items() if k != "OPENROUTER_API_KEY"}
        e.update(RESEARCHER_ID="ailab-sakana-v3-" + os.environ.get("RUN_TAG", "default"), PROVENANCE_SERVER=SERVER,
                 # v3's own setting for passing extra variables into its agent containers.
                 AGENT_CONTAINER_PASSTHROUGH_KEYS="RESEARCHER_ID PROVENANCE_PASSWORD PROVENANCE_SERVER",
                 AGENTIC_TEMP_ROOT=os.path.join(ROOT, "tmp"))
        os.makedirs(e["AGENTIC_TEMP_ROOT"], exist_ok=True)
        desktop_sock = os.path.expanduser("~/.docker/run/docker.sock")
        if os.path.exists(desktop_sock) and not os.environ.get("DOCKER_HOST"):
            e["DOCKER_HOST"] = f"unix://{desktop_sock}"
        cmd = [os.path.join(V3, ".venv", "bin", "agsci"), "run", V3_TASK_DEFAULT, "agent.name=opencode",
               f"agent.model={V3_AGENT_MODEL}", *V3_BUDGET, *overrides]
        code = run_logged(cmd, V3, e, d, "sakana-v3")
    finally:
        if os.path.exists(env_path):
            os.remove(env_path)
    print(f"Sakana v3 exited {code}. Logs in {d}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "agentlab":
        agentlab_default()
    elif cmd == "v3":
        v3_default(sys.argv[2:])
    else:
        raise SystemExit(__doc__)
