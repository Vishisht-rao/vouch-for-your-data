# Batch JSONL format

One JSON object per line, each a single request. The whole object must be on one line.

| Field | Required | Meaning |
|---|---|---|
| `prompt` | yes | the prompt text |
| `custom_id` | no | your ID for this request, e.g. the row ID from the dataset. Must be unique. Defaults to `request-1`, `request-2`, ... in line order |
| `model` | no | model for this line, overriding `--model` |
| `model_params` | no | object of OpenRouter parameters for this line, e.g. `{"temperature": 0, "seed": 42}` |
| `files` | no | list of file names this request attaches. Each must be uploaded with `--files`. Give only the file name, not its folder |

```jsonl
{"custom_id":"abs-0001","prompt":"Classify this abstract as cs.AI or math.PR. Answer with the label only.\n\nAbstract: ..."}
{"custom_id":"abs-0002","prompt":"Summarize the paper in three sentences.","files":["2401.00673.pdf"]}
{"custom_id":"abs-0003","prompt":"...","model":"anthropic/claude-opus-4.8","model_params":{"temperature":0}}
```

Building it in Python (keeps quoting and newlines right):
```python
import json
with open("requests.jsonl", "w") as f:
    for row in rows:
        f.write(json.dumps({"custom_id": row["id"], "prompt": TEMPLATE.format(**row)}) + "\n")
```

Tips:
- Put the data in the prompt for text datasets. Use `files` only for real documents (PDFs, images).
- Ask for a fixed answer format ("Answer with the label only") so outputs can be scored.
- Same eval on several models means one JSONL per model with its own `--batch-name`, or one
  JSONL with `model` per line and custom_ids like `abs-0001__gpt`.
- File names are matched case-insensitively. Two different files with the same name can't be
  in one batch.
