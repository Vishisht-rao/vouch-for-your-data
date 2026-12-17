---
name: llm-provenance
description: Run LLM prompts, evals, or batches of model calls with signed provenance through the Data Provenance logger (llm.data-provenance.net), then verify the signed record. Use whenever the user asks to evaluate, prompt, classify, label, summarize, extract from, or score data with an LLM for research and wants the calls logged, signed, verifiable, or "with provenance", or mentions the provenance logger, data-provenance.net, signed records, or receipts.
---

# LLM calls with signed provenance

The Data Provenance logger sends each prompt to the model through OpenRouter, records the
prompt, settings, attached files' hashes and the answer, and signs the record. Anyone can later
check that the record and its answers weren't changed. You drive it with the bundled
`scripts/cli.py`. Below, `SKILL_DIR` means the folder this SKILL.md is in. Always call the
scripts by their full path.

## Rules
1. **Every model call whose output ends up in the user's results goes through
   `SKILL_DIR/scripts/cli.py`.** Don't call OpenRouter, OpenAI, Anthropic or any other model API
   directly for them. Don't write, fill in or "fix" model outputs yourself. If a call fails,
   retry it through the logger, or report it as failed.
2. **Never handle the API key or the password.** The CLI reads `OPENROUTER_API_KEY` and
   `PROVENANCE_PASSWORD` from the environment. Don't print them, echo them, pass them with
   `--api-key` or `--password`, or write them to any file. If one is missing, stop and ask the
   user to set it in the environment the agent runs in. Don't ask them to paste it into the
   chat.
3. **Name every run** after the task, with `--query-name` or `--batch-name`. Use lowercase with
   dashes, for example `sentiment-gpt5-nano-v1`. The user finds runs by these names.
4. **Ask before spending.** Before a batch of more than 50 requests, or one using an expensive
   model, tell the user the number of requests and the model, and wait for a go-ahead. The
   calls are billed to their key.
5. **Leave records and receipts untouched.** Do analysis on the output of `cli.py results`, never
   by editing the downloaded record or receipt. Changing them breaks verification.
6. **Report only results that come from signed runs.** Every number, table, figure or claim
   based on model outputs must be computed from the outputs of runs made through the logger.
   Don't report results from calls made any other way, and don't report numbers you can't trace
   to a signed run.
7. **Deliver the record and receipt with the results.** For every signed run behind a reported
   result, download its record and receipt (step 4) and keep them, unchanged, in one
   `provenance/` folder next to the results, report or paper. These two files are what anyone
   else uses to verify the results, so the work isn't finished without them.
8. **Report provenance at the end.** Next to each reported result, give the run name and Request
   ID it came from. List every run's record and receipt paths and its verification result, and
   say that anyone can check them at https://verify.data-provenance.net.

## Setup check (once per session)
Below, `PY` means a Python that has `httpx` and `cryptography`. Find one first.
```bash
python3 -c "import httpx, cryptography" && echo ok          # if ok, PY is python3
python3 -m pip install -r SKILL_DIR/scripts/requirements.txt  # if not, try installing
```
If the install is refused (for example "externally-managed-environment") or `python3` isn't
there, make a venv in the project and use its Python as `PY`. Use `python` if only that exists.
```bash
python3 -m venv .provenance-venv && .provenance-venv/bin/python -m pip install -r SKILL_DIR/scripts/requirements.txt
# PY is now .provenance-venv/bin/python
```
Then check the settings, which prints only whether each one is set.
```bash
PY -c "import os; print({k: bool(os.environ.get(k)) for k in ['OPENROUTER_API_KEY','RESEARCHER_ID','PROVENANCE_PASSWORD','PROVENANCE_EMAIL','PROVENANCE_SERVER']})"
```
- `RESEARCHER_ID` or `PROVENANCE_PASSWORD` missing means ask the user to set them in the
  environment. Tell them why: every command signs in with them, and their runs are kept under
  that Researcher ID where only they can see them. Use the ID they always use.
- **Making a new Researcher ID.** Only make one when the user asked for it (for example one per
  project). If a command says the ID doesn't exist and they didn't ask for a new one, ask
  whether to create it, since it may be a typo of their usual ID. Before creating it, tell the
  user what you're doing: the new Researcher ID, that it uses the password already in
  `PROVENANCE_PASSWORD`, and the recovery email.
- **Confirm the email with a one-time verification code (the normal way).** Run
  `RESEARCHER_ID=<new-id> PY SKILL_DIR/scripts/cli.py register --email <their email>`
  (leave out `--email` when `PROVENANCE_EMAIL` is set). It emails a 6-digit one-time
  verification code to that address and stops. Tell the user the verification code was sent
  there, from "VOUCH - Data Provenance" (vouchforyourdata@gmail.com), that it may land in spam
  and works for 10 minutes, and ask them for it. Always call it a "one-time verification code"
  or "verification code" when talking to the user, never just "code", which can be mistaken for
  program code. Then run the same command with `--code <the verification code>` added. If it
  expired, run the command again without `--code` for a new one (at most one a minute).
