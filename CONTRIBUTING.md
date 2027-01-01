# Contributing

Thanks for looking. A few things keep the project easy to work on.

## Set up

Python 3.12 or later.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

## The checks

Run these before sending a change; all three must pass:

```bash
ruff format . && ruff check .
mypy src
pytest -m "not slow" --cov
```

The full suite takes about a minute; add `-n 4 --dist loadfile` to run it in
parallel. `--cov` also checks that line coverage stays
at or above 80 %.

## Tests never use the network

`pytest-socket` blocks every socket. Prices, holdings and rates come from the
fakes in `insidefolio.testing` and from the reference scenario
(`tests/fixtures/`). A test that needs data from a new source adds a fake for
it; it does not call the real service.

The numerical engine is regression-tested against a reference run
(`tests/fixtures/reference.json`): a change that moves a number must say why,
and the reference is regenerated deliberately, not to make a test pass.

## Never commit personal data

The repository must not contain a real portfolio: no real positions, amounts,
account data or personal details, in code, tests, fixtures, examples or
documents. Use fictitious values (for example the ISIN `IE0000000009`) in new
tests and examples. `tests/test_no_personal_data.py` guards this; extend its
list rather than working around it.

## Layout

The [README](README.md#pipeline-architecture) shows the pipeline,
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) the package layout and how the
report is built, and [docs/METHOD.md](docs/METHOD.md) the calculations.

## The web page's CSS

The web page uses [DaisyUI](https://daisyui.com), compiled into
`src/insidefolio/web/static/app.css` so that nothing is loaded from the
internet. After changing a template, rebuild it with Node 20 or later:
`cd web && npm install && npm run build:css`.

## Documentation

Each fact lives in one place: the README summarises and links to `docs/`. Its
links are absolute, because PyPI shows it too; those inside `docs/` are relative.
A change to an option, a default or the portfolio format updates the page that
describes it.

The example report and the page images in the README are generated, offline and
on simulated data, by a script that needs `pdftoppm` (from Poppler):

```bash
python scripts/example_report.py
```

Run it when a change alters how the report looks, check the pages, and commit the
PDF together with the images. The PDF is about 2 MB and every new version stays
in the history, so leave it out of changes that do not touch the report.

## Style

- Code, comments, docstrings and names are in English. Report labels live in
  `report/locales/<language>.yaml`; a label added to one language is added to
  the other (a test checks they match).
- Lines up to 100 characters, formatted with `ruff format`; type hints on
  public functions (`mypy` is strict).
- Configuration is data: a ticker, bound, proxy or scenario belongs in the
  YAML, not in the code.

## A new language

Copy `src/insidefolio/report/locales/en.yaml` to `<code>.yaml`,
translate the values (quote a value that contains `: `), add the code to
`ReportConfig.language` in `config/models.py`, and the parity test will tell
you what is missing.
