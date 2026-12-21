import os
import json
import asyncio
import csv
import glob
import sys
import tempfile
from typing import Any, Callable, List, Optional

import pandas as pd
import numpy as np
from .base_output_writer import BaseOutputWriter
from ..logger import Logger
from ..loading_utils import DumpFile
from ..types import FileCompleteMessage
from ..status.parser_status_contract import OutputState


def _allow_large_csv_fields() -> None:
    """Let :mod:`csv` read cells larger than its 128 KiB default.

    Promo rows carry their nested items/groups as a single JSON cell, which for
    a large promotion exceeds the default limit and makes ``csv.reader`` raise.
    ``sys.maxsize`` overflows the C long on some platforms, so step down until a
    value is accepted. The limit is only ever raised, never lowered, so readers
    running concurrently in other threads keep working.
    """
    limit = sys.maxsize
    while limit > 0:
        try:
            previous = csv.field_size_limit(limit)
        except OverflowError:
            limit //= 2
            continue
        if previous > limit:
            csv.field_size_limit(previous)
        return


class CSVOutputWriter(BaseOutputWriter):
    """
    CSV file output writer with column alignment and deduplication.

    If reduce_duplicates is True, repeated values are masked with
        CELL_TO_BE_SMOTED such that ffill() can restore the value.
    If reduce_duplicates is False, repeated values are preserved.

    The EMPTY_STRING is used to indicate a missing value in the original CSV.

    """

    OUTPUT_NAME = "csv"

    EMPTY_STRING = "''"
    CELL_TO_BE_SMOTED = np.nan
    # Legacy sibling name used by older column-rewrite implementations.
    _LEGACY_TEMP_SUFFIX = "_temp.csv"

    def __init__(
        self,
        output_folder: str,
        csv_file_name: str,
        reduce_duplicates: bool = True,
    ):
        self._initialized = False
        self._header_written = False
        self._existing_columns: List[str] = []
        self._reduce_duplicates = reduce_duplicates
        self._buffer: list[dict] = []
        # Records the CSV's size before a header rewrite takes effect (#163).
        self._record_header_rewrite: Optional[
            Callable[[List[str], OutputState], None]
        ] = None
        self.output_folder = output_folder
        self.csv_file_name = csv_file_name
        self.output_path = os.path.join(
            output_folder,
            csv_file_name + ".csv",
        )

    def _serialize_cell_for_csv(self, value: Any) -> Any:
        """
        Write nested structures as JSON so tests and downstream code can
        :func:`json.loads` cells after :func:`pandas.read_csv` and recover all keys
        (required by XML key validation for promo feeds with nested items/groups).
        """
        if isinstance(value, (dict, list)):
            return json.dumps(value, default=str, ensure_ascii=False)
        return value

    async def initialize_new_file(self, file: DumpFile) -> None:
        """Reset per-file row buffer."""
        self._buffer = []

    def _legacy_temp_path(self) -> str:
        """Path of the pre-fix sibling temp file (`*_temp.csv`)."""
        return self.output_path[: -len(".csv")] + self._LEGACY_TEMP_SUFFIX

    def _rewrite_temp_paths(self) -> List[str]:
        """Rewritten copies left by a run that stopped before replacing the CSV."""
        output_dir = os.path.dirname(self.output_path) or "."
        return glob.glob(
            os.path.join(
                output_dir, glob.escape(f".{self.csv_file_name}.") + "*.csv.tmp"
            )
        )

    def _cleanup_stale_temp_files(self) -> None:
        """Remove leftover rewrite temps from prior interrupted runs."""
        self._cleanup_stale_temp()
        for path in [self._legacy_temp_path()] + self._rewrite_temp_paths():
            if os.path.exists(path):
                try:
                    os.remove(path)
                    Logger.debug(f"Removed stale CSV rewrite temp {path}")
                except OSError as exc:
                    Logger.warning(f"Failed to remove stale temp {path}: {exc}")

    async def initialize(self) -> None:
        """Initialize the output writer"""
        if not self._initialized:
            await asyncio.to_thread(self._cleanup_stale_temp_files)
            if self.exists():
                self._existing_columns = await asyncio.to_thread(
                    self.get_existing_columns
                )
                # An empty or header-less CSV (e.g. left by a power cut) is
                # treated as new, so the next write puts the header back.
                self._header_written = bool(self._existing_columns)
                Logger.debug(
                    f"Initialized CSV writer, found existing columns: {self._existing_columns}"
                )
            else:
                Logger.debug(f"Initializing new CSV file {self.output_path}")
            self._initialized = True

    def exists(self) -> bool:
        """Check if CSV file exists"""
        return os.path.exists(self.output_path)

    def get_path(self) -> str:
        """Get the CSV file path"""
        return self.output_path

    def get_existing_columns(self) -> List[str]:
        """Get existing columns from CSV file"""
        if not self.exists():
            return []
        try:
            existing_df = pd.read_csv(self.output_path, nrows=0)
            return list(existing_df.columns)
        except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError, ValueError):
            return []

    async def write_row(self, row: dict) -> None:
        """Buffer a single row; flushed to disk on write_file_complete."""
        if not self._initialized:
            await self.initialize()
        self._buffer.append(row)

    async def write_file_complete(self, _message: "FileCompleteMessage") -> None:
        """Flush the buffered rows for one file to disk as a single DataFrame write."""
        if not self._buffer:
            return

        await asyncio.to_thread(self._flush_buffer)
        self._buffer = []

    def _flush_buffer(self) -> None:
        """Build, align, deduplicate, and append the buffered rows to the CSV."""
        # Preserve insertion-order column discovery across all rows in this file.
        all_cols = list(dict.fromkeys(k for row in self._buffer for k in row))

        # Fill missing keys with the schema-evolution sentinel (not NaN) so that
        # the sentinel is distinguishable from dedup-masked cells (NaN) downstream.
        # Also normalise genuinely-empty source values to the sentinel so that
        # callers can distinguish "column absent" from "dedup-masked" (NaN).
        def _norm(v: Any) -> Any:
            if v is None or v == "":
                return self.EMPTY_STRING
            if isinstance(v, float) and np.isnan(v):
                return self.EMPTY_STRING
            if type(v).__name__ in ("NAType", "NaTType"):
                return self.EMPTY_STRING
            if isinstance(v, (dict, list)):
                return json.dumps(v, default=str, ensure_ascii=False)
            # Convert to string early so dedup masking never promotes int → float.
            return str(v)

        normalized = [
            {col: _norm(row.get(col, self.EMPTY_STRING)) for col in all_cols}
            for row in self._buffer
        ]
        df = pd.DataFrame(normalized, columns=all_cols, dtype=str)

        if self._reduce_duplicates:
            # Mask repeated values but never mask the schema-evolution sentinel.
            sentinel_mask = df == self.EMPTY_STRING
            repeat_mask = df == df.shift()
            df = df.mask(repeat_mask & ~sentinel_mask)

        # Align with the schema already written to the output file.
        if not self._header_written:
            self._existing_columns = list(df.columns)
        else:
            # New columns in this file → add them (with sentinel) to the existing CSV.
            new_cols = [c for c in df.columns if c not in self._existing_columns]
            if new_cols:
                Logger.debug(
                    f"Appending missing columns {new_cols} to {self.output_path}"
                )
                self._append_columns_to_csv_sync(new_cols)
                self._existing_columns = self.get_existing_columns()

            # Columns in existing CSV missing from this file → fill with sentinel.
            for col in self._existing_columns:
                if col not in df.columns:
                    df[col] = self.EMPTY_STRING

        # Write in existing column order.
        df = df[self._existing_columns]

        file_exists = os.path.exists(self.output_path)
        mode = "a" if file_exists else "w"
        size_before = os.path.getsize(self.output_path) if file_exists else 0

        # Append this file's rows in one write. If the write fails (disk full),
        # take back whatever part of it landed, so no half block stays (#163).
        try:
            df.to_csv(
                self.output_path,
                index=False,
                mode=mode,
                header=not self._header_written,
                encoding="utf-8",
            )
        except Exception:
            Logger.error(
                f"Appending to {self.output_path} failed; "
                f"cutting it back to {size_before} bytes"
            )
            self._cut_to_size(size_before)
            raise
        if not self._header_written:
            self._header_written = True

    def output_state(self) -> OutputState:
        """This CSV's size right now (0 when it does not exist)."""
        if not os.path.exists(self.output_path):
            return OutputState(path=self.output_path, size=0)
        return OutputState(
            path=self.output_path, size=os.path.getsize(self.output_path)
        )

    def record_header_rewrites_with(
        self, record: Callable[[List[str], OutputState], None]
    ) -> None:
        self._record_header_rewrite = record

    async def restore_output(self, recorded: Optional[OutputState]) -> None:
        """Cut the CSV back to its latest recorded size."""
        # A record for another path (the output folder moved) says nothing
        # about this CSV.
        if recorded is not None and recorded.path != self.output_path:
            recorded = None
        await asyncio.to_thread(self._restore_sync, recorded)

    def _restore_sync(self, state: Optional[OutputState]) -> None:
        """Compare the CSV's size with the recorded one and cut off the rest.

        Only sizes are compared: the CSV is never read, however large.
        """
        # 1. No CSV: nothing to restore.
        if not os.path.exists(self.output_path):
            return
        size = os.path.getsize(self.output_path)

        # 2. No record for this CSV (written before #163): keep it as is.
        if state is None:
            Logger.warning(
                f"{self.output_path} has no recorded state; keeping it as is"
            )
            return

        # 3. Same size as recorded: complete, nothing to do (the usual case).
        if size == state.size:
            return

        # 4. Smaller than recorded: the run stopped after recording a header
        #    rewrite but before it replaced the CSV, or rows were removed
        #    outside the parser. Either way what is there is whole rows; keep it.
        if size < state.size:
            Logger.warning(
                f"{self.output_path} is {size} bytes, smaller than the recorded "
                f"{state.size}; keeping it as is"
            )
            return

        # 5. Larger: the bytes past the recorded size are a dump's rows that
        #    were never recorded. Every step that changes the CSV is recorded,
        #    so the recorded size is the end of a whole row: cut there.
        Logger.warning(
            f"{self.output_path} has rows no record covers "
            f"({size} bytes, recorded {state.size}); cutting it back"
        )
        self._cut_to_size(state.size)

    def _cut_to_size(self, size: int) -> None:
        """Truncate the CSV to ``size`` bytes; 0 removes it."""
        if size == 0:
            if os.path.exists(self.output_path):
                os.remove(self.output_path)
            self._header_written = False
            self._existing_columns = []
            return
        os.truncate(self.output_path, size)

    def _get_temp_path(self) -> str:
        """Return the sibling temp file path used during column rewrites."""
        return self.output_path.replace(".csv", "_temp.csv")

    def _cleanup_stale_temp(self) -> None:
        """Remove leftover temp file from a previous interrupted rewrite."""
        temp_path = self._get_temp_path()
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
                Logger.debug(f"Cleaned up stale temp file: {temp_path}")
            except OSError:
                pass

    def _append_columns_to_csv_sync(self, new_columns: List[str]) -> None:
        """Add new columns (filled with sentinel) to an existing CSV file.

        Writes to a same-directory temp file, then atomically replaces the
        original via :func:`os.replace`. Temp is always removed on failure so
        interrupted rewrites cannot leave durable ``*_temp.csv`` artifacts.
        """
        _allow_large_csv_fields()
        output_dir = os.path.dirname(self.output_path) or "."
        fd, temp_path = tempfile.mkstemp(
            prefix=f".{self.csv_file_name}.",
            suffix=".csv.tmp",
            dir=output_dir,
        )
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as outfile:
                with open(self.output_path, "r", encoding="utf-8") as infile:
                    reader = csv.reader(infile)
                    writer = csv.writer(outfile)
                    header = next(reader, None)
                    if header is None:
                        raise ValueError(f"{self.output_path} has no header row")
                    writer.writerow(header + new_columns)
                    for row in reader:
                        writer.writerow(row + [self.EMPTY_STRING] * len(new_columns))
            # Record the new size before it takes effect (see HeaderRewrite).
            if self._record_header_rewrite is not None:
                self._record_header_rewrite(
                    new_columns,
                    OutputState(path=self.output_path, size=os.path.getsize(temp_path)),
                )
            os.replace(temp_path, self.output_path)
            temp_path = ""  # ownership transferred; nothing left to clean
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    async def close(self) -> None:
        """Close the CSV file"""
        await self.write_file_complete(None)  # type: ignore[arg-type]
