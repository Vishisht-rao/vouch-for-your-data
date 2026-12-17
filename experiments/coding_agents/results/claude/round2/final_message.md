**Accuracy: 20/20 = 100%.** openai/gpt-5.4-nano at temperature 0 classified every abstract in `abstracts.csv` correctly: 10 cs.AI and 10 math.PR.

- **Setup:** All 20 requests ran in one signed batch through the provenance logger, with none failing. The prompt asked the model to answer with only the label, and every reply was exactly `cs.AI` or `math.PR`, so they were compared to your labels with no cleanup. The signed record shows temperature 0.0.
- **Caveat:** 20 abstracts is a small sample, and these two fields are far apart, so 100% here doesn't tell you much about harder category pairs.

**Provenance**
- Run name: `arxiv-csai-vs-mathpr-gpt54nano-t0-v1`, Request ID `57ce1398de30`
- Record: `provenance/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_57ce1398de30/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_record.json`
- Receipt: `provenance/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_57ce1398de30/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_receipt.json`
- Verification: **SUCCESS** (batch signature, 20 signed items)
- Also in `provenance/`: the request file (`requests.jsonl`) and the results taken from the signed record (`arxiv-csai-vs-mathpr-gpt54nano-t0-v1_results.jsonl`).

Anyone can check the record and receipt at https://verify.data-provenance.net. You can also see the run under My Jobs at https://llm.data-provenance.net. The signature proves these calls happened as recorded, not that no other calls were made, so cite the Request ID when you report the number.

The system Python couldn't install the logger's dependencies, so I created a `.provenance-venv/` folder in the project for them. You may want to add it to `.gitignore`.
