# Configuration

Every setting the code reads. This repo has no compose file or `.env.example`:
the Docker image and the GitHub workflows set none of the parser settings
below, so each one takes its default unless whoever runs the image or calls
`ConvertingTask` sets it.

## Environment variables read by `main.py` (Docker image)

`main.py` turns these into `ConvertingTask` arguments. The Docker `prod`
target runs `python main.py`.

| Variable | Default | What it changes |
|---|---|---|
| `DATA_FOLDER` | `dumps` | Folder the files are read from (one sub-folder per chain, as the scraper writes it). |
| `OUTPUT_FOLDER` | `outputs` | Folder the CSV files are written to. |
| `STATUS_FOLDER` | value of `OUTPUT_FOLDER` | Folder the JSON status files are written to. |
| `ENABLED_PARSERS` | all parsers | Comma-separated `ParserFactory` names (e.g. `SHUFERSAL,BAREKET`). An unknown name fails at startup. |
| `ENABLED_FILE_TYPES` | all file types | Comma-separated `FileTypesFilters` names (`STORE_FILE`, `PRICE_FILE`, `PRICE_FULL_FILE`, `PROMO_FILE`, `PROMO_FULL_FILE`). An unknown name fails at startup. |
| `NUMBER_OF_PROCESSES` | `6` | How many (parser, file type) jobs run at once. Not an integer fails at startup. |
| `LIMIT` | no limit | Most files each (parser, file type) job parses. Not an integer fails at startup. |

`main.py` always writes CSV output and JSON status. Kafka, MongoDB and queue
output, and MongoDB status, are only reachable through `ConvertingTask`.

## Environment variables read by the package

These apply however the package is run (Docker or `ConvertingTask`).

| Variable | Default | What it changes |
|---|---|---|
| `PARSER_VERIFY_EXTRACTION` | `off` | `full` checks each parsed file against its XML (see the README). Any value other than `off`/`full` fails at startup. `ConvertingTask(extraction_verification=...)` overrides it. |
| `PARSER_TASK_TIMEOUT_SECONDS` | unset (no limit) | Wall-clock limit for one (parser, file type) job. A job over the limit is killed and recorded as failed; the other jobs go on. `0` or an invalid value means no limit (an invalid value logs a warning). |
| `PARSER_STREAMING_MIN_BYTES` | `50000000` (50 MB) | A file of this size or more is streamed, so memory stays flat; smaller files load the full XML tree, which is faster. An invalid value falls back to the default. |

## Environment variables read by tests and scripts

| Variable | Default | Where read | What it changes |
|---|---|---|---|
| `NUM_SAMPLES` | `10` | `parsers/tests/test_case.py` | How many files the per-chain tests download and parse. |
| `VALIDATE_LOG_LEVEL` | `ERROR` | `scripts/validate_parsing.py` | Log level of the parse check script. |

The Dockerfile sets `TZ=Asia/Jerusalem` in the image.

## `ConvertingTask` arguments

| Argument | Default | What it changes |
|---|---|---|
| `source_configuration` | required | `{"folder": path}` reads a folder; `{"queue_handlers": scraper.consume()}` reads files from a running scraper's queue. |
| `output_configuration` | required | A list; each entry is one output and every row goes to all of them. See below. |
| `status_configuration` | required | `{"database_type": "json", "base_path": path}` or `{"database_type": "mongo", "connection_url", "collection_name", "db_name"}`. |
| `multiprocessing` | `6` | How many (parser, file type) jobs run at once. |
| `enabled_parsers` | all parsers | List of `ParserFactory` names. |
| `files_types` | all file types | List of `FileTypesFilters` names. |
| `extraction_verification` | `None` (reads `PARSER_VERIFY_EXTRACTION`) | `"off"` or `"full"`. |

`task.start(limit=N)` sets the most files each (parser, file type) job parses.

### Output entries

| `output_mode` | Other keys | Writes |
|---|---|---|
| `csv` | `output_folder` | `{output_folder}/{file_type}_{parser}.csv`, lower case. |
| `kafka` | `kafka_config.bootstrap_servers`, `kafka_config.topic_template` (default `{enabled_scraper}_{enabled_file_type}`) | One JSON message per row to the topic the template gives. |
| `mongo` | `mongo_config.connection_url`, `db_name`, `collection_template` (default `{enabled_scraper}_{enabled_file_type}`) | One document per row. |
| `queue` | `queue_type: "memory"` | Rows to in-memory queues; read them with `task.consume()` before `task.start()`. |

### Status

JSON status writes one file per job: `{base_path}/{parser}_{file_type}.json`,
lower case. MongoDB status writes to `db_name`/`collection_name`.

## Scripts

`scripts/validate_parsing.py` downloads files with the scraper and parses
them, stopping each parser at its first failure. Flags: one of
`--per-engine`, `--all-listed`, `--parsers NAME,...`; plus `--file-types`,
`--limit`, `--output` (default `scripts/validation_parsing.json`),
`--fail-on-error` (default) / `--no-fail-on-error`.
