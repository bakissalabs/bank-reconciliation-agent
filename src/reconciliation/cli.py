"""Command line: `reconcile generate | verify | measure | load`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from reconciliation.dataset import files
from reconciliation.dataset.generator import DEFAULT_SEED, GENERATOR_VERSION, generate
from reconciliation.evaluation import Score, report_json, report_markdown, score
from reconciliation.matching import match
from reconciliation.statements import read_camt, read_csv, read_statement

DATA_DIR = Path("data/synthetic")
REPORT_DIR = Path("reports")
REPORT_MD = "rules.md"
REPORT_JSON = "rules.json"


def _generate(args: argparse.Namespace) -> int:
    written = files.write(generate(args.seed), args.out)
    print(f"dataset {GENERATOR_VERSION}, seed {args.seed}: {files.digest(written)}")
    return 0


def _verify(args: argparse.Namespace) -> int:
    """Regenerate from the manifest's seed and compare byte for byte."""
    manifest = json.loads((args.dir / files.MANIFEST).read_text(encoding="utf-8"))
    if manifest["version"] != GENERATOR_VERSION:
        print(f"{args.dir} holds {manifest['version']}, generator is {GENERATOR_VERSION}")
        return 1
    expected = files.render(generate(manifest["seed"]))
    stale = [
        name
        for name, data in expected.items()
        if not (args.dir / name).is_file() or (args.dir / name).read_bytes() != data
    ]
    if stale:
        print(f"out of date: {', '.join(stale)}; run `make data`")
        return 1
    published = files.PUBLISHED.get(GENERATOR_VERSION)
    if manifest["seed"] == DEFAULT_SEED and published != files.digest(expected):
        print(f"output of {GENERATOR_VERSION} changed: bump GENERATOR_VERSION and PUBLISHED")
        return 1
    print(f"dataset {GENERATOR_VERSION} regenerates identically: {files.digest(expected)}")
    return 0


def measure(data: Path) -> tuple[str, str]:
    """Run the rules on both statement formats and render the report (Markdown, JSON)."""
    manifest = json.loads((data / files.MANIFEST).read_text(encoding="utf-8"))
    invoices = files.load_invoices(data / files.INVOICES)
    truth = files.load_truth(data / files.TRUTH)
    scores: dict[str, Score] = {
        "camt.053": score(match(invoices, read_camt(data / files.STATEMENT_CAMT)), truth),
        "CSV": score(match(invoices, read_csv(data / files.STATEMENT_CSV)), truth),
    }
    version, seed = manifest["version"], manifest["seed"]
    return report_markdown(version, seed, scores), report_json(version, seed, scores)


def _measure(args: argparse.Namespace) -> int:
    markdown, data = measure(args.data)
    targets = {args.out / REPORT_MD: markdown, args.out / REPORT_JSON: data}
    if args.check:
        stale = [
            str(p) for p, text in targets.items()
            if not p.is_file() or p.read_text(encoding="utf-8") != text
        ]  # fmt: skip
        if stale:
            print(f"out of date: {', '.join(stale)}; run `make measure`")
            return 1
        print("report is up to date")
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    for path, text in targets.items():
        path.write_text(text, encoding="utf-8")
    print(markdown)
    return 0


def _load(args: argparse.Namespace) -> int:
    from reconciliation import db  # noqa: PLC0415 - the other commands need no database

    with db.connect() as conn:
        db.migrate(conn)
        invoices = files.load_invoices(args.data / files.INVOICES)
        lines = read_statement(args.statement or args.data / files.STATEMENT_CAMT)
        db.replace_dataset(conn, invoices, lines)
    print(f"loaded {len(invoices)} invoices and {len(lines)} bank lines")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(prog="reconcile", description=__doc__)
    commands = parser.add_subparsers(required=True)

    sub = commands.add_parser("generate", help="write the synthetic dataset")
    sub.add_argument("--seed", type=int, default=DEFAULT_SEED)
    sub.add_argument("--out", type=Path, default=DATA_DIR)
    sub.set_defaults(func=_generate)

    sub = commands.add_parser("verify", help="check the dataset regenerates identically")
    sub.add_argument("--dir", type=Path, default=DATA_DIR)
    sub.set_defaults(func=_verify)

    sub = commands.add_parser("measure", help="score the rules against the ground truth")
    sub.add_argument("--data", type=Path, default=DATA_DIR)
    sub.add_argument("--out", type=Path, default=REPORT_DIR)
    sub.add_argument("--check", action="store_true", help="fail if the report is out of date")
    sub.set_defaults(func=_measure)

    sub = commands.add_parser("load", help="load the dataset into Postgres")
    sub.add_argument("--data", type=Path, default=DATA_DIR)
    sub.add_argument(
        "--statement", type=Path, help="camt.053 (.xml) or CSV statement; default: the dataset's"
    )
    sub.set_defaults(func=_load)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
