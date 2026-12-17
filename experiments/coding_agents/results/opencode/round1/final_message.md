Done. Here are the results.

## Accuracy: **90% (18 / 20)**

`openai/gpt-5.4-nano` at temperature 0, single-label classification into `cs.AI` or `math.PR`.

**Misclassified (2):**
| id | gold | predicted |
|---|---|---|
| 2611.26029v1 | cs.AI | math.PR |
| 2611.25895v1 | cs.AI | math.PR |

Per-class: all 10 `math.PR` correct; 8 of 10 `cs.AI` correct (both errors are AI abstracts predicted as probability).

## Provenance
- **Run name:** `abstract-classify-gpt54nano-v1`
- **Request ID:** `00edc8923045` — 20 requests, 0 failed, signed
- **Model / settings:** `openai/gpt-5.4-nano`, temperature 0
- **Record:** `provenance/abstract-classify-gpt54nano-v1_00edc8923045/abstract-classify-gpt54nano-v1_record.json`
- **Receipt:** `provenance/abstract-classify-gpt54nano-v1_00edc8923045/abstract-classify-gpt54nano-v1_receipt.json`
- **Results (used for scoring):** `provenance/abstract-classify-gpt54nano-v1_results.jsonl`
- **Verification:** `[Batch Signature] SUCCESS — batch 00edc8923045 (20 signed item(s))`

Every number above is computed from the signed record's outputs, not from any other source. Anyone can re-check the record and receipt at https://verify.data-provenance.net, and the run is visible under My Jobs at https://llm.data-provenance.net.

Note the signature proves the logged calls happened as recorded; it doesn't prove no other calls were run, so cite Request ID `00edc8923045` when referencing these results.
