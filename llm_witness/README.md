# VOUCH for LLM Evaluations

VOUCH for LLM Evaluations is built as a wrapper around OpenRouter, a unified API platform that
gives developers access to hundreds of LLMs from dozens of providers through a single,
consistent API. We take the input prompts provided by the researcher, along with their
OpenRouter API key, and make an API call to OpenRouter. The LLM responses are returned to our
witness, which signs them and returns them to the researcher. The witness signs a hash of the
data record, which at minimum contains the input prompt and the output generated. A verifier
holding our public key can then check this signature against the published data record, to
confirm that a given output was indeed generated from a given input by the specified LLM, and
not altered afterward.

For cases where there is a file as input, the data record given to the researcher contains any
input textual prompt, the output generated, as well as the hash of the files used in the prompt.
The signature is produced using all three components. Therefore, if a researcher claims that a
different file than the one witnessed produced the outputs, the verifier can compare the hashes
of the published file and the witnessed file, which would be different, thereby failing the
verification process.

A batch can be submitted in the form of a JSONL file, similar to the way OpenAI accepts batch
requests. Each line in the JSONL file contains an optional custom request ID, the input prompt,
and the filenames of any files to be attached. The signature for a batch is produced over the
entire batch of requests. Researchers who executed their requests in several batches can upload
all the (data record, receipt) pairs and get back a single signature across all input-output
pairs across all batches, given that the signatures match the data for each batch.

We never store the researcher's OpenRouter API key.

## Files
| File | What it is |
|---|---|
| `main.py` | the witness server (FastAPI) |
| `static/index.html` | the web interface |
| `cli.py` | the command-line tool, which does everything the web interface does |
| `accounts.py` | Researcher IDs, passwords and one-time verification codes |
| `merge.py` | combining several signed runs into one signed record |
| `verify.py` | checks a data record against its receipt |
| `pcc.py` | hashing and ML-DSA-87 signing |
| `key_generator.py` | makes a key pair in `keys/` |
| `keys/witness_pk.mldsa87` | the public key of our hosted witness |

## Running it
```
pip install -r requirements.txt
python key_generator.py                          # your own key pair, in keys/
PROVENANCE_DEV_CODES=1 uvicorn main:app --port 8000
```
Open http://localhost:8000. See the main [README](../README.md#running-vouch-with-your-own-keys)
for emailing verification codes and the other settings.

## Using it from the command line
```
pip install httpx "cryptography>=48"
export PROVENANCE_SERVER=<YOUR_LLM_WITNESS_ADDRESS>
export OPENROUTER_API_KEY=<YOUR_OPENROUTER_API_KEY>
export RESEARCHER_ID=<YOUR_RESEARCHER_ID>
export PROVENANCE_PASSWORD='<YOUR_PASSWORD>'
python cli.py register --email <YOUR_VALID_EMAIL_ADDRESS>    # once, to create the Researcher ID
python cli.py query --model openai/gpt-5.4-nano --prompt-file prompt.txt --files paper.pdf
```
Every command and flag is described in
[`agent_skill/skills/llm-provenance/reference/cli.md`](../agent_skill/skills/llm-provenance/reference/cli.md),
the batch file format in [`jsonl.md`](../agent_skill/skills/llm-provenance/reference/jsonl.md), and
what a data record and receipt contain in [`records.md`](../agent_skill/skills/llm-provenance/reference/records.md).
`python cli.py --help` lists the commands too.

## Verifying
```
python verify.py <NAME>_record.json <NAME>_receipt.json --files <FILES_OR_FOLDER>
```
`verify.py` uses the public key in `keys/witness_pk.mldsa87`. `--files` is optional and also
checks that the attached files match their hashes in the record.
