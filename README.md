# bank-reconciliation-agent

Matches bank statement lines to French invoices. Deterministic rules go first and only settle a
line when the evidence leaves one answer. A language model then proposes a match for each line the
rules left ambiguous, with a score and an explanation, and nothing is written until a person
approves, corrects or rejects it. Every write goes to a journal that is never changed, only
emptied when a new dataset is loaded.

Technical demo. Not accounting software, no warranty of any kind.

The numbers below show that the pipeline works end to end. They do not show how a model fares on
real bank statements: see [What these numbers are worth](#what-these-numbers-are-worth).

## Quick start

Needs Python 3.13, [uv](https://docs.astral.sh/uv/) and Docker.

```sh
make setup      # install dependencies (Python and the review UI)
make check      # lint, types, dataset replay, reports, UI build, tests (starts Postgres)
make measure    # score the rules, rewrite reports/rules.md
make bench      # score the recorded model answers, rewrite reports/llm.md
make up         # API, review UI and Postgres in Docker, on http://127.0.0.1:8000
```

`POST /reconcile` runs the rules, then the model on the ambiguous lines, and stops for review.
`GET /review` is the queue, `POST /review/{line_id}` takes a decision (`approve`, `correct` with
allocations, or `reject`, and who decides), `GET /journal` lists what was written and by whom. The
review UI is served on `/`. Postgres listens on `127.0.0.1:55432`; set `DATABASE_URL` (see
`.env.example`) to use another one.

## Synthetic dataset

`data/synthetic/` holds 99 invoices and a 200-line statement for the same quarter, in two formats,
with the ground truth. Everything is generated from a seed by `reconcile generate`; the same seed
and generator version give the same bytes.

| File | Content |
|---|---|
| `invoices.json` | Sales and purchase invoices: parties with SIREN, VAT number, address and IBAN; lines; VAT per rate; totals (EN 16931 vocabulary) |
| `statement.camt053.xml` | ISO 20022 `camt.053.001.08`: counterparty and remittance in their own fields |
| `statement.csv` | The same lines as a French bank export: `;`, `dd/mm/yyyy`, decimal comma, one label cut at 70 characters |
| `ground_truth.json` | For each line: the invoices it settles and the amounts, and its kind |
| `manifest.json` | Generator version, seed, SHA-256 of each file |

SIRENs pass the Luhn check, VAT numbers carry the right key, and IBANs have valid check digits on
bank code 99999, which no French bank uses. Company names are made up.

Hard cases are generated on purpose, since synthetic labels are cleaner than real ones: references
spelled differently, payments with a name and no reference, labels with neither, rounding gaps,
bank fees withheld, partial and grouped payments, monthly invoices of the same amount, a customer
paying twice, and 105 lines that settle no invoice (card payments, salaries, rent, fees).

### Pinning a version

Each generator version is frozen: `reconcile verify` fails if the output of the current version
changes, so a change ships as a new version. To depend on the dataset, pin a commit of this
repository and check the SHA-256 of `manifest.json` (`1.0.0`:
`426f495c10fbc086262eae837835cf4222954ab5bac219fa9f0f4c9c4ba4ad68`), or regenerate it with
`reconcile generate --seed 4242`.

## Rules

1. **Reference**: the label cites invoice numbers (any spacing, case or zero padding) and the
   amount settles their open balance, within 0.05 €.
2. **Counterparty and amount**: no reference, one known counterparty, and exactly one of its open
   invoices has that amount, or exactly one group of up to four adds up to it.

The rules run over the whole statement, oldest line first, so a second payment of a settled
invoice is caught. A line that fits no rule is `ambiguous` when some invoice could fit
(partial payment, fee, several candidates, amount only), `unmatched` otherwise.

## Results

From [`reports/rules.md`](reports/rules.md), dataset 1.0.0:

| | camt.053 | CSV |
|---|---:|---:|
| Lines settled right, over lines that settle an invoice | 70.3 % | 67.0 % |
| Wrong automatic matches | 0 | 0 |
| Lines left for review | 15.5 % | 17.0 % |

The CSV export loses three grouped payments: their references are cut off with the label.

## Model on ambiguous lines

A [LangGraph](https://langchain-ai.github.io/langgraph/) graph runs the rules, sends each ambiguous
line to the model in one batch, then interrupts until every proposal has a decision; its state is
checkpointed in Postgres, so a review can resume after a restart. The model gets the line, the
candidate invoices with their open balance after the rules, payments already matched to them, and
other unsettled lines of the same customer. It answers `match`, `no_invoice` or `unsure`, against a
JSON schema. An answer that cites an invoice outside the candidates, pays more than an open
balance, or whose parts do not make up the line (within 1 €, for customers who round up) is turned
into `unsure` before anyone sees it, and an `unsure` proposal cannot be approved as is.

Two providers, picked with `RECONCILE_LLM`: `local` (any OpenAI-compatible server, default
`http://127.0.0.1:8642/v1`) and `claude` (Claude Opus 5.5, through the Message Batches API at half
price). Every answer is recorded in `replays/`, keyed by a hash of the exact request:
`RECONCILE_LLM_MODE=replay`, the default, answers from there with no model, key or network; `record`
calls the model for what is missing; `live` always calls it. Keys come from the environment, or from
the file given to `reconcile bench --env-file`, which reads only the keys it needs.

From [`reports/llm.md`](reports/llm.md), dataset 1.0.0:

| | local, camt.053 | local, CSV | Claude Opus 5.5, camt.053 |
|---|---:|---:|---:|
| Lines sent to the model | 31 (15.5 %) | 34 (17.0 %) | 31 (15.5 %) |
| Right / wrong / unsure proposals | 31 / 0 / 0 | 34 / 0 / 0 | 31 / 0 / 0 |
| Lettering, rules alone | 70.3 % | 67.0 % | 70.3 % |
| Lettering, rules then approved proposals | 100.0 % | 100.0 % | 100.0 % |
| Errors avoided against greedy rules | 4 | 7 | 4 |
| Cost of the run, per ambiguous line | $0, $0 | $0, $0 | $0.136, $0.0044 |
| Median wait per answer | 2.7 s | 2.6 s | 122 s (one batch) |

Measured on 2026-12-20, dataset 1.0.0, at commit `520e8a7`. Models:

| | Version | Setup |
|---|---|---|
| Claude | `claude-opus-5-5` (Claude Opus 5.5) | Message Batches API at half price, effort `medium`, prompt cache |
| Local | `qwen4`: Qwen4-35B-A3B, Unsloth GGUF `UD-IQ4_XS` | llama.cpp 1.2.0 (build 13368) `llama-server`, no reasoning, Apple silicon Mac |

Replay both with no model, key or network, and compare with the committed report:

```sh
make bench-check
```

`make bench` rewrites `reports/llm.md` from the recorded answers. Mistral is not compared: the
only two providers are Claude and the local one.

"Errors avoided" counts the wrong entries that less careful rules would have written: rules that
settle every line with a candidate (a cited invoice whatever its balance, else the oldest one).
On this dataset that is the duplicate payments, and in the CSV the grouped payments whose label was
cut off. Lettering counts a line right when it goes to exactly the invoices it settles, not how the
amount is split. The dataset is small and the prompt was tuned on it, so these numbers say the
pipeline works, not how a model fares on real statements. Explanations read well but are not
always right in their arithmetic: they help a reviewer, they do not replace the check.

## What these numbers are worth

- The dataset is easy. It is synthetic, small (200 lines, 31 to 34 of them ambiguous) and cleaner
  than a real statement. Both models get every ambiguous line right, so it cannot tell them apart.
- The model instructions were tuned on this same dataset, so the results are not held out.
- Each model ran once. There is no spread, and a latency of 122 s is a batch queue, not a speed.
- Real statements bring formats, labels and customer habits this generator does not produce.

To judge a model for your own data, put your statements and invoices through `reconcile` and read
the report; do not rely on these figures.

## Review UI

`web/` is a small TypeScript page, no framework: the queue, one card per line with the proposal,
its score and explanation, the candidates with their open balance, and approve, book on another
invoice, or reject; then the journal. `npm --prefix web run dev` serves it with hot reload
against the API on port 8000. It follows the system light or dark theme and works down to 360 px.

![Review queue, light theme](docs/review-queue.png)

## Tracing

`make tracing` starts a self-hosted [Langfuse](https://langfuse.com) on `http://127.0.0.1:3000`
(login `demo@example.com` / `local-demo-password`, local only). With the `LANGFUSE_*` variables of
`.env.example` set, every real model call is traced with its prompt, answer, tokens and cost;
replayed answers are not.

## License

MIT
