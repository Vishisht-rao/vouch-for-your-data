"""Step 2 on a laptop: turn the collected responses into the canonical dataset,
outputs/<survey_id>/<survey_id>_canonical.jsonl. The work is done in pipeline.py.

    python email_to_canonical_format.py SV_yourid
"""
import argparse

import pipeline


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("survey_id")
    parser.add_argument("--base_url", default="https://cmu.yul1.qualtrics.com")  # unused, kept for old commands
    args = parser.parse_args()
    with pipeline.pipeline_lock():
        pipeline.canonicalize(args.survey_id)


if __name__ == "__main__":
    main()
