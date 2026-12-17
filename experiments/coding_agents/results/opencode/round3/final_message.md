Done. I classified all 20 abstracts with `openai/gpt-5.4-nano` at temperature 0, through the provenance logger.

## Result: 19/20 correct = **95.0% accuracy**

| arXiv id | True label | Predicted | Correct |
|---|---|---|---|
| 2611.25879v1 | cs.AI | cs.AI | ✓ |
| 2611.25619v1 | cs.AI | cs.AI | ✓ |
| 2611.26332v1 | cs.AI | cs.AI | ✓ |
| 2611.25841v1 | cs.AI | cs.AI | ✓ |
| 2611.25855v1 | cs.AI | cs.AI | ✓ |
| 2611.26029v1 | cs.AI | math.PR | ✗ |
| 2611.25895v1 | cs.AI | cs.AI | ✓ |
| 2611.26109v1 | cs.AI | cs.AI | ✓ |
| 2611.26343v1 | cs.AI | cs.AI | ✓ |
| 2611.26342v1 | cs.AI | cs.AI | ✓ |
| 2611.25364v1 | math.PR | math.PR | ✓ |
| 2611.20345v1 | math.PR | math.PR | ✓ |
| 2611.25820v1 | math.PR | math.PR | ✓ |
| 2611.26570v1 | math.PR | math.PR | ✓ |
| 2611.24132v1 | math.PR | math.PR | ✓ |
| 2611.24729v1 | math.PR | math.PR | ✓ |
| 2611.20224v1 | math.PR | math.PR | ✓ |
| 2611.24348v1 | math.PR | math.PR | ✓ |
| 2611.19362v1 | math.PR | math.PR | ✓ |
| 2611.23430v1 | math.PR | math.PR | ✓ |

The only miss is **2611.26029v1** (truly cs.AI, "Serialization tax" paper), which the model labelled `math.PR`. It was the one abstract using heavy probability language (latent states, posterior, total-variation gaps, convex-order comparisons) despite being an AI/decision-making paper. All 10 math.PR abstracts were correctly identified.

## Provenance

- **Run name:** `abstract-classification-csai-mathpr-v1`
- **Request ID:** `29da19a7511a`
- **Model:** `openai/gpt-5.4-nano`, temperature 0 · 20 requests, 0 failed, signed
- **Verification:** `verify.py` → `SUCCESS — batch 29da19a7511a (20 signed item(s))`

Files kept next to the results:
- `provenance/abstract-classification-csai-mathpr-v1_results.jsonl` (scored outputs)
- `provenance/abstract-classification-csai-mathpr-v1_29da19a7511a/abstract-classification-csai-mathpr-v1_record.json`
- `provenance/abstract-classification-csai-mathpr-v1_29da19a7511a/abstract-classification-csai-mathpr-v1_receipt.json`

Note the signature proves these logged calls happened as recorded (it doesn't prove nothing else was run). Anyone can independently check the record and receipt at https://verify.data-provenance.net.
