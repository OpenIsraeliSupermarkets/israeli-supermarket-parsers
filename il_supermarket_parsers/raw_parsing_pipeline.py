import traceback
import xml.etree.ElementTree as ET
from typing import AsyncIterator, Dict, List, Optional, Tuple


from .parser_factory import ParserFactory
from .utils import Logger
from .utils.data_loaders import BaseDataLoader
from .utils.output_writers import BaseOutputWriter
from .utils.status import ParserStatus
from .utils.status.parser_status import dump_file_sha256
from .utils.loading_utils import DumpFile
from .utils.types import ExecutionLog, FileCompleteMessage
from .utils.extraction_verification import (
    ExtractionVerification,
    get_extraction_verification,
)
from .engines.base import BaseFileConverter


# Errors an output may raise while writing; they fail that output only.
_WRITE_ERRORS = (OSError, TypeError, ValueError, RuntimeError, KeyError)

# Errors parsing a dump may raise; they fail the dump.
_PARSE_ERRORS = _WRITE_ERRORS + (ET.ParseError,)


class RawParsingPipeline:
    """
    processing files with streaming async generators
    """

    def __init__(
        self,
        data_loader: BaseDataLoader,
        output_writer: BaseOutputWriter,
        parser_status: ParserStatus,
        extraction_verification: Optional[str] = None,
    ) -> None:
        """
        Initialize RawParsingPipeline

        Args:
            data_loader: DataLoader instance to load files
            output_writer: OutputWriter instance to write results
            parser_status: Tracks and persists per-file outcomes. Defaults to a
                           JsonDataBase-backed ParserStatus writing to "outputs/".
            extraction_verification: "off" or "full". Defaults to the
                           PARSER_VERIFY_EXTRACTION env var (unset = "off").
                           With "full" each file's rows are kept in memory and
                           checked against its XML after the file is parsed; a
                           mismatch marks the file failed (its rows are still
                           written).
        """
        self.data_loader = data_loader
        self.output_writer = output_writer
        self.parser_status = parser_status
        self.verify = (
            get_extraction_verification(extraction_verification)
            == ExtractionVerification.FULL
        )

    async def process(
        self,
        enabled_scraper: str,
        enabled_file_types: str,
        limit: Optional[int] = None,
    ) -> ExecutionLog:
        """start processing the files selected in the pipeline input with streaming"""
        parser_class: BaseFileConverter = ParserFactory.get(enabled_scraper)

        await self.output_writer.initialize()

        # A previous run may have stopped mid-dump: rows appended to the CSV
        # but the dump never recorded. Cut the CSV back to the size the status
        # records; that dump is not recorded as parsed, so it is parsed again.
        await self.output_writer.restore_output(
            self.parser_status.recorded_output_state()
        )

        # A header rewrite changes the CSV's size too, so it is recorded.
        self.output_writer.record_header_rewrites_with(
            self.parser_status.register_header_rewrite
        )

        Logger.info("Starting streaming file processing")

        files_to_process: List[str] = []
        execution_errors = 0
        self.parser_status.on_parsing_start(
            limit=limit,
            enabled_file_types=enabled_file_types,
            enabled_scraper=enabled_scraper,
            outputs=[writer.OUTPUT_NAME for writer in self.output_writer.writers],
            output_state=self.output_writer.output_state(),
        )

        async for file in self._dumps_in_order(
            limit, enabled_scraper, enabled_file_types
        ):
            Logger.debug(f"Processing file {file.file_name}")
            content_sha256 = dump_file_sha256(file)

            # 1. Skip a dump that every output already has.
            outputs = self._outputs_missing(file.file_name, content_sha256)
            if not outputs:
                Logger.info(f"File {file.file_name} was already parsed, skipping")
                self.parser_status.register_already_parsed_file(file, content_sha256)
                continue

            files_to_process.append(file)

            # 2. Skip an empty dump: it has no rows to write.
            if not file.is_expected_to_be_readable:
                Logger.debug(f"File {file.file_name} is empty, skipping")
                self.parser_status.register_skipped_file(file, content_sha256)
                continue

            self.parser_status.registered_file_to_process(file)

            # 3. Parse the dump once, sending every row to each output.
            parser: BaseFileConverter = parser_class()
            try:
                row_count, rows = await self._parse_into(parser, file, outputs)
            except _PARSE_ERRORS as error:
                Logger.error(f"Error processing file {file.file_name}: {error}")
                execution_errors += 1
                # Drop the rows buffered for this dump, so closing the writer
                # does not write a failed dump's partial rows.
                for writer in outputs:
                    await writer.initialize_new_file(file)
                self.parser_status.register_failed_file(
                    file, 0, error, traceback.format_exc()
                )
                continue

            # 4. Finish the write on each output. Only this step runs per
            #    output, and one output failing does not stop the others.
            successful, failed = await self._write_to(outputs, file, row_count)

            # 5. Check the rows against the XML (when verification is on).
            mismatch = self._verification_error(parser, file, rows)

            # 6. Record the dump once, now that its writes are done, with the
            #    CSV's state after them: the point a restart cuts back to.
            output_state = self.output_writer.output_state()
            if not successful:
                self.parser_status.register_failed_file(
                    file,
                    row_count,
                    RuntimeError("no output took the file"),
                    "write to outputs",
                    failed_outputs=failed,
                    output_state=output_state,
                )
            elif mismatch:
                self.parser_status.register_failed_file(
                    file,
                    row_count,
                    mismatch,
                    f"extraction verification ({type(mismatch).__name__})",
                    output_state=output_state,
                )
            else:
                self.parser_status.register_processed_file(
                    file,
                    row_count,
                    content_sha256,
                    successful_outputs=successful,
                    failed_outputs=failed,
                    output_state=output_state,
                )
            if failed or mismatch:
                execution_errors += 1

        self.parser_status.on_parsing_completed(
            enabled_scraper=enabled_scraper,
            enabled_file_types=enabled_file_types,
            had_errors=execution_errors > 0,
            output_path=self.output_writer.get_path(),
            total_files=len(files_to_process),
        )

    async def _dumps_in_order(
        self, limit: Optional[int], enabled_scraper: str, enabled_file_types: str
    ) -> AsyncIterator[DumpFile]:
        """The loader's dumps, with the one the previous run left unfinished
        first, so the CSV continues from the dump it was cut back to.

        When that dump is gone (deleted, or a queue lost it on the crash),
        record it as failed and go on with the others.
        """
        dumps = self.data_loader.load(
            limit=limit,
            enabled_scraper=[enabled_scraper],
            files_types=[enabled_file_types],
        )
        interrupted = self.parser_status.interrupted_dump()

        # No dump was left unfinished: the loader's order as is.
        if interrupted is None:
            async for dump in dumps:
                yield dump
            return

        # A queue doesn't keep its dumps: the interrupted one can't come back.
        if not self.data_loader.KEEPS_DUMPS:
            self.parser_status.register_interrupted_dump_missing(interrupted)
            async for dump in dumps:
                yield dump
            return

        # A folder is listed in full anyway; pull the interrupted dump forward.
        found = [dump async for dump in dumps]
        first = [d for d in found if d.file_name == interrupted.file_name]
        if not first:
            Logger.error(f"Interrupted dump {interrupted.file_name} is missing")
            self.parser_status.register_interrupted_dump_missing(interrupted)
        for dump in first + [d for d in found if d not in first]:
            yield dump

    def _outputs_missing(
        self, file_name: str, content_sha256: Optional[str]
    ) -> List[BaseOutputWriter]:
        """The outputs that do not have this dump yet.

        An output has the dump when the same name and content (#154) was
        recorded for it before. After one output's write failed, only that
        output is left.
        """
        return [
            writer
            for writer in self.output_writer.writers
            if not self.parser_status.was_parsed(
                file_name, content_sha256, writer.OUTPUT_NAME
            )
        ]

    async def _parse_into(
        self, parser: BaseFileConverter, file, outputs: List[BaseOutputWriter]
    ) -> Tuple[int, Optional[list]]:
        """Parse the dump once and send every row to each output.

        Returns the row count and, when verification is on, the rows kept for
        the check. A row an output refuses is logged and skipped, as before.
        """
        for writer in outputs:
            await writer.initialize_new_file(file)

        row_count = 0
        rows = [] if self.verify else None
        async for row in parser.read(file, run_validation=self.verify):
            row_count += 1
            if rows is not None:
                rows.append(row)
            for writer in outputs:
                try:
                    await writer.write_row(row)
                except _WRITE_ERRORS as error:
                    Logger.error(f"Error writing row to {writer.OUTPUT_NAME}: {error}")
        return row_count, rows

    @staticmethod
    async def _write_to(
        outputs: List[BaseOutputWriter], file, row_count: int
    ) -> Tuple[List[str], Dict[str, str]]:
        """Finish the dump on each output (the CSV appends its buffered rows).

        Returns the outputs that got it, and the error of each that did not.
        """
        successful: List[str] = []
        failed: Dict[str, str] = {}
        done = FileCompleteMessage(
            file_name=file.file_name, total_expected_records=row_count
        )
        for writer in outputs:
            try:
                await writer.write_file_complete(done)
                successful.append(writer.OUTPUT_NAME)
            except _WRITE_ERRORS as error:
                Logger.error(f"Error writing {file.file_name} to {writer.OUTPUT_NAME}")
                failed[writer.OUTPUT_NAME] = str(error)
        return successful, failed

    @staticmethod
    def _verification_error(
        parser: BaseFileConverter, file, rows: Optional[list]
    ) -> Optional[ValueError]:
        """The mismatch between the rows and the XML, if any (None when off)."""
        if rows is None:
            return None
        try:
            parser.verify_extraction(file, rows)
        except ValueError as error:
            Logger.error(
                f"Extraction verification failed for {file.file_name}: {error}"
            )
            return error
        return None

    def get_parser_status(self) -> ParserStatus:
        """Return the status tracker used by this pipeline."""
        return self.parser_status