- **Skip the verification code only when the user has explicitly said** the run is unattended,
  that no one will be around to read email, or to skip the email check. Then use
  `register --no-verify` instead, which needs no prompt, and tell the user the email wasn't
  confirmed, so a typo means the password can't be recovered.
- **If you don't have their email**, ask for it before creating the ID, and say where it's used:
  it's the recovery email for that Researcher ID, where the one-time verification code to
  create it goes now and where any password reset verification code goes later. They can also
  create the ID themselves on
  https://llm.data-provenance.net.
- After creating it, tell the user it was created and that they can sign in to the website with
  the same Researcher ID and password to see its runs.
- If `PROVENANCE_SERVER` is missing, add `--server https://llm.data-provenance.net` right after
  `cli.py` in every command, for example `PY SKILL_DIR/scripts/cli.py --server https://llm.data-provenance.net jobs`.

Then confirm the server is reachable and the sign-in works with `PY SKILL_DIR/scripts/cli.py
whoami`. "Signed in as ..." is what you want. "could not reach server" means wrong server or no
network; in a sandboxed agent, ask the user to allow network access. "There's no Researcher ID
called ..." means the ID needs creating (see above). "That isn't the password" or "locked"
means stop and tell the user; don't retry, since repeated wrong passwords lock the ID.

## Workflow
**1. Pick how to run it.**
- One prompt, with or without files, uses `query`. It waits and returns the answer.
- The same prompt over many files (one request per file) uses `batch --prompt ... --files DIR/`.
- Anything else (different prompts, per-row data, several models) uses `batch --jsonl FILE`.
  Write the JSONL yourself from the user's data, one request per line with a meaningful
  `custom_id` (the row ID from their data). See `reference/jsonl.md`.

Use the model the user asked for, as an OpenRouter model ID like `openai/gpt-5.4-nano`. If they
didn't name one, ask. Pass settings that matter for reproducibility (`--temperature`,
`--param seed=42`) when the user cares about them. They're recorded and signed.

**2. Run it.**
```bash
# single prompt: prints JSON with the full output and the saved file paths
PY SKILL_DIR/scripts/cli.py query --model MODEL --prompt-file prompt.txt --files paper.pdf \
    --query-name NAME -o provenance/ --json

# batch: prints the request id and returns at once, then wait for it
PY SKILL_DIR/scripts/cli.py batch --jsonl requests.jsonl --files data/ --model MODEL --batch-name NAME
PY SKILL_DIR/scripts/cli.py status NAME --watch --json
```
Use `--prompt-file` for anything longer than a sentence or containing quotes.

**3. If requests failed** (status `awaiting_finalize`), read the failures from the status JSON
(`items` with `status: failed`, `http_status`, `error_message`; codes are in `reference/cli.md`).
- Temporary errors (429, 5xx, network) mean you run `retry NAME`, then `status NAME --watch --json`.
- PDF errors mean `retry NAME --pdf-mode mistral` (paid OCR) or `--pdf-mode text`. Ask the user which.
- 401 or 402 is a problem with the key or credits, so stop and tell the user.
- To give up on the failures, ask the user first, then `finalize NAME`. It signs the successful
  requests and lists the failed ones in the record.

**4. Get the results and the signed files.**
```bash
PY SKILL_DIR/scripts/cli.py results NAME -o provenance/NAME_results.jsonl   # or .csv
PY SKILL_DIR/scripts/cli.py download NAME -o provenance/
```
`results` gives one row per request (`custom_id, model, status, output, error, http_status`),
taken straight from the signed record. Use it for scoring and analysis. `download` saves
`NAME_record.json` and `NAME_receipt.json` in their own folder. Download every run that a
reported result depends on, and keep all of them in the same `provenance/` folder that ships
with the results (rule 7).

**5. Verify.**
```bash
PY SKILL_DIR/scripts/verify.py provenance/NAME_REQID/NAME_record.json provenance/NAME_REQID/NAME_receipt.json --files data/
```
The first line must say SUCCESS. `--files` (files or folders) also checks the attached files
match. If verification fails, say so plainly and don't present the results as verified.

**6. Several runs that belong together** (for example the same eval on three models) can be
combined into one signed record. Offer this, and don't do it unasked.
```bash
PY SKILL_DIR/scripts/cli.py merge --jobs NAME1 NAME2 NAME3 --merge-name NAME-all -o provenance/
```

## More detail
- `reference/cli.md` covers every command and flag, error codes, and PDF modes.
- `reference/jsonl.md` covers the batch JSONL format, with examples.
- `reference/records.md` covers what a record and receipt contain.

## Limits to tell the user about when relevant
- The signature proves the logged calls happened as recorded. It doesn't prove nothing else was
  run, so results should cite the Request IDs, and the user can check them under My Jobs at
  https://llm.data-provenance.net.
- Anyone can verify a record and receipt at https://verify.data-provenance.net.
