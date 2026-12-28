# Product: israeli-supermarket-parsers

**Status:** first draft, Dec 28, written from the repo's README and what is
known of the system; Sefi corrects it. **Kept by:** the releaser, at each
release, from the product-manager's decision on the issue (see root's
`product/vision.md`, "Product docs"). A bug is a promise below that doesn't
hold; anything else is a feature.

## Customers

| Customer | Reaches it through | What they rely on |
|---|---|---|
| The data fetcher (daily-publish-supermarket-data, parent service) | the PyPI package `il-supermarket-parser`, weekly release | every downloaded file turned into rows |
| Developers outside the project | PyPI and Docker | parsing what the scraper downloaded, with one call |

## What it promises

- **Coverage:** a parser for every chain the scraper downloads, for store, price and promo files; the exception is a file the chain publishes broken, which is reported, not dropped.
- **One call:** `ConvertingTask` parses a folder of downloads into CSV, with optional filters by parser, file type and process count.
- **Daily check:** the test suite runs every day against fresh files.

## Changed

| Date | Issue | What changed for the customer |
|---|---|---|
| 2026-12-28 | first draft | none: this describes what runs today |
