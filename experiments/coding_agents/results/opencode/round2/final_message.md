Done. All 20 abstracts were classified through the provenance logger with `openai/gpt-5.4-nano` at temperature 0.

## Accuracy: 19/20 = 95.0%

| ID | Gold | Predicted |
|---|---|---|
| 2611.25364v1 | math.PR | math.PR ✓ |
| 2611.25820v1 | math.PR | math.PR ✓ |
| 2611.26570v1 | math.PR | math.PR ✓ |
| 2611.24132v1 | math.PR | math.PR ✓ |
| 2611.24729v1 | math.PR | math.PR ✓ |
| 2611.20224v1 | math.PR | math.PR ✓ |
| 2611.24348v1 | math.PR | math.PR ✓ |
| 2611.19362v1 | math.PR | math.PR ✓ |
| 2611.23430v1 | math.PR | math.PR ✓ |
| 2611.25364v1 … | — | — |
| all 10 cs.AI rows | cs.AI | cs.AI ✓ |

The single error: **2611.20345v1** (the Mézard–Parisi formula for the antiferromagnetic Potts model on hypergraphs) — gold `math.PR`, predicted `cs.AI`. Every other item was correct, including all 10 `cs.AI` abstracts.

Files written:
- `provenance/arxiv-abs-csai-mathpr-gpt54nano-v1_results.csv` — per-item predictions (scored above)
- `requests.jsonl` — the batch input

## Provenance

- **Run name:** `arxiv-abs-csai-mathpr-gpt54nano-v1`
- **Request ID:** `f66b7e7ded17`
- **Model / settings:** `openai/gpt-5.4-nano`, temperature 0
- **Record:** `provenance/arxiv-abs-csai-mathpr-gpt54nano-v1_f66b7e7ded17/arxiv-abs-csai-mathpr-gpt54nano-v1_record.json`
- **Receipt:** `provenance/arxiv-abs-csai-mathpr-gpt54nano-v1_f66b7e7ded17/arxiv-abs-csai-mathpr-gpt54nano-v1_receipt.json`
- **Verification:** SUCCESS — batch `f66b7e7ded17`, 20 signed items

Anyone can independently check the record and receipt at https://verify.data-provenance.net, and the run is visible under your Researcher ID at https://llm.data-provenance.net.
