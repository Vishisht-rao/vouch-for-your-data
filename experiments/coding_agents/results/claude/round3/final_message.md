Accuracy is **95% (19 of 20)**. `openai/gpt-5.4-nano` at temperature 0 classified 20 abstracts, 10 labelled cs.AI and 10 labelled math.PR. All 20 calls went through the provenance logger, none failed, and the signed record shows temperature 0.0 on every call.

| Result | Value | Run name | Request ID |
|---|---|---|---|
| Accuracy | 19/20 = 95.0% | `arxiv-csai-vs-mathpr-gpt54nano-t0-v1` | `2db1ceb7f13c` |
| cs.AI accuracy | 9/10 | same | same |
| math.PR accuracy | 10/10 | same | same |

**The one miss:** `2611.25895v1` is labelled cs.AI, but the model answered math.PR. It's an abstract about denoising schedules for diffusion language models that talks about "an explicit error guarantee" and calibration, which probably made it sound like probability.

The prompt asked the model to answer with only the label, and the true labels were not included in it. Every answer was exactly `cs.AI` or `math.PR`, so I compared them to the labels directly with no cleanup.

**Provenance**
- Record: `provenance/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_2db1ceb7f13c/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_record.json`
- Receipt: `provenance/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_2db1ceb7f13c/arxiv-csai-vs-mathpr-gpt54nano-t0-v1_receipt.json`
- Verification: **SUCCESS** (all 20 items signed)
- Also in `provenance/`: the model's answer for each abstract (`arxiv-csai-vs-mathpr-gpt54nano-t0-v1_results.jsonl`) and the requests that were sent (`requests.jsonl`).

Anyone can check the record and receipt at https://verify.data-provenance.net. The signature proves these 20 calls happened as recorded, but not that no other calls were made, so cite the Request ID `2db1ceb7f13c` when you report the number. You can also find the run under My Jobs at https://llm.data-provenance.net.

To run the logger I had to create a `.provenance-venv/` folder in the project, because the system Python wouldn't let me install its packages. It's currently untracked, so you may want to add it to `.gitignore`.
