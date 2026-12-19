# bank-reconciliation-agent

Matches bank statement lines to French invoices. Deterministic rules go first and only settle a
line when the evidence leaves one answer. Everything else goes to a review queue, with its
candidates and the reason it was left there.

Technical demo. Not accounting software, no warranty of any kind.

## Quick start

Needs Python 3.13, [uv](https://docs.astral.sh/uv/) and Docker.

```sh
make setup      # install dependencies
make check      # lint, types, dataset replay, report, tests (starts Postgres)
make measure    # score the rules, rewrite reports/rules.md
make up         # API and Postgres in Docker, dataset loaded, on http://127.0.0.1:8000
```

Then `POST /reconcile` runs the rules over the stored statement, and
`GET /decisions?status=ambiguous` is the review queue. Postgres listens on `127.0.0.1:55432`;
set `DATABASE_URL` (see `.env.example`) to use another one.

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

## License

MIT
