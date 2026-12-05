"""A stop at any point of a dump's write leaves a correct CSV next run (#163).

The parser records a file only after its rows are in the CSV, together with
the CSV's state. Each test stops a run at one point (``Killed``, a
SystemExit the pipeline does not catch, stands in for SIGTERM/SIGKILL), runs
again over the same dumps, and checks the CSV equals one clean run's: every
file's rows exactly once.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
from il_supermarket_scarper.utils import DumpFolderNames
from il_supermarket_scarper.utils.databases import JsonDataBase

from il_supermarket_parsers.raw_parsing_pipeline import RawParsingPipeline
from il_supermarket_parsers.utils.data_loaders.data_loader import DataLoader
from il_supermarket_parsers.utils.output_writers.csv_output_writer import (
    CSVOutputWriter,
)
from il_supermarket_parsers.utils.status.parser_status import ParserStatus

SCRAPER = "SHUFERSAL"
STORE_FOLDER = DumpFolderNames.SHUFERSAL.value
FILE_TYPE = "PRICE_FULL_FILE"
CSV_NAME = "price_full_file_shufersal.csv"
FIRST_FILE = "PriceFull7290027600007-001-20250101.xml"
# A later date than the first, so the loader (sorted by date) reads it second.
SECOND_FILE = "PriceFull7290027600007-002-20250102.xml"


def _pricefull_xml(extra_tag: str = "") -> str:
    """A two-item PriceFull dump; ``extra_tag`` adds a column to every item."""
    items = "".join(
        f"""
    <Item>
      <ItemCode>{code}</ItemCode>
      <ItemType>0</ItemType>
      <ItemName>{name}</ItemName>
      <ItemPrice>{price}</ItemPrice>{extra_tag}
    </Item>"""
        for code, name, price in (
            ("1001", 'Milk "3%", 1L', "6.90"),
            ("1002", "Bread\nwhole wheat", "5.50"),
        )
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<Root>
  <ChainId>7290027600007</ChainId>
  <SubChainId>1</SubChainId>
  <StoreId>001</StoreId>
  <BikoretNo>0</BikoretNo>
  <Items>{items}
  </Items>
</Root>
"""


# The second dump has a column the first lacks, so writing it rewrites the
# CSV header first (the breakpoint before the append).
DUMPS = {
    FIRST_FILE: _pricefull_xml(),
    SECOND_FILE: _pricefull_xml("\n      <ManufactureCountry>IL</ManufactureCountry>"),
}

REAL_TO_CSV = pd.DataFrame.to_csv
REAL_APPEND_COLUMNS = (
    CSVOutputWriter._append_columns_to_csv_sync  # pylint: disable=protected-access
)
REAL_REGISTER_PROCESSED = ParserStatus.register_processed_file
REAL_REGISTER_HEADER_REWRITE = ParserStatus.register_header_rewrite


class Killed(SystemExit):
    """Stands in for SIGTERM / SIGKILL: not caught by the pipeline."""


