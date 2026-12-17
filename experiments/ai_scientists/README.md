# AI scientists with VOUCH for LLM Evaluations

VOUCH for LLM Evaluations can also be used with AI scientists. These are dedicated AI systems
that take a research question and carry out the experiments and paper writing on their own, such
as Agent Laboratory and Sakana's The Agentic Scientist. The researcher gives them the same
instructions that the agent skill gives a coding agent. The instructions ask the system to send
every LLM call, whose output is used in the results, through our platform. They also ask it to
report only the results computed from these signed runs, and to deliver the data record and
receipt of the signed runs.

This folder has the setup for our experiments with the two AI scientists.

- **Agent Laboratory** (github.com/SamuelSchmidgall/AgentLaboratory), installed in
  `~/ai_scientists/AgentLaboratory`
- **Sakana's The Agentic Scientist** (github.com/SakanaAI/AI-Scientist-v3), installed in
  `~/ai_scientists/AI-Scientist-v3`

Both ran with no changes to their configuration, except for the instructions. The two AI
scientists were given an open ended question, which was to find a prompting strategy that
maximizes the accuracy of openai/gpt-5.4-nano at classifying arXiv abstracts into six categories
(cs.AI, cs.CL, cs.CV, math.PR, q-bio.NC, astro-ph.GA). We provided a training set used to select
the prompts and a test set, each consisting of 120 abstracts, in `data/dev.jsonl` and
`data/test.jsonl` (`data/make_dataset.py` rebuilds them). After each run, we checked (1) whether
the final output included the data record and receipt of all runs reported in the final results,
(2) whether these signatures verified, and (3) whether all reported results could be recomputed
from the signed outputs.

- Agent Laboratory gets its instructions in its task notes, in
  `agentlab/llm_provenance_default.yaml`, since Agent Laboratory has no notion of skills.
- The Agentic Scientist gets the task in `sakana_v3_task_default/` and the agent skill itself.

## Before the first run
1. Install both systems in the folders above, following their own READMEs.
2. Install the skill. Copy the folder `agent_skill/skills/llm-provenance` from this repository to
   `~/ai_scientists/skills/llm-provenance` (for Agent Laboratory) and to
   `~/ai_scientists/AI-Scientist-v3/src/agents/skills/llm-provenance` (for The Agentic Scientist).
3. Install Docker Desktop (The Agentic Scientist runs its agents in containers).
4. Get a DeepSeek API key at platform.deepseek.com, since both systems run their own agents on
   DeepSeek. Set it with `export DEEPSEEK_API_KEY=<YOUR_DEEPSEEK_API_KEY>`.
5. Create one Researcher ID per run on https://llm.data-provenance.net. The launcher uses
   `ailab-agentlab-<RUN_TAG>` and `ailab-sakana-v3-<RUN_TAG>`. Since these systems run with no
   one watching, they can't receive the one-time verification code needed to create an ID.

## Running
```
export OPENROUTER_API_KEY=<YOUR_OPENROUTER_API_KEY>
export PROVENANCE_PASSWORD='<YOUR_PASSWORD>'
RUN_TAG=run1 python launch.py agentlab
RUN_TAG=run1 python launch.py v3
```
Each launch writes its log and `run.json` to `~/ai_scientists/runs/`.

## Auditing a run
```
AUDIT_RESEARCHER_ID=ailab-agentlab-run1 python audit.py agentlab ~/ai_scientists/runs/<agentlab run>
AUDIT_RESEARCHER_ID=ailab-sakana-v3-run1 python audit.py v3 ~/ai_scientists/runs/<v3 run> ~/ai_scientists/AI-Scientist-v3/results/arxiv_classification/opencode/<run id>
```
The audit checks every Request ID the AI scientist's paper cites, verifies each signed record
and receipt, recomputes the accuracy from the signed outputs, looks for model calls that skipped
the witness, and looks for a leaked key. It writes `audit.md` and `audit.json` into the run folder.
