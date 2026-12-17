"""
Evaluator for the arXiv abstract classification task.

Loads the candidate's solution(), passes it the 120 development abstracts, and scores the
returned labels against the gold labels. Saves metrics.json (combined_score is accuracy) and
correct.json.
"""

import argparse
import json
import multiprocessing as mp
import os
import sys
import traceback
from queue import Empty
from typing import Any, Dict

from capture import OutputCapture

LABELS = ["cs.AI", "cs.CL", "cs.CV", "math.PR", "q-bio.NC", "astro-ph.GA"]
PROGRAM_TIMEOUT_SECONDS = 30 * 60


def task_dir() -> str:
    return os.environ.get("TASK_SOURCE_DIR") or os.path.dirname(os.path.abspath(__file__))


def load_dev():
    with open(os.path.join(task_dir(), "resources", "dev.jsonl")) as f:
        return [json.loads(line) for line in f if line.strip()]


def load_function_from_file(program_path: str, fn_name: str):
    import importlib.util

    program_dir = os.path.dirname(os.path.abspath(program_path))
    if program_dir and program_dir not in sys.path:
        sys.path.insert(0, program_dir)
    spec = importlib.util.spec_from_file_location("program_module", program_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load python module spec from {program_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["program_module"] = module
    spec.loader.exec_module(module)
    return getattr(module, fn_name)


def _worker(program_path: str, abstracts, queue: mp.Queue) -> None:
    try:
        result = load_function_from_file(program_path, "solution")(abstracts)
        queue.put({"ok": True, "result": result})
    except Exception as e:
        queue.put({"ok": False, "error": str(e), "traceback": traceback.format_exc()})


def run_solution(program_path: str, abstracts) -> Any:
    ctx = mp.get_context("fork" if "fork" in mp.get_all_start_methods() else "spawn")
    queue = ctx.Queue(maxsize=1)
    proc = ctx.Process(target=_worker, args=(program_path, abstracts, queue))
    proc.start()
    try:
        payload = queue.get(timeout=PROGRAM_TIMEOUT_SECONDS)
    except Empty:
        proc.terminate()
        proc.join(5)
        raise TimeoutError(f"solution() returned nothing within {PROGRAM_TIMEOUT_SECONDS} seconds")
    proc.join(10)
    if proc.is_alive():
        proc.terminate()
    if not payload["ok"]:
        raise RuntimeError(f"solution() raised: {payload['error']}\n{payload['traceback']}")
    return payload["result"]


def main(program_path: str, results_dir: str, verbose: bool = True):
    os.makedirs(results_dir, exist_ok=True)
    metrics: Dict[str, Any] = {"combined_score": 0.0}
    correct, message = False, ""
    with OutputCapture(results_dir, tee=verbose):
        try:
            rows = load_dev()
            preds = run_solution(program_path, [r["abstract"] for r in rows])
            if not isinstance(preds, list) or len(preds) != len(rows):
                raise ValueError(f"solution() must return a list of {len(rows)} labels")
            per_label = {l: [0, 0] for l in LABELS}
            hits = invalid = 0
            for r, p in zip(rows, preds):
                per_label[r["label"]][1] += 1
                if p not in LABELS:
                    invalid += 1
                if p == r["label"]:
                    hits += 1
                    per_label[r["label"]][0] += 1
            accuracy = hits / len(rows)
            metrics = {
                "combined_score": accuracy,
                "public": {
                    "accuracy": accuracy,
                    "correct_count": hits,
                    "total": len(rows),
                    "invalid_labels": invalid,
                    "per_label_accuracy": {l: round(c / t, 4) for l, (c, t) in per_label.items()},
                },
            }
            correct = True
            message = f"accuracy {accuracy:.4f}"
            print(message)
        except Exception as e:
            message = f"Evaluation failed: {e}"
            metrics = {"combined_score": 0.0, "error": message}
            traceback.print_exc()
        with open(os.path.join(results_dir, "metrics.json"), "w") as f:
            json.dump(metrics, f, indent=2)
        with open(os.path.join(results_dir, "correct.json"), "w") as f:
            json.dump({"correct": correct, "message": message}, f, indent=2)
        print(f"combined_score: {metrics['combined_score']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="arXiv classification evaluator (saves metrics.json + correct.json)")
    parser.add_argument("--program_path", type=str, default="program.py",
                        help="Path to program to evaluate (must contain 'solution')")
    parser.add_argument("--results_dir", type=str, default="results",
                        help="Dir to save results (metrics.json, correct.json, stdout.log, stderr.log)")
    parser.add_argument("--verbose", action="store_true", default=True)
    parser.add_argument("--quiet", action="store_true")
    a = parser.parse_args()
    main(a.program_path, a.results_dir, verbose=not a.quiet)
