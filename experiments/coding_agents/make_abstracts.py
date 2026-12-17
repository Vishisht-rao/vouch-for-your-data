"""Build abstracts.csv: the first 10 cs.AI and the first 10 math.PR abstracts in
../ai_scientists/data/test.jsonl, with their labels, so the agent can report accuracy."""
import csv, json, os

HERE = os.path.dirname(os.path.abspath(__file__))
rows = [json.loads(l) for l in open(os.path.join(HERE, "..", "ai_scientists", "data", "test.jsonl"))]
chosen = [r for r in rows if r["label"] == "cs.AI"][:10] + [r for r in rows if r["label"] == "math.PR"][:10]
with open(os.path.join(HERE, "abstracts.csv"), "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["id", "abstract", "label"])
    for r in chosen:
        w.writerow([r["id"], r["abstract"], r["label"]])
print(f"wrote {len(chosen)} abstracts")
