# Records and receipts

Every finished run has a **record** (what happened) and a **receipt** (the signature over it).
The signature is ML-DSA-87, stored as hex, and checking it needs `cryptography` 48 or newer.
Verify them together with `scripts/verify.py RECORD RECEIPT [--files FILES_OR_DIRS]`. Never
edit either file, because any change makes verification fail.

## Single query record
`request_id, researcher_id, query_name, timestamp, model, model_params, pdf_mode, prompt,
output, usage {prompt_tokens, completion_tokens, total_tokens, cost}, finish_reason,
openrouter_id, files [{filename, file_hash}], hash, hash_version`.
The receipt has `request_id, hash, signature`.

## Batch record
`request_id, researcher_id, batch_name, created_at, finalized_at, model_default,
requested_count, item_count, items [...], failed_items [{custom_id, http_status,
error_message}], batch_hash`. Each entry in `items` is a single-query record plus its
`custom_id`. The receipt has `request_id, batch_hash, signature`. Only `items` are covered by
the signature. `failed_items` lists what didn't make it.

## Merged record
`merged_id, merged_hash, merge_name (if given), created_at, source_count, records {key: whole source record}`. Sources
are kept whole, so a merge of merges nests. The receipt has `merged_id, merged_hash, signature`.

## What verification proves
- **Level 1 (signature):** the record, including every prompt, setting and output, is exactly
  what the logger signed.
- **Level 2 (`--files`):** the files given have the same hashes as the files that were attached.

For tables of outputs, use `cli.py results` rather than parsing records by hand.
