# Rule-based matching

Dataset 1.0.0, seed 4242. No model is called. Regenerate with `make measure`.

| | camt.053 | CSV |
|---|---:|---:|
| Statement lines | 200 | 200 |
| Lines that settle an invoice | 91 | 91 |
| Lettering rate (right matches / lines that settle an invoice) | 70.3 % | 67.0 % |
| Automatic matches | 64 | 61 |
| Errors (wrong automatic matches) | 0 | 0 |
| Precision | 100.0 % | 100.0 % |
| Left for review (ambiguous) | 31 (15.5 %) | 34 (17.0 %) |
| Review lines with the answer among candidates | 27 | 27 |
| Missed (no candidate, but settles an invoice) | 0 | 0 |
| Rightly left alone (settles no invoice) | 105 | 105 |

## camt.053: by kind of line

| Kind | correct | wrong | review | missed | rejected |
|---|---:|---:|---:|---:|---:|
| exact_reference | 36 | 0 | 0 | 0 | 0 |
| reference_variant | 8 | 0 | 0 | 0 | 0 |
| name_only | 8 | 0 | 0 | 0 | 0 |
| poor_label | 0 | 0 | 6 | 0 | 0 |
| rounding | 5 | 0 | 1 | 0 | 0 |
| bank_fee | 0 | 0 | 3 | 0 | 0 |
| partial | 0 | 0 | 14 | 0 | 0 |
| grouped_reference | 4 | 0 | 0 | 0 | 0 |
| grouped_name | 3 | 0 | 0 | 0 | 0 |
| recurring | 0 | 0 | 3 | 0 | 0 |
| duplicate | 0 | 0 | 4 | 0 | 0 |
| no_invoice | 0 | 0 | 0 | 0 | 105 |

Rules fired: amount_only 6, counterparty_amount 8, counterparty_group 3, counterparty_open_invoices 3, no_candidate 105, reference 53, reference_mismatch 22.

## CSV: by kind of line

| Kind | correct | wrong | review | missed | rejected |
|---|---:|---:|---:|---:|---:|
| exact_reference | 36 | 0 | 0 | 0 | 0 |
| reference_variant | 8 | 0 | 0 | 0 | 0 |
| name_only | 8 | 0 | 0 | 0 | 0 |
| poor_label | 0 | 0 | 6 | 0 | 0 |
| rounding | 5 | 0 | 1 | 0 | 0 |
| bank_fee | 0 | 0 | 3 | 0 | 0 |
| partial | 0 | 0 | 14 | 0 | 0 |
| grouped_reference | 1 | 0 | 3 | 0 | 0 |
| grouped_name | 3 | 0 | 0 | 0 | 0 |
| recurring | 0 | 0 | 3 | 0 | 0 |
| duplicate | 0 | 0 | 4 | 0 | 0 |
| no_invoice | 0 | 0 | 0 | 0 | 105 |

Rules fired: amount_only 6, counterparty_amount 8, counterparty_group 3, counterparty_open_invoices 3, no_candidate 105, reference 50, reference_mismatch 25.