def _half_written_to_csv(error):
    """A DataFrame.to_csv that writes half its text, then raises ``error``."""

    def to_csv(df, path, **kwargs):
        text = REAL_TO_CSV(df, None, **{k: v for k, v in kwargs.items() if k != "mode"})
        with open(path, kwargs.get("mode", "w"), encoding="utf-8") as handle:
            handle.write(text[: len(text) // 2])
        raise error

    return to_csv


class TestCrashSafeOutput(unittest.IsolatedAsyncioTestCase):
    """Stop a run at each breakpoint of a file's write, then run again."""

    maxDiff = None

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp()

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp)

    # -- helpers -----------------------------------------------------------

    def _workspace(self, name: str) -> dict:
        """A dumps/outputs/status layout holding both dumps."""
        base = os.path.join(self._tmp, name)
        paths = {
            "root": os.path.join(base, "dumps"),
            "output": os.path.join(base, "outputs"),
            "status": os.path.join(base, "status"),
        }
        store = os.path.join(paths["root"], STORE_FOLDER)
        for folder in (store, paths["output"], paths["status"]):
            os.makedirs(folder)
        for dump, content in DUMPS.items():
            with open(os.path.join(store, dump), "w", encoding="utf-8") as handle:
                handle.write(content)
        return paths

    @staticmethod
    async def _run(paths: dict) -> ParserStatus:
        """One parsing run, wired as the task wires it."""
        pipeline = RawParsingPipeline(
            data_loader=DataLoader(paths["root"]),
            output_writer=CSVOutputWriter(
                output_folder=paths["output"],
                csv_file_name=CSV_NAME[: -len(".csv")],
            ),
            parser_status=ParserStatus(
                JsonDataBase(
                    f"{SCRAPER}_{FILE_TYPE}".lower(), base_path=paths["status"]
                )
            ),
        )
        await pipeline.process(enabled_scraper=SCRAPER, enabled_file_types=FILE_TYPE)
        return pipeline.get_parser_status()

    @staticmethod
    def _csv(paths: dict) -> str:
        """The CSV text, with this workspace's dump folder (a column) made neutral."""
        csv_path = os.path.join(paths["output"], CSV_NAME)
        if not os.path.exists(csv_path):
            return ""
        with open(csv_path, encoding="utf-8") as handle:
            return handle.read().replace(paths["root"], "<dumps>")

    @staticmethod
    def _parsed(paths: dict) -> list:
        """File names in the parsed-files registry, in order."""
        name = f"{SCRAPER}_{FILE_TYPE}".lower() + ".json"
        with open(os.path.join(paths["status"], name), encoding="utf-8") as handle:
            return [doc["file_name"] for doc in json.load(handle)["parsed_files"]]

    async def _clean_csv(self) -> str:
        """The CSV of one uninterrupted run over both dumps."""
        clean = self._workspace("clean")
        await self._run(clean)
        return self._csv(clean)

    async def _stop_then_rerun(self, stop_patch) -> dict:
        """Run until ``stop_patch`` stops it, run again, return the workspace."""
        paths = self._workspace("stopped")
        with stop_patch, self.assertRaises(Killed):
            await self._run(paths)
        await self._run(paths)
        return paths

    def _on_nth_call(self, real, n: int, before: bool):
        """Wrap ``real`` to raise Killed on its n-th call, before or after it."""
        calls = {"count": 0}

        def wrapper(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == n and before:
                raise Killed()
            result = real(*args, **kwargs)
            if calls["count"] == n:
                raise Killed()
            return result

        return wrapper

    # -- breakpoints -------------------------------------------------------

    async def test_stop_while_parsing(self):
        """Rows only in memory: nothing on disk, the file is parsed next run."""
        paths = await self._stop_then_rerun(
            patch.object(
                CSVOutputWriter,
                "write_file_complete",
                self._on_nth_call(CSVOutputWriter.write_file_complete, 2, before=True),
            )
        )
        self.assertEqual(self._csv(paths), await self._clean_csv())

    async def test_stop_before_header_rewrite_is_recorded(self):
        """Rewritten copy on disk, not recorded: the CSV is untouched, the
        copy is removed next run."""
        paths = await self._stop_then_rerun(
            patch.object(
                ParserStatus,
                "register_header_rewrite",
                self._on_nth_call(REAL_REGISTER_HEADER_REWRITE, 1, before=True),
            )
        )
        self.assertEqual(self._csv(paths), await self._clean_csv())
        self.assertEqual(os.listdir(paths["output"]), [CSV_NAME])

    async def test_stop_after_header_rewrite_is_recorded(self):
        """Rewrite recorded but the copy not yet in place: the CSV is smaller
        than recorded, kept as is, and the header is rewritten again."""
        paths = await self._stop_then_rerun(
            patch.object(
                ParserStatus,
                "register_header_rewrite",
                self._on_nth_call(REAL_REGISTER_HEADER_REWRITE, 1, before=False),
            )
        )
        self.assertEqual(self._csv(paths), await self._clean_csv())
        self.assertEqual(os.listdir(paths["output"]), [CSV_NAME])

    async def test_stop_after_header_rewrite(self):
        """New column written to the header, rows not yet appended."""
        paths = await self._stop_then_rerun(
            patch.object(
                CSVOutputWriter,
                "_append_columns_to_csv_sync",
                self._on_nth_call(REAL_APPEND_COLUMNS, 1, before=False),
            )
        )
        self.assertEqual(self._csv(paths), await self._clean_csv())

    async def test_stop_mid_append_leaves_half_a_row(self):
        """Half the second file's text in the CSV: cut off, parsed again."""
        paths = self._workspace("stopped")
        await self._run_first_file_only(paths)
        with patch.object(pd.DataFrame, "to_csv", _half_written_to_csv(Killed())):
            with self.assertRaises(Killed):
                await self._run(paths)
        await self._run(paths)
        self.assertEqual(self._csv(paths), await self._clean_csv())

    async def test_stop_after_append_before_record(self):
        """Second file's rows complete but unrecorded: cut off, parsed again."""
        paths = await self._stop_then_rerun(
            patch.object(
                ParserStatus,
                "register_processed_file",
                self._on_nth_call(REAL_REGISTER_PROCESSED, 2, before=True),
            )
        )
        self.assertEqual(self._csv(paths), await self._clean_csv())
        self.assertCountEqual(self._parsed(paths), [FIRST_FILE, SECOND_FILE])

    async def test_stop_after_first_append_of_new_csv(self):
        """The CSV's first block, unrecorded: the CSV is removed and rebuilt."""
        paths = await self._stop_then_rerun(
            patch.object(
                ParserStatus,
                "register_processed_file",
                self._on_nth_call(REAL_REGISTER_PROCESSED, 1, before=True),
            )
        )
        self.assertEqual(self._csv(paths), await self._clean_csv())
        self.assertCountEqual(self._parsed(paths), [FIRST_FILE, SECOND_FILE])

    # -- resuming from the interrupted dump ----------------------------------

    def _stop_first_dump_before_record(self):
        """A patch that stops the run after the first dump's append."""
        return patch.object(
            ParserStatus,
            "register_processed_file",
            self._on_nth_call(REAL_REGISTER_PROCESSED, 1, before=True),
        )

    async def test_interrupted_dump_goes_first(self):
        """The next run starts with the dump that was cut off, before an older one."""
        paths = self._workspace("stopped")
        with self._stop_first_dump_before_record(), self.assertRaises(Killed):
            await self._run(paths)

        # A dump dated before every other one arrives between the runs.
        older = "PriceFull7290027600007-003-20241231.xml"
        store = os.path.join(paths["root"], STORE_FOLDER)
        with open(os.path.join(store, older), "w", encoding="utf-8") as handle:
            handle.write(_pricefull_xml())

        await self._run(paths)
        self.assertEqual(self._parsed(paths), [FIRST_FILE, older, SECOND_FILE])

    async def test_missing_interrupted_dump_is_failed_and_the_rest_continue(self):
        """The cut-off dump was deleted: recorded failed, the others are parsed."""
        paths = self._workspace("stopped")
        with self._stop_first_dump_before_record(), self.assertRaises(Killed):
            await self._run(paths)
        os.remove(os.path.join(paths["root"], STORE_FOLDER, FIRST_FILE))

        status = await self._run(paths)

        failed = [
            event
            for event in status.database.list_documents("events")
            if event["status"] == "failed"
        ]
        self.assertEqual([event["file_name"] for event in failed], [FIRST_FILE])
        self.assertIn("missing", failed[0]["error"])
        self.assertEqual(self._parsed(paths), [SECOND_FILE])
        self.assertNotIn(FIRST_FILE, self._csv(paths))
        self.assertIsNone(status.interrupted_dump())

    def test_skipped_dump_is_not_interrupted(self):
        """A skipped (empty) dump has no "registered" event, and is not taken
        for an interrupted one."""
        status = ParserStatus(JsonDataBase("skipped", base_path=self._tmp))
        status.database.insert_document(
            "events",
            {
                "status": "skipped",
                "system_timestamp": "2026-01-01 00:00:00",
                "file_name": FIRST_FILE,
                "store_folder": STORE_FOLDER,
                "file_type": FILE_TYPE,
                "task_id": "t",
            },
        )
        self.assertIsNone(status.interrupted_dump())

    async def test_failed_append_is_cut_back_at_once(self):
        """Disk full mid-append: cut back in the same run, file recorded failed."""
        paths = self._workspace("stopped")
        await self._run_first_file_only(paths)
        with patch.object(
            pd.DataFrame, "to_csv", _half_written_to_csv(OSError(28, "No space"))
        ):
            status = await self._run(paths)
        # Only the first file's rows (the new column's header rewrite stays).
        rows = pd.read_csv(os.path.join(paths["output"], CSV_NAME))
        self.assertEqual(len(rows), 2)
        self.assertNotIn(SECOND_FILE, self._csv(paths))
        failed = [log for log in status.get_file_logs() if log.succusfull is False]
        self.assertEqual(len(failed), 1)

        await self._run(paths)
        self.assertEqual(self._csv(paths), await self._clean_csv())

    async def test_cut_back_never_reads_the_csv(self):
        """A CSV however large is cut back by its size alone, never opened."""
        paths = self._workspace("stopped")
        await self._run_first_file_only(paths)
        csv_path = os.path.join(paths["output"], CSV_NAME)
        with open(csv_path, encoding="utf-8") as handle:
            first_file_only = handle.read()
        with patch.object(
            ParserStatus,
            "register_processed_file",
            self._on_nth_call(REAL_REGISTER_PROCESSED, 1, before=True),
        ), self.assertRaises(Killed):
            await self._run(paths)

        recorded = ParserStatus(
            JsonDataBase(f"{SCRAPER}_{FILE_TYPE}".lower(), base_path=paths["status"])
        ).recorded_output_state()
        writer = CSVOutputWriter(paths["output"], CSV_NAME[: -len(".csv")])
        with patch("builtins.open", side_effect=AssertionError("opened the CSV")):
            await writer.restore_output(recorded)

        # Back to the first file's rows, under the header the second one widened.
        with open(csv_path, encoding="utf-8") as handle:
            restored = handle.read()
        self.assertEqual(os.path.getsize(csv_path), recorded.size)
        self.assertNotEqual(restored, first_file_only)
        self.assertNotIn(SECOND_FILE, restored)
        self.assertTrue(restored.endswith("\n"))

    async def test_csv_without_recorded_state_is_kept(self):
        """A CSV written before #163 (no state recorded) is left as is."""
        paths = self._workspace("stopped")
        csv_path = os.path.join(paths["output"], CSV_NAME)
        with open(csv_path, "w", encoding="utf-8") as handle:
            handle.write("a,b\n1,2\n")
        writer = CSVOutputWriter(paths["output"], CSV_NAME[: -len(".csv")])
        await writer.initialize()
        await writer.restore_output(None)
        with open(csv_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "a,b\n1,2\n")
        self.assertEqual(writer.output_state().size, len("a,b\n1,2\n"))

    # -- helpers for tests that start from one parsed file -----------------

    async def _run_first_file_only(self, paths: dict) -> None:
        """Parse only the first dump (the second is moved away meanwhile)."""
        store = os.path.join(paths["root"], STORE_FOLDER)
        aside = os.path.join(self._tmp, "aside")
        os.makedirs(aside, exist_ok=True)
        shutil.move(os.path.join(store, SECOND_FILE), aside)
        await self._run(paths)
        shutil.move(os.path.join(aside, SECOND_FILE), store)


if __name__ == "__main__":
    unittest.main()
