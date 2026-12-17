"""Collect, canonicalize, and sign one survey on a laptop, all in one go.

    python extract_and_sign.py SV_yourid

The same steps run on the server when someone clicks Generate Files (see pipeline.py).
"""
import argparse
import os
import sys

import pipeline


def main():
    parser = argparse.ArgumentParser(description="Ingest, canonicalize, and sign a Qualtrics survey.")
    parser.add_argument("survey_id", help="Qualtrics survey ID (e.g. SV_4Zx4XItBfyL33jo)")
    parser.add_argument("--base_url", default="https://cmu.yul1.qualtrics.com",
                        help="unused, kept so older commands still work")
    args = parser.parse_args()
    sid = args.survey_id
    if not pipeline.valid_survey_id(sid):
        sys.exit(f"{sid!r} doesn't look like a Survey ID. It should start with SV_.")

    service = pipeline.get_service(interactive=True)   # opens a browser if the login expired
    with pipeline.pipeline_lock():
        print(f"=== Step 1: Ingest emails for {sid} ===")
        pipeline.collect(service, sid)
        if not os.path.exists(pipeline.path_for(sid, "srr.jsonl")):
            sys.exit(f"\nNo responses have been collected for {sid} yet, so there is nothing to "
                     f"sign. If responses were just submitted, wait a minute for their emails "
                     f"and run this again.")
        print("\n=== Step 2: Canonicalize ===")
        pipeline.canonicalize(sid)
        print("\n=== Step 3: Sign ===")
        pipeline.sign(sid)
    print(f"\nDone. Output files in {pipeline.survey_dir(sid)}/: {sid}_srr.jsonl, "
          f"{sid}_canonical.jsonl, {sid}_receipt.json")


if __name__ == "__main__":
    main()
