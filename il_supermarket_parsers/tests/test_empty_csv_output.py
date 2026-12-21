"""An empty output CSV, as a power cut can leave one, must not hang the parser.

A power cut while a CSV was being written left it at 0 bytes. The writer took
any existing CSV as already having a header, so the next write tried to add
columns to it, read the header with ``next()`` inside ``asyncio.to_thread``,
and got ``StopIteration``. On Python 3.11 asyncio cannot pass that on, so the
job waited forever.
"""

import asyncio
import os
import tempfile
import unittest

import pandas as pd

from il_supermarket_parsers.utils.output_writers.csv_output_writer import (
    CSVOutputWriter,
)


class TestEmptyCsvOutput(unittest.IsolatedAsyncioTestCase):
    """The writer treats an empty CSV as new and writes the header again."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.writer = CSVOutputWriter(self.folder, "price_full_file_netiv_hased")
        # What the power cut left behind: the file exists, with no bytes.
        with open(self.writer.get_path(), "w", encoding="utf-8"):
            pass

    async def test_rows_are_written_with_a_header(self):
        """Writing to an empty CSV finishes and leaves header plus rows."""
        await asyncio.wait_for(self.writer.initialize(), timeout=10)
        await self.writer.write_row({"itemcode": "1001", "itemprice": "6.90"})
        await self.writer.write_row({"itemcode": "1002", "itemprice": "5.50"})
        await asyncio.wait_for(self.writer.write_file_complete(None), timeout=10)

        df = pd.read_csv(self.writer.get_path(), dtype=str)
        self.assertEqual(list(df.columns), ["itemcode", "itemprice"])
        self.assertEqual(list(df["itemcode"]), ["1001", "1002"])

    def test_adding_columns_to_empty_csv_raises_clearly(self):
        """Adding columns to a header-less CSV fails with a clear error."""
        with self.assertRaises(ValueError):
            self.writer._append_columns_to_csv_sync(  # pylint: disable=protected-access
                ["itemname"]
            )
        # The failed rewrite leaves no temp file behind.
        leftovers = [f for f in os.listdir(self.folder) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
