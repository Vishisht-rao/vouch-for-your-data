"""Step 3 on a laptop: sign the canonical dataset, writing
outputs/<survey_id>/<survey_id>_receipt.json. The work is done in pipeline.py.

    python sign_canonical_email.py SV_yourid
"""
import argparse

import pipeline


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("survey_id")
    parser.add_argument("--base_url", default="https://cmu.yul1.qualtrics.com")  # unused, kept for old commands
    args = parser.parse_args()
    with pipeline.pipeline_lock():
        pipeline.sign(args.survey_id)


if __name__ == "__main__":
    main()
