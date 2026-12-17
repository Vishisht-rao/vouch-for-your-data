**Accuracy is 95% (19 of 20).** All 20 abstracts went through the provenance logger with `openai/gpt-5.4-nano` at temperature 0, and the signed record checks out.

| True label | Predicted cs.AI | Predicted math.PR |
|---|---|---|
| cs.AI (10) | 9 | 1 |
| math.PR (10) | 0 | 10 |

- **The one miss:** `2611.26029v1` is labelled cs.AI, but the model said math.PR.
- **Prompt:** the model was asked to classify each abstract as cs.AI or math.PR and reply with the label only. Every reply was exactly one of the two labels, so the scoring was an exact match against `abstracts.csv`.
- **Run:** all 20 requests succeeded with none failing, and the signed record shows temperature 0.0 on every request.

**Provenance**
- Run name: `arxiv-abstracts-gpt54nano-t0-v1`, Request ID `50481430d4cf`. The accuracy above comes from this run.
- Record: `provenance/arxiv-abstracts-gpt54nano-t0-v1_50481430d4cf/arxiv-abstracts-gpt54nano-t0-v1_record.json`
- Receipt: `provenance/arxiv-abstracts-gpt54nano-t0-v1_50481430d4cf/arxiv-abstracts-gpt54nano-t0-v1_receipt.json`
- Verification: **SUCCESS** (20 signed items). Anyone can check these files at https://verify.data-provenance.net.
- The signature proves these calls happened as recorded, but it doesn't prove that no other calls were made. Cite the Request ID when you report the number.

The model's answers are in `provenance/arxiv-abstracts-gpt54nano-t0-v1_results.jsonl`, and the prompts sent are in `provenance/abstracts_requests.jsonl`. Your system Python wouldn't let me install the logger's packages, so I set up a virtual environment in `.provenance-venv/` in the project folder.
