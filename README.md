# VOUCH for Your Data

![The VOUCH workflow. A researcher collects data, the witness records it and signs a receipt, the researcher publishes the data and the signed receipt, and anyone with the public key can check the receipt.](docs/vouch_overview.png)

This repository contains the code for VOUCH (Verified Observation Under Cryptographic Hashing), a
tool that allows researchers to collect or generate data in a way that others can later verify
that the data has not been fabricated or altered. It currently supports two types of research:
surveys conducted through Qualtrics and experiments involving LLM API calls.

For each of these workflows, we build a *witness* system. A witness is a piece of software that
observes each data record at the moment it is created and emits a cryptographically signed
receipt of the data record it observed. The witness generates two related keys: a private key,
which it keeps secret and uses to sign the data, and a public key, which it makes openly
available to anyone. While only the private key can produce a valid signed receipt, anyone
holding the public key can use it to check whether a given dataset matches what the witness
originally signed. This means any external party, such as a journal editor or a reviewer, can
independently verify the authenticity of published data without needing any access to the
witness itself.

This is the code for the paper *VOUCH For Your Data: Establishing Research Data Provenance
through Cryptographic Witnessing* by Vishisht Rao, Lujo Bauer and Nihar B. Shah (Carnegie Mellon
University).

## Using VOUCH without running anything
We host both witness systems, so researchers and verifiers don't need to run anything from this
repository. Our tutorial explains both how to incorporate VOUCH into your research and how to
verify data collected or generated using VOUCH.

- Tutorial: https://tutorial.data-provenance.net
- The UI to download survey responses and the receipt: https://qualtrics.data-provenance.net
- The UI to make LLM API calls: https://llm.data-provenance.net
- The verification UI: https://verify.data-provenance.net

