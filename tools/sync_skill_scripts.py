"""Copy the LLM witness's command-line tool, verifier and public key into the agent skill.

The skill folder has to be complete on its own, because agents install it by copying just
that folder. Its scripts/ are copies of files in llm_witness/, so run this after changing
any of them, or after making your own key pair:

    python tools/sync_skill_scripts.py           # copy
    python tools/sync_skill_scripts.py --check   # only report files that differ
"""
import filecmp, os, shutil, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "llm_witness")
DST = os.path.join(ROOT, "agent_skill", "skills", "llm-provenance", "scripts")
FILES = ["cli.py", "verify.py", "pcc.py", os.path.join("keys", "witness_pk.mldsa87")]
REQUIREMENTS = "httpx\ncryptography>=48\n"


def main():
    check = "--check" in sys.argv[1:]
    stale = []
    for name in FILES:
        src, dst = os.path.join(SRC, name), os.path.join(DST, name)
        if os.path.exists(dst) and filecmp.cmp(src, dst, shallow=False):
            continue
        stale.append(name)
        if not check:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
    req = os.path.join(DST, "requirements.txt")
    if not os.path.exists(req) or open(req).read() != REQUIREMENTS:
        stale.append("requirements.txt")
        if not check:
            open(req, "w").write(REQUIREMENTS)
    if check and stale:
        sys.exit("These skill files differ from llm_witness/. Run python tools/sync_skill_scripts.py: "
                 + ", ".join(stale))
    print("Skill scripts are up to date." if not stale or check else "Updated: " + ", ".join(stale))


if __name__ == "__main__":
    main()
