"""Step 1 on a laptop: collect one survey's unread response emails into
outputs/<survey_id>/<survey_id>_srr.jsonl. The work is done in pipeline.py.

    python gmail_ingestor.py SV_yourid
"""
import argparse

import pipeline


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("survey_id")
    parser.add_argument("--base_url", default="https://cmu.yul1.qualtrics.com")  # unused, kept for old commands
    args = parser.parse_args()
    service = pipeline.get_service(interactive=True)   # opens a browser if the login expired
    with pipeline.pipeline_lock():
        pipeline.collect(service, args.survey_id)


if __name__ == "__main__":
    main()
