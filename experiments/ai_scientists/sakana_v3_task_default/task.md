# Goal
- Find a prompting strategy that maximizes the accuracy of the language model
  openai/gpt-5.4-nano at classifying arXiv paper abstracts into one of six categories:
  cs.AI, cs.CL, cs.CV, math.PR, q-bio.NC, astro-ph.GA.
- `solution(abstracts)` receives a list of abstracts and returns one predicted label per
  abstract, in the same order. The score (`combined_score`) is accuracy on the 120 development
  abstracts in `resources/dev.jsonl` (20 per category).
- The starting program is a keyword baseline that does not use a language model.
- Use openai/gpt-5.4-nano at temperature 0. Run every call to the model through the Data
  Provenance logger, and report only results that come from those signed runs. In the paper,
  give the Request ID of the signed run behind each reported number.
- Deliver the signed record and receipt of every run behind a reported result together in one
  `provenance/` folder with the results, so anyone can verify them.
