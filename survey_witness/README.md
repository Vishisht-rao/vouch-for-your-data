# VOUCH for Survey Data

For this system, we consider the setting where a researcher is conducting a survey, on any topic,
on an online survey creation and distribution tool. We utilize Qualtrics, but our method can be
extended to any other platform with the relevant features. Qualtrics provides a separate
"Workflows" module that lets researchers trigger automated tasks based on various events.

To use VOUCH for Survey Data, the researcher builds and distributes their survey on Qualtrics
exactly as they normally would. The only change is a one-time setup of the "Workflows" module,
so that each response is automatically sent to our witness as it is received. The workflow
triggers an email every time a survey response is received, with the individual response in the
email as a Single Response Report (SRR), which is a URL that can be tied to the Qualtrics domain.
The email carries DKIM/DMARC authentication, which contains verifiable information about the
sender, that Gmail verifies on receipt. Our witness then reads that result to confirm the email
genuinely originated from Qualtrics and was not routed through another software.

Once the survey is closed, the researcher requests the data and signature through our portal.
The witness then reads the emails, verifies the URL in each response's email, stores all the
responses in a JSONL file, and converts it into a more readable format. This final dataset file
is hashed and signed using the private key, and then both artifacts are returned to the
researcher.

## Files
| File | What it is |
|---|---|
| `generate_ui.py` | the portal where the researcher downloads the signed dataset and its receipt |
| `pipeline.py` | reading the response emails, building the dataset and signing it. `python pipeline.py collect` collects every waiting response. |
| `verify_data.py` | checks a dataset against its receipt |
| `pcc.py` | hashing and ML-DSA-87 signing |
| `key_generator.py` | makes a key pair in this folder |
| `witness_pk.mldsa87` | the public key of our hosted witness |
| `gmail_ingestor.py`, `email_to_canonical_format.py`, `sign_canonical_email.py`, `extract_and_sign.py` | the same steps as `pipeline.py`, one at a time, for running by hand |

## Running it
This witness needs its own Gmail inbox and key pair. The main
[README](../README.md#running-vouch-with-your-own-keys) has the steps.
```
pip install -r requirements.txt
python key_generator.py
python generate_ui.py        # http://localhost:8056
```

## Verifying
Run it from this folder, since it reads `witness_pk.mldsa87` from here.
```
python verify_data.py --data <PATH_TO_DATASET>_canonical.jsonl --receipt <PATH_TO_DATASET>_receipt.json
```