This repository is for anyone who wants to read the code, verify data offline, or run VOUCH
themselves with their own keys ([see below](#running-vouch-with-your-own-keys)).

## What's in this repository

### VOUCH for Survey Data ([`survey_witness/`](survey_witness/))
To use VOUCH for Survey Data, the researcher builds and distributes their survey on Qualtrics
exactly as they normally would. The only change is a one-time setup of the "Workflows" module,
so that each response is automatically sent to our witness as it is received. Once the survey is
closed, the researcher requests the data and signature through our portal. The witness then
reads the emails, verifies the URL in each response's email, stores all the responses in a JSONL
file, and converts it into a more readable format. This final dataset file is hashed and signed
using the private key, and then both artifacts are returned to the researcher.

### VOUCH for LLM Evaluations ([`llm_witness/`](llm_witness/))
VOUCH for LLM Evaluations is built as a wrapper around OpenRouter, a unified API platform that
gives developers access to hundreds of LLMs from dozens of providers through a single,
consistent API. We take the input prompts provided by the researcher, along with their
OpenRouter API key, and make an API call to OpenRouter. The LLM responses are returned to our
witness, which signs them and returns them to the researcher. The researcher can send a single
prompt, a single prompt with files such as PDFs, or a batch of requests as a JSONL file. They can
also upload several signed (data record, receipt) pairs and get back a single signature across
all of them. The folder has the server, the web interface (`static/index.html`) and the
command-line tool (`cli.py`).

### Verification
Anyone holding the public key can use it to check whether a given dataset matches what the
witness originally signed. `survey_witness/verify_data.py` and `llm_witness/verify.py` do this
check (see [Verifying offline](#verifying-offline)), and so does our verification UI at
https://verify.data-provenance.net.

### Agent skill ([`agent_skill/`](agent_skill/))
Researchers have started automating more of their workflows using AI coding agents such as
Claude Code, Codex, and OpenCode, which write and execute code based on user instructions. If
these coding agents are tasked with conducting an experiment that involves LLM-based evaluations,
they tend to call each LLM provider's API directly. We can instead have these agents make LLM API
calls through our witness system by packaging our provenance method as an agent skill. This is a
folder containing instructions for the agent with reference documentation and our command-line
tool, which the agent refers to whenever it needs to make API calls. The skill instructs the
agent to send every LLM call through our platform, download the data record and receipt, and make
these files available after the complete execution of the task.

To install it in Claude Code, run these two commands.
```
claude plugin marketplace add Vishisht-rao/vouch-for-your-data
claude plugin install llm-provenance@vouch
```
To install it in Codex, run these two commands.
```
codex plugin marketplace add Vishisht-rao/vouch-for-your-data
codex plugin add llm-provenance@vouch
```
For OpenCode, or to install it by hand, copy the folder `agent_skill/skills/llm-provenance` into
`~/.claude/skills/` or `~/.agents/skills/`. The tutorial explains the settings the skill needs.

### Experiments ([`experiments/`](experiments/))
We tested whether autonomous systems can use VOUCH for LLM Evaluations without human
intervention. These experiments check whether each system routes its LLM calls through our
platform, delivers the signed records and receipts, and reports results derived from these
signed records.
- [`experiments/coding_agents/`](experiments/coding_agents/): Claude Code, Codex, and OpenCode
  with DeepSeek V4.1 Flash, with the setup and the results of every run.
- [`experiments/ai_scientists/`](experiments/ai_scientists/): Agent Laboratory and The Agentic
  Scientist.

### User study ([`user_study/`](user_study/))
The documents and projects given to the participants of our user study.

## Public keys
We generate each key pair using ML-DSA, a post-quantum digital signature algorithm standardized
by NIST (we use ML-DSA-87), and sign a SHA-256 hash of the data. Each witness has its own key
pair. The public keys of our hosted witnesses are:

- VOUCH for Survey Data: [`survey_witness/witness_pk.mldsa87`](survey_witness/witness_pk.mldsa87)
- VOUCH for LLM Evaluations: [`llm_witness/keys/witness_pk.mldsa87`](llm_witness/keys/witness_pk.mldsa87)

The private keys are not shared here.

## Verifying offline
You need Python 3.10 or newer.
```
pip install "cryptography>=48"

# A survey dataset. Run it from survey_witness/, where its public key is.
cd survey_witness
python verify_data.py --data <PATH_TO_DATASET>_canonical.jsonl --receipt <PATH_TO_DATASET>_receipt.json
cd ..

# An LLM data record. Add --files with the files that were attached to the prompts, if any.
python llm_witness/verify.py <NAME>_record.json <NAME>_receipt.json --files <FILES_OR_FOLDER>
```
The first line of the output says SUCCESS or FAILURE.

## Running VOUCH with your own keys
Anyone can run their own witnesses, for example a conference or journal that wants to hold the
private keys itself. Receipts from your witnesses then verify only with your public keys.

**1. Install.** You need Python 3.10 or newer.
```
git clone https://github.com/Vishisht-rao/vouch-for-your-data.git
cd vouch-for-your-data
python3 -m venv venv && source venv/bin/activate
pip install -r llm_witness/requirements.txt -r survey_witness/requirements.txt
```

**2. Make your key pairs.** This replaces our public keys in your copy with yours.
```
cd llm_witness && python key_generator.py && cd ..        # keys/witness_sk.mldsa87 and keys/witness_pk.mldsa87
cd survey_witness && python key_generator.py && cd ..     # witness_sk.mldsa87 and witness_pk.mldsa87
python tools/sync_skill_scripts.py                         # puts your LLM public key in the agent skill
```
The `witness_sk.mldsa87` files are your private keys. Keep them on the machine that runs the
witnesses and never share them (git ignores them). Publish the two `witness_pk.mldsa87` files so
verifiers can check your receipts.

**3. Run VOUCH for LLM Evaluations.**
```
cd llm_witness
PROVENANCE_DEV_CODES=1 uvicorn main:app --port 8000
```
Open http://localhost:8000. Researchers sign in with a Researcher ID and password, and the
one-time verification codes for creating an ID or resetting a password are sent by email. With
`PROVENANCE_DEV_CODES=1` they're printed in the server's log instead, which is enough for a
local test. To send real emails, set up the inbox in step 4, then set `PROVENANCE_GMAIL_TOKEN` to
the full path of `survey_witness/token.json` and `PROVENANCE_INBOX` to the inbox's address.
Records are kept in `llm_witness/logs/`, or in `PROVENANCE_LOGS`.

**4. Run VOUCH for Survey Data.** This witness needs a Gmail inbox that Qualtrics sends each
response to.
1. Make a Gmail account for it.
2. In Google Cloud, enable the Gmail API, create an OAuth client of type "Desktop app", and save
   its JSON as `survey_witness/credentials.json`.
3. Run `cd survey_witness && python generate_ui.py` and open http://localhost:8056. The first time
   it needs the inbox, a browser opens to log in to the Gmail account, and the login is saved as
   `survey_witness/token.json`.
4. Set `PROVENANCE_INBOX` to the inbox's address. Researchers put this address in the "To" field
   of their Qualtrics workflow's email task.
5. Run `python pipeline.py collect` every few minutes (for example with cron), because Qualtrics
   only keeps each response's report link working for a while. Datasets are kept in
   `survey_witness/outputs/`, or in `PROVENANCE_QUALTRICS_DATA`.

**5. Point the tools at your witnesses.**
- The command-line tool and the agent skill use the server in `PROVENANCE_SERVER`, for example
  `export PROVENANCE_SERVER=https://<YOUR_LLM_WITNESS_ADDRESS>`.
- Verifiers check your receipts with `verify_data.py` and `verify.py` and your public keys (our
  verification UI only knows our keys).
- The two websites link to our tutorial and verification UI. For `generate_ui.py`, set
  `PROVENANCE_TUTORIAL_URL` and `PROVENANCE_VERIFY_URL`. For the LLM witness, change the links
  in `llm_witness/static/index.html`.

**6. Host it.** [`deploy/gcp/README.md`](deploy/gcp/README.md) sets up both witnesses on one Google
Cloud VM behind HTTPS, the way we host them.

| Setting | Used by | What it is |
|---|---|---|
| `PROVENANCE_INBOX` | both witnesses | the Gmail address that receives survey responses and sends verification codes |
| `PROVENANCE_GMAIL_TOKEN` | both witnesses | the path of the saved Gmail login, for example `survey_witness/token.json`. The LLM witness sends no emails without it. |
| `PROVENANCE_DEV_CODES=1` | LLM witness | print verification codes in the log instead of emailing them |
| `PROVENANCE_LOGS` | LLM witness | where records and accounts are kept |
| `PROVENANCE_QUALTRICS_DATA` | survey witness | where datasets are kept |
| `PROVENANCE_SERVER` | `cli.py`, agent skill | the address of your LLM witness |

## Citation
See [`CITATION.cff`](CITATION.cff).

## License
MIT. See [LICENSE](LICENSE).
