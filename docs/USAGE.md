# Usage

How to run Insidefolio with Docker or from Python, and the options of the
command line and of the web page.

- [Docker](#docker)
  - [Docker Compose](#docker-compose)
  - [Published image](#published-image)
- [Python package](#python-package)
- [Command line](#command-line)
  - [Options of `analyze`](#options-of-analyze)
  - [Report sections](#report-sections)
  - [Look-through as a CSV](#look-through-as-a-csv)
- [Web page](#web-page)
  - [Uploads and reports](#uploads-and-reports)
- [Holdings files and cache](#holdings-files-and-cache)
- [OpenFIGI key](#openfigi-key)

## Docker

For regular use, the recommended way is [Docker Compose](#docker-compose), from a
clone of the repository. Without a clone, use the [published image](#published-image).

### Docker Compose

From a clone of the repository, Compose builds the image from the source and
runs it with the ports and folders already set. There are two services: `web`,
the web page, and `cli`, the command line, which runs only when you call it.

**Web page:**

```bash
docker compose up --build -d     # build, then start in the background
docker compose logs -f web       # follow the log (Ctrl+C to leave it)
docker compose down              # stop and remove the container
```

Then open <http://localhost:8080>. The page answers on your computer only, and
starts again with Docker until you run `docker compose down`.

**Command line**, on the bundled example:

```bash
mkdir -p .data out
docker compose build web         # once: cli uses the same image
docker compose run --rm cli analyze examples/example_portfolio.csv \
  --config examples/config.example.yaml --out /out
```

On your own files, put them in `.data/`. The container sees that folder as
`/data`, read-only, and writes the report to `out/` through `/out`:

```bash
docker compose run --rm cli analyze /data/portfolio.csv --out /out
```

Add `--config /data/config.yaml` if you have a configuration, and any other
[option of `analyze`](#options-of-analyze). Without `--out /out` the report stays
in the container and is lost with it. Git ignores both folders, so your data
stays out of the repository.

- **After a `git pull`**, build again: `docker compose up --build -d`.
- **Another port**: in `docker-compose.yml`, change the first `8080` of
  `127.0.0.1:8080:8080`. Keep `127.0.0.1`: the page has no login.

### Published image

The image [`lboc80/insidefolio`](https://hub.docker.com/r/lboc80/insidefolio)
holds the command line and the web page (Linux, `amd64` and `arm64`).

```bash
docker pull lboc80/insidefolio
docker run --rm -p 127.0.0.1:8080:8080 lboc80/insidefolio web --host 0.0.0.0
```

Then open <http://localhost:8080>. For another port, change the first `8080`.
Run `docker pull` again to update.

For the command line, mount your files read-only and mount an output folder:

```bash
mkdir -p out
docker run --rm \
  -v "$PWD/my_portfolio.csv:/data/portfolio.csv:ro" \
  -v "$PWD/my_config.yaml:/data/config.yaml:ro" \
  -v "$PWD/out:/out" \
  lboc80/insidefolio analyze /data/portfolio.csv --config /data/config.yaml --out /out
```

To build the image yourself, from a clone: `docker build -t insidefolio .`

## Python package

With Python 3.12 or later:

```bash
pip install insidefolio                  # the command line
pip install "insidefolio[web]"           # also the local web page
pip install "insidefolio[excel]"         # also the fund holdings published in Excel
pip install "insidefolio[web,excel]"     # everything, as in the Docker image
```

The `excel` extra reads the holdings that some issuers publish as an Excel
file: the Xtrackers and SPDR sources of the configuration, and any `.xlsx` file
you put in `holdings/`. Without it, such a fund falls back to the
next source in its list, or is left out of the look-through with a warning.

From a clone of the [repository](https://github.com/lboc80/insidefolio):
`pip install .`

To update: `pip install --upgrade insidefolio`.

## Command line

```bash
insidefolio analyze my_portfolio.csv --config my_config.yaml
```

This prints a summary in the terminal and writes
`portfolio-analysis_<date>.pdf` in the current folder. The configuration is
optional. `insidefolio --help`, and `--help` after each command, list the
options.

### Options of `analyze`

| Option | Meaning |
|---|---|
| `--config FILE` | YAML file that overrides what is inferred from the portfolio (see [CONFIGURATION.md](CONFIGURATION.md)). |
| `--format pdf\|md\|both\|none` | Report to write (default `pdf`; `none` for the terminal summary only). |
| `--out DIR` | Folder for the report files (default: the current folder). |
| `--sections a,b,3` | Only these sections, by name or number. The conclusions are always included. |
| `--language en\|it` | Report language (default: the configuration's `report.language`, else English). |
| `--as-of YYYY-MM-DD` | Analysis date (default: the extraction date of the portfolio file). Later prices and exchange rates are not used. |
| `--json FILE` | Also write the full results as JSON. The figures of the whole portfolio, as in the report, are under `with_fixed_income`; the ones next to it are about funds and stocks alone. |
| `--check` | Show what is inferred from the portfolio and stop. |
| `--quiet` | Plain log lines instead of a progress bar. |

### Report sections

In report order, from 1 to 9: `black-litterman`, `monte-carlo`, `stress`, `risk`,
`currency`, `factors`, `concentration`, `frontier`, `conclusions`.

The Markdown report is a twin of the PDF: tables you can paste anywhere,
Mermaid diagrams where a chart allows it (GitHub, Obsidian, VS Code) and the
charts as PNG files in a `_charts` folder next to it.

### Look-through as a CSV

```bash
insidefolio holdings my_portfolio.csv --config my_config.yaml --out out/
```

This writes what your funds hold, company by company, to
`holdings_lookthrough_<date>.csv`. It takes `--config`, `--as-of`, `--out` and
`--quiet`, as `analyze` does.

## Web page

A small local page to upload the portfolio file, or to type the positions one
row at a time, and download the PDF report. It writes the PDF only: for Markdown,
JSON or CSV use the command line.

```bash
pip install "insidefolio[web]"
insidefolio web
```

Then open <http://localhost:8080> (`--port` changes it). **The page has no
login: keep it on your computer.** It is in English and Italian.

A typed position needs the ISIN, the quantity and the average cost; the name is
optional, but write it for a bond (see
[The smallest file](PORTFOLIO.md#the-smallest-file)). For a bond, the quantity is
the nominal and the average cost is per 100. Decimals can have a dot or a comma; do not write a thousands separator, as
`1,234` is read as 1.234. There can be up to 200 rows, and the value of each is
worked out from market prices (see [Fields](PORTFOLIO.md#fields)).

### Uploads and reports

While the server is running, the uploaded file is deleted as soon as the analysis
ends, and the report some time later. If you stop the server before that, what is
left depends on where the files are:

- with `insidefolio web`, in a temporary folder that is removed when the server
  stops;
- with `docker run --rm`, in the container, which is removed too;
- with Docker Compose, in the volume `pa_jobs`, until the server starts again. To
  delete them at once: `docker compose down -v`.

These environment variables change how the server works:

| Variable | Meaning |
|---|---|
| `PA_JOBS_DIR` | Folder for uploads and reports. Without it, they go to a temporary folder that is removed when the server stops. At start, the server deletes the job folders a previous run left there, and nothing else. |
| `PA_REPORT_MINUTES` | Minutes a report stays available (default 30). |
| `PA_MAX_JOBS` | Analyses waiting or running at once (default 4); past that the page answers 503. |

A portfolio file can be up to 1 MiB, a configuration up to 256 KiB and a whole
request up to 2 MiB. What an
uploaded configuration may set is limited too: see
[CONFIGURATION.md](CONFIGURATION.md#on-the-web-page).

## Holdings files and cache

The tool keeps a `holdings` folder in the directory you run it from (another
place: `model.lookthrough.holdings_dir`). It has two uses:

- **Cache.** Fund holdings, fund facts, bond terms, company profiles and the
  tickers found are kept there, and most of them are asked for again after 7
  days. You can delete the folder at any time, apart from the files you put
  there yourself.
- **Your own files.** To use the holdings file you downloaded from an issuer, put
  it in the folder as a `.csv` or `.xlsx` named after the ISIN or the ticker of
  the fund (for example `holdings/IE00B4L5Y983.csv`). It always wins
  over every other source.

In a Docker container the folder is `/app/holdings` and is lost when the
container is removed. That only means downloading again. To use your own files,
mount an existing folder there, for example with `-v "$PWD/holdings:/app/holdings"`.

## OpenFIGI key

The tool works without an OpenFIGI key. With a free one, more ISINs fit in each
request. It is read from the environment variable `OPENFIGI_API_KEY`
(`sources.openfigi.api_key_env` changes the name):

- in a terminal: `export OPENFIGI_API_KEY=...`;
- with `docker run`: add `-e OPENFIGI_API_KEY`;
- with Compose: set it under `environment:` of the service you use, in
  `docker-compose.yml`.
