"""A multi-output job keeps one status file for all its outputs.

The configured outputs are recorded once when the job starts. Every step is
recorded once per dump; only the write splits per output, so the dump's one
result lists the outputs that got the rows and those whose write failed.
A dump that reached one output but not the other is written only to the one
missing it on the next run.
"""

import json
import os
import shutil
import tempfile
import unittest

from il_supermarket_scarper.utils import DumpFolderNames
from il_supermarket_scarper.utils.databases import JsonDataBase

from il_supermarket_parsers.raw_parsing_pipeline import RawParsingPipeline
from il_supermarket_parsers.utils.data_loaders.data_loader import DataLoader
from il_supermarket_parsers.utils.output_writers import MultiOutputWriter
from il_supermarket_parsers.utils.output_writers.csv_output_writer import (
    CSVOutputWriter,
)
from il_supermarket_parsers.utils.output_writers.queue_output_writer import (
    QueueOutputWriter,
)
from il_supermarket_parsers.utils.status.parser_status import ParserStatus
from il_supermarket_parsers.utils.status.parser_status_contract import (
    ParserStatusOutput,
)

SCRAPER = "SHUFERSAL"
FILE_TYPE = "PRICE_FULL_FILE"
STATUS_NAME = f"{SCRAPER}_{FILE_TYPE}".lower()
CSV_NAME = "price_full_file_shufersal"
DUMP = "PriceFull7290027600007-001-20250101.xml"
PRICEFULL_XML = """<?xml version="1.0" encoding="utf-8"?>
<Root>
  <ChainId>7290027600007</ChainId>
  <SubChainId>1</SubChainId>
  <StoreId>001</StoreId>
  <BikoretNo>0</BikoretNo>
  <Items>
    <Item>
      <ItemCode>1001</ItemCode>
      <ItemType>0</ItemType>
      <ItemName>Milk</ItemName>
      <ItemPrice>6.90</ItemPrice>
    </Item>
  </Items>
</Root>
"""


class _ListQueue:
    """A queue that keeps what it is given; can refuse file-complete messages."""

    def __init__(self, refuse_file_complete=False):
        self.items = []
        self.refuse_file_complete = refuse_file_complete

    def put(self, item):
        """Keep the item, or fail like a broken queue on file-complete."""
        if self.refuse_file_complete and isinstance(item, dict):
            if "total_expected_records" in item:
                raise RuntimeError("queue is down")
        self.items.append(item)

    def rows(self):
        """Parsed rows received (no file-complete or close markers)."""
        return [
            item
            for item in self.items
            if isinstance(item, dict) and "total_expected_records" not in item
        ]


