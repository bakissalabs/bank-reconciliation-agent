# Changelog

## 0.1.0 - 2026-12-20

First release.

- Synthetic dataset 1.0.0: 99 invoices and a 200-line statement in CAMT.053 and CSV, with ground truth.
- Rules that settle a line only when the evidence leaves one answer: 70.3 % lettered, no wrong match.
- A model proposal for each ambiguous line, with a score and an explanation, from Claude or a local model.
- Human review before anything is written, and an append-only journal.
- Review UI, API, Docker Compose setup, optional Langfuse tracing.
- Recorded model answers, so the measures replay with no model, key or network.
