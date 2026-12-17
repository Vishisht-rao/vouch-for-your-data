# cli.py reference

All commands: `PY SKILL_DIR/scripts/cli.py [--server URL] COMMAND ...`.
`--server` defaults to `$PROVENANCE_SERVER`. Use `https://llm.data-provenance.net` if unset.
Credentials come from `$OPENROUTER_API_KEY`, `$RESEARCHER_ID` and `$PROVENANCE_PASSWORD`. Never
pass the key or the password as a flag. Every command signs in with the Researcher ID and
password and only sees that ID's runs.

## register / whoami
`register` makes a new Researcher ID from `$RESEARCHER_ID`, `$PROVENANCE_PASSWORD` and
`$PROVENANCE_EMAIL` (or `--email ADDRESS`). It emails a 6-digit one-time verification code to
that address. With no terminal to type it into, it stops after sending; get the verification
code from the user and run the same command with `--code CODE`. `register --no-verify` skips the
verification code and leaves the email
unconfirmed; use it only when the user said the run is unattended or to skip the email check.
The email is the ID's recovery address. Ask the user for it if you don't have it, and tell them
what you're creating before you run it (see SKILL.md). `whoami` checks the sign-in.

Wherever a command takes `ID_OR_NAME`, use the Request ID or the name the run was given
(`--query-name`, `--batch-name`, `--merge-name`). If several runs share a name, `status`,
`download` and `results` use the newest and print a note. `retry`, `finalize`, `cancel` and
`merge` refuse and list the Request IDs, so use one of those instead.

## query: one prompt, waits for the answer
| Flag | Meaning |
|---|---|
| `--model` | OpenRouter model ID (required), e.g. `openai/gpt-5.4-nano` |
| `--prompt TEXT` / `--prompt-file FILE` | the prompt (`-` reads stdin) |
| `--files PATH ...` | attachments (PDF, image, text). A folder means every file directly in it |
| `--query-name NAME` | label for the run |
| `--temperature`, `--max-tokens` | common settings |
| `--param name=value` | any other OpenRouter parameter, repeatable (`--param seed=42 --param top_p=0.9`) |
| `--pdf-mode` | `auto` (default), `native`, `cloudflare`, `mistral` (paid OCR), `text` |
| `-o DIR` / `--no-save` | where to save record and receipt (default `./logs/<researcher_id>/`), or don't |
| `--json` | print `{request_id, query_name, status, model, output, hash, signed, error, record_path, receipt_path}` |

Exits non-zero if the request failed.

## batch: many requests, runs in the background
| Flag | Meaning |
|---|---|
| `--jsonl FILE` | one request per line (see jsonl.md) |
| `--prompt` / `--prompt-file` with `--files` | same prompt for every file, one request per file, `custom_id` = file name without extension |
| `--files PATH ...` | files referenced by the JSONL, or the files to run over. Folders allowed. Two different files with the same name are refused |
| `--model` | default model for lines that don't set one |
| `--temperature`, `--max-tokens`, `--param` | defaults for every line (a line's `model_params` wins) |
| `--batch-name NAME` | label for the run |
| `--pdf-mode` | as for query, for every item |

Prints the Request ID on stdout and returns at once. If every request succeeds the batch is
signed automatically (status `done`). If any fail it waits in `awaiting_finalize`.

## status ID_OR_NAME [--watch] [--json]
`--watch` polls until the run finishes (`done`, `awaiting_finalize` or `error`). For a batch,
`--json` gives `{status, completed, failed, requested_count, items: [{custom_id, status, model,
http_status, error_message, output_snippet, ...}]}`. `output_snippet` is only the first 500
characters. Use `results` for full outputs once the run is done.

## results ID_OR_NAME [-o FILE]
A finished run's answers, one row per request, taken from the signed record:
`custom_id, model, status, output, error, http_status` (plus `source` for a merged run, naming
the run each row came from). `-o x.csv` writes CSV, any other name writes JSONL, and without
`-o` JSONL goes to stdout. Failed requests are included with `status: failed`. It refuses an
unfinished run.

## download ID_OR_NAME [-o DIR]
Saves `<name>_record.json` and `<name>_receipt.json` (or `<request_id>_...` if unnamed) into
`DIR/<name>_<request_id>/`.

## retry ID_OR_NAME [--pdf-mode MODE]
Re-runs only the failed requests of a batch, in the background. Watch it with `status --watch`.

## finalize ID_OR_NAME
Signs a batch's successful requests and records which ones failed. Ask the user first.

## cancel ID_OR_NAME
Stops a running batch. Requests in progress finish, and the rest show as failed (`not run`), so
they can be retried.

## merge
`--jobs ID_OR_NAME ...` (runs on the server) and/or `--records FILE_OR_DIR ...` (record and
receipt files), `--merge-name NAME`, `-o DIR`. Combines finished runs into one new signed record.

## jobs [--json]
Lists every run of the signed-in Researcher ID.

## Error codes on failed requests
| Code | Meaning | What to do |
|---|---|---|
| 400 | rejected, often input too long or unreadable PDF | shorten the input, or retry with another `--pdf-mode` |
| 401 | API key missing or invalid | stop, tell the user |
| 402 | out of credits | stop, tell the user |
| 403 | access denied | stop, tell the user |
| 404 | model ID doesn't exist | fix the model ID |
| 429 | rate limited (already retried 3 times) | wait, then `retry` |
| 500, 502, 503, 504 | provider error or timeout (already retried 3 times) | `retry` |
| no code, `error_message` starts with `Aborted` | cancelled before it ran (shown as `not run` in the readable output) | `retry` |