class TestOutputStatus(unittest.IsolatedAsyncioTestCase):
    """Per-output write results in one parser status file."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp()
        self.root = os.path.join(self._tmp, "dumps")
        self.output = os.path.join(self._tmp, "outputs")
        self.status_dir = os.path.join(self._tmp, "status")
        store = os.path.join(self.root, DumpFolderNames.SHUFERSAL.value)
        for folder in (store, self.output, self.status_dir):
            os.makedirs(folder)
        with open(os.path.join(store, DUMP), "w", encoding="utf-8") as handle:
            handle.write(PRICEFULL_XML)

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp)

    # -- helpers -----------------------------------------------------------

    async def _run(self, output_writer) -> None:
        """One parsing run into ``output_writer``."""
        pipeline = RawParsingPipeline(
            data_loader=DataLoader(self.root),
            output_writer=output_writer,
            parser_status=ParserStatus(
                JsonDataBase(STATUS_NAME, base_path=self.status_dir)
            ),
        )
        try:
            await pipeline.process(
                enabled_scraper=SCRAPER, enabled_file_types=FILE_TYPE
            )
        finally:
            await output_writer.close()

    def _csv_and(self, queue: _ListQueue) -> MultiOutputWriter:
        """A CSV + queue fan-out, as the factory builds it."""
        return MultiOutputWriter(
            [CSVOutputWriter(self.output, CSV_NAME), QueueOutputWriter(queue)]
        )

    def _status(self) -> dict:
        path = os.path.join(self.status_dir, STATUS_NAME + ".json")
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    def _csv(self) -> str:
        path = os.path.join(self.output, CSV_NAME + ".csv")
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def _count(self, status: str) -> int:
        return sum(1 for e in self._status()["events"] if e["status"] == status)

    def _outcomes(self) -> list:
        """(status, successful, failed outputs) of each processed/failed event."""
        return [
            (
                event["status"],
                event.get("successful_outputs"),
                sorted(event.get("failed_outputs") or {}),
            )
            for event in self._status()["events"]
            if event["status"] in ("processed", "failed")
        ]

    # -- tests -------------------------------------------------------------

    async def test_outputs_come_from_the_job_start(self):
        """Both outputs get the rows; every step is recorded once."""
        queue = _ListQueue()
        await self._run(self._csv_and(queue))

        started = self._status()["global_status"][0]
        self.assertEqual(started["outputs"], ["csv", "queue"])
        self.assertEqual(self._outcomes(), [("processed", ["csv", "queue"], [])])
        self.assertEqual(self._count("registered"), 1)
        # Nothing failed, so no failed_outputs key is written at all.
        self.assertNotIn("failed_outputs", self._status()["parsed_files"][0])
        processed = [e for e in self._status()["events"] if e["status"] == "processed"]
        self.assertNotIn("failed_outputs", processed[0])
        self.assertEqual(len(queue.rows()), 1)
        self.assertIn("1001", self._csv())
        self.assertTrue(ParserStatusOutput(**self._status()).validate_file_status())

    async def test_failed_output_is_retried_alone(self):
        """The queue failed: next run writes the dump to the queue only."""
        await self._run(self._csv_and(_ListQueue(refuse_file_complete=True)))
        self.assertEqual(self._outcomes(), [("processed", ["csv"], ["queue"])])
        csv_after_first_run = self._csv()

        queue = _ListQueue()
        await self._run(self._csv_and(queue))

        self.assertEqual(self._outcomes()[-1], ("processed", ["queue"], []))
        self.assertEqual(len(queue.rows()), 1)
        self.assertEqual(self._csv(), csv_after_first_run)
        self.assertTrue(ParserStatusOutput(**self._status()).validate_file_status())

    async def test_every_output_failing_is_one_failed_event(self):
        """No output took the dump: one "failed" event naming each output."""
        await self._run(QueueOutputWriter(_ListQueue(refuse_file_complete=True)))
        self.assertEqual(self._outcomes(), [("failed", None, ["queue"])])
        self.assertEqual(self._status().get("parsed_files", []), [])

    async def test_done_for_every_output_is_skipped(self):
        """Nothing is parsed again once every output has the dump."""
        await self._run(self._csv_and(_ListQueue()))
        queue = _ListQueue()
        await self._run(self._csv_and(queue))

        self.assertEqual(queue.rows(), [])
        self.assertEqual(len(self._status()["already_parsed"]), 1)

    async def test_entry_without_failed_outputs_counts_for_every_output(self):
        """Registry rows from before this change still skip the dump."""
        await self._run(self._csv_and(_ListQueue()))
        entry = self._status()["parsed_files"][0]
        entry.pop("failed_outputs", None)

        legacy = ParserStatus(JsonDataBase("legacy", base_path=self.status_dir))
        legacy.database.insert_document(legacy.PARSED_FILES, entry)
        sha = entry["content_sha256"]
        self.assertTrue(legacy.was_parsed(DUMP, sha, "csv"))
        self.assertTrue(legacy.was_parsed(DUMP, sha, "queue"))
        self.assertTrue(legacy.was_parsed(DUMP, sha))

    def test_two_outputs_of_one_kind_are_refused(self):
        """Two CSVs would share one record, so the fan-out refuses them."""
        with self.assertRaises(ValueError):
            MultiOutputWriter(
                [
                    CSVOutputWriter(self.output, "a"),
                    CSVOutputWriter(self.output, "b"),
                ]
            )


if __name__ == "__main__":
    unittest.main()
