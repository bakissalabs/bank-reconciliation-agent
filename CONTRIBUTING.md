# Contributing

Bug reports and pull requests are welcome. For a larger change, open an issue first.

```sh
make setup   # Python and UI dependencies (Python 3.13, uv, Node, Docker)
make check   # lint, types, dataset replay, reports, UI build, tests
```

`make check` must pass. It starts Postgres in Docker and never calls a model: answers come from
`replays/`. If you change a prompt or the dataset, rerecord with `reconcile bench --record` and
commit the updated `replays/` and `reports/`; a changed dataset needs a new generator version.

Commits: one line, `type(scope): subject`, in English.
