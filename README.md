Israel Supermarket Parsers: Clients to parser the data published by the supermarkets.
=======================================
This is a parser for ALL the supermarket chains listed in the GOV.IL site.

שקיפות מחירים (השוואת מחירים) - https://www.gov.il/he/departments/legalInfo/cpfta_prices_regulations
הגדרת הקבצים שהיו צריכים להיות זמינים באתרים - https://www.nevo.co.il/law_html/law01/501_131.htm


[![Unit & Integration Tests](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/test-suite.yml/badge.svg)](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/test-suite.yml)
[![CodeQL](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/codeql.yml/badge.svg)](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/codeql.yml)
[![Pylint](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/pylint.yml/badge.svg)](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/pylint.yml)
[![Publish Docker image](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/docker-publish.yml)
[![Upload Python Package](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/python-publish.yml/badge.svg)](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/python-publish.yml)

Daily Automatic Testing
----
The test suite is scheduled to run daily, so you can see if the supermarket chains have changed something in their interface and the package will not work properly.

Status: 
[![Scheduled Tests](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/test-suite.yml/badge.svg?event=schedule)](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/actions/workflows/test-suite.yml)


## 🤗 Want to support my work?
<p align="center">
    <a href="https://buymeacoffee.com/erlichsefi" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" style="height: 60px !important;width: 217px !important;">
    </a>
</p> 

Got a question?
---------------

You can email me at erlichsefi@gmail.com

If you think you've found a bug:

- Create issue in [issue tracker](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/issues) to see if
  it's already been reported
- Please consider solving the issue by yourself and creating a pull request.

What it does
-------------

**Rule:** it reads the files the scraper downloaded (store files, price files
and promo files of every chain) and turns each file into rows, one row per
store, item or promotion; the exception is a file it already parsed with the
same content, which it skips.

Download the files with https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-scarpers.
Then parse all of them with:

```python
from il_supermarket_parsers import ConvertingTask

task = ConvertingTask(
    source_configuration={"folder": "dumps"},
    output_configuration=[{"output_mode": "csv", "output_folder": "outputs"}],
    status_configuration={"database_type": "json", "base_path": "outputs"},
)
task.start()
task.join()
```

Optional arguments: `enabled_parsers`, `files_types` and `multiprocessing`
(in Docker: `ENABLED_PARSERS`, `ENABLED_FILE_TYPES`, `NUMBER_OF_PROCESSES`).
`task.start(limit=10)` parses at most 10 files per (parser, file type) job.

Inputs
------

- **Folder:** `{folder}/{chain folder}/{file name}`, the layout the scraper
  writes. A file whose file name the scraper's naming rules don't match is
  skipped with a warning.
- **Queue:** `{"queue_handlers": scraper.consume()}` takes files straight from
  a running scraper, without a folder.
- Each file is a chain's XML: store file, price file, price full file, promo
  file or promo full file. The file type, chain id, store and date come from
  the file name.

Outputs
-------

- **Rows**, one per store, item or promotion, to every output configured:
  CSV (`{output_folder}/{file_type}_{parser}.csv`), Kafka (topic
  `{parser}_{file_type}` by default), MongoDB (collection
  `{parser}_{file_type}` by default) or in-memory queues.
- In CSV, a cell equal to the cell above it from the same file is left
  empty (forward-fill restores it); a missing or empty value is written as
  `''`. A promotion's nested items are one JSON cell. A column that first
  appears in a later file is added to the CSV, with `''` in earlier rows.
- **Status** per (parser, file type): which files were registered, parsed,
  skipped or failed, with row counts and errors. JSON
  (`{base_path}/{parser}_{file_type}.json`) or MongoDB.

Configuration
-------------

Every setting, its default and what it changes:
[docs/configuration.md](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/blob/main/docs/configuration.md).
In short: Docker reads `DATA_FOLDER`, `OUTPUT_FOLDER`, `STATUS_FOLDER`,
`ENABLED_PARSERS`, `ENABLED_FILE_TYPES`, `NUMBER_OF_PROCESSES`, `LIMIT`; the
package also reads `PARSER_VERIFY_EXTRACTION`, `PARSER_TASK_TIMEOUT_SECONDS`
and `PARSER_STREAMING_MIN_BYTES`. This repo sets none of them in its
workflows; each takes its default unless the caller sets it.

Behavior
--------

- Each (parser, file type) pair is one job; jobs run in parallel, up to
  `multiprocessing` (default 6) at once.
- Within a job, files are parsed in order of the date in their file name.
- A file already parsed for an output, with the same file name and content,
  is skipped for that output.
- An empty file (0 bytes) is skipped and recorded as skipped.
- A file that fails to parse is recorded as failed, its rows not yet
  written to CSV are dropped, and the job goes on with the next file.
- If one output fails to take a file, the other outputs still get it; only
  the failed output parses it again next run.
- After a crash mid-file, the next run cuts the CSV back to its last recorded
  size and parses the interrupted file first.
- A job whose worker process dies (for example out of memory) is recorded as
  failed; the other jobs keep running. With `PARSER_TASK_TIMEOUT_SECONDS`
  set, a job over the limit is killed and recorded the same way.
- Files of 50 MB or more (`PARSER_STREAMING_MIN_BYTES`) are streamed, so
  memory stays flat.
- An unknown parser name or file type name fails at startup.

How it runs and ships
---------------------

### Install

il_supermarket_parsers can be installed using pip:

    python3 -m pip install il-supermarket-parser

If you want to run the latest version of the code, you can install it from the
repo directly:

    python3 -m pip install -U git+https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers.git
    # or if you don't have 'git' installed
    python3 -m pip install -U https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-parsers/archive/refs/heads/main.zip
    

### Running Docker

Build yourself:

    docker build -t erlichsefi/israeli-supermarket-parsers --target prod .

or pull the existing image from docker hub:

    docker pull erlichsefi/israeli-supermarket-parsers:latest


Then running it using:


    docker run  -v "./dumps:/usr/src/app/dumps" \
                -v "./outputs:/usr/src/app/outputs" \
                -e ENABLED_PARSERS="BAREKET,YAYNO_BITAN_AND_CARREFOUR" \
                -e ENABLED_FILE_TYPES="STORE_FILE" \
                -e NUMBER_OF_PROCESSES=4 \
                -e LIMIT=1 \
                erlichsefi/israeli-supermarket-parsers

Optional paths (defaults match the volumes above): `DATA_FOLDER` (input), `OUTPUT_FOLDER` (CSV output), `STATUS_FOLDER` (JSON status; defaults to `OUTPUT_FOLDER`). Optional tuning: `NUMBER_OF_PROCESSES`, `ENABLED_PARSERS`, and `ENABLED_FILE_TYPES` (comma-separated enum names), `LIMIT`.

### Tests

    pip install -r requirements.txt -r requirements-dev.txt
    python -m pytest .

The per-chain tests download fresh files from each chain with the scraper
(`NUM_SAMPLES`, default 10, files each), so they need internet access. CI
runs the same tests in Docker (`--target test`) and lint with the `lint`
target.

### How a change reaches production

1. A pull request to `main` runs the test suite, Pylint and CodeQL.
2. The test suite also runs every day at 07:17 UTC on `main`. A failed
   scheduled run opens an issue.
3. On Saturday and Sunday (UTC), a green scheduled run starts the weekly
   release. If `main` has commits since the last `v*` tag, it bumps the patch
   version in `setup.py`, tags it and publishes a GitHub release; otherwise
   it does nothing.
4. A published release uploads the package to PyPI (`il-supermarket-parser`)
   and pushes the Docker image `erlichsefi/israeli-supermarket-parsers`.

Extraction verification
-----------------------

Set `PARSER_VERIFY_EXTRACTION=full` (default `off`) to check every parsed file
against its XML in production, the same checks the chain test suite makes:
row count vs id tags, header and id columns, every XML tag captured, nested
element counts, and every cell value. `ConvertingTask(extraction_verification=...)`
overrides the env var. Any other value fails at startup.

A file that does not match is recorded as failed in the parser status, with
the mismatch as its error. Its rows are still written, so the data is not
lost, and the failure shows up in the parse success rate.

The check reuses the XML the parser already loaded and the rows it already
holds, so it adds no extra file read and almost no memory. Measured on 26 real
PriceFull/PromoFull/Stores files (180 MB, Shufersal, King Store, Wolt), parsing
took 9.0 s with `off` and 16.4 to 17.2 s with `full`, about 1.9x. Peak memory
stayed the same.

Contributing
------------

Help in testing, development, documentation and other tasks is
highly appreciated and useful to the project. There are tasks for
contributors of all experience levels.

If you need help getting started, don't hesitate to contact me.


Development status
------------------

IL SuperMarket Parser is beta software. It is released weekly when `main` has new commits.
