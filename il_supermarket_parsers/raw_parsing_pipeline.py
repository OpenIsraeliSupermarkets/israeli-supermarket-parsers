import traceback
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple


from .parser_factory import ParserFactory
from .utils import Logger
from .utils.data_loaders import BaseDataLoader
from .utils.output_writers import BaseOutputWriter
from .utils.status import ParserStatus
from .utils.status.parser_status import dump_file_sha256
from .utils.types import ExecutionLog, FileCompleteMessage
from .utils.extraction_verification import (
    ExtractionVerification,
    get_extraction_verification,
)
from .engines.base import BaseFileConverter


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

        Logger.info("Starting streaming file processing")

        files_to_process: List[str] = []
        execution_errors = 0
        self.parser_status.on_parsing_start(
            limit=limit,
            enabled_file_types=enabled_file_types,
            enabled_scraper=enabled_scraper,
            outputs=[writer.OUTPUT_NAME for writer in self.output_writer.writers],
        )

        async for file in self.data_loader.load(
            limit=limit,
            enabled_scraper=[enabled_scraper],
            files_types=[enabled_file_types],
        ):
            Logger.debug(f"Processing file {file.file_name}")
            content_sha256 = dump_file_sha256(file)

            # 1. Which outputs still need this dump?
            outputs = self._outputs_missing(file.file_name, content_sha256)
            if not outputs:
                Logger.info(
                    f"File {file.file_name} was already parsed with the same "
                    "content, skipping"
                )
                self.parser_status.register_already_parsed_file(file, content_sha256)
                continue

            files_to_process.append(file)

            # 2. An empty dump has no rows to write.
            if not file.is_expected_to_be_readable:
                self.parser_status.register_skipped_file(file, content_sha256)
                Logger.debug(f"File {file.file_name} is empty, skipping")
                continue

            self.parser_status.registered_file_to_process(file)

            # 3. Parse the dump once, sending each row to every output that
            #    needs it.
            row_count = 0
            try:
                parser: BaseFileConverter = parser_class()
                row_count, verified_rows = await self._parse_into(parser, file, outputs)
            except (
                OSError,
                TypeError,
                ValueError,
                RuntimeError,
                KeyError,
                ET.ParseError,
            ) as error:
                Logger.error(f"Error processing file {file.file_name}: {error}")
                execution_errors += 1
                self.parser_status.register_failed_file(
                    file, row_count, error, traceback.format_exc()
                )
                continue

            # 4. Finish the write on each output. This is the only per-output
            #    step: one output failing does not stop the others.
            failed = await self._write_to(outputs, file, row_count)

            # 5. Record the dump once, after all the writes.
            successful = [w.OUTPUT_NAME for w in outputs if w.OUTPUT_NAME not in failed]
            if not self._record_result(
                parser,
                file,
                verified_rows,
                row_count,
                content_sha256,
                successful,
                failed,
            ):
                execution_errors += 1

        self.parser_status.on_parsing_completed(
            enabled_scraper=enabled_scraper,
            enabled_file_types=enabled_file_types,
            had_errors=execution_errors > 0,
            output_path=self.output_writer.get_path(),
            total_files=len(files_to_process),
        )

    def _outputs_missing(
        self, file_name: str, content_sha256: Optional[str]
    ) -> List[BaseOutputWriter]:
        """The outputs that do not have this dump yet.

        Same name and same content parsed into an output before (#154) means
        that output has its rows. After a write failed on one output, only
        that output is left.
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
        """Parse the dump once and send every row to each of ``outputs``.

        Returns the row count and, when verification is on, the rows kept for
        the check. A row an output fails to take is logged and skipped for
        that output, as before.
        """
        for writer in outputs:
            await writer.initialize_new_file(file)

        row_count = 0
        verified_rows = [] if self.verify else None
        async for row in parser.read(file, run_validation=self.verify):
            if verified_rows is not None:
                verified_rows.append(row)
            for writer in outputs:
                try:
                    await writer.write_row(row)
                except (
                    OSError,
                    TypeError,
                    ValueError,
                    RuntimeError,
                    KeyError,
                ) as error:
                    Logger.error(
                        f"Error writing row {row} to {writer.OUTPUT_NAME}: {error}"
                    )
            row_count += 1
        return row_count, verified_rows

    @staticmethod
    async def _write_to(
        outputs: List[BaseOutputWriter], file, row_count: int
    ) -> Dict[str, str]:
        """Finish the dump on each output (CSV: append the buffered rows).

        Returns the error of each output that did not get it.
        """
        failed: Dict[str, str] = {}
        for writer in outputs:
            try:
                await writer.write_file_complete(
                    FileCompleteMessage(
                        file_name=file.file_name,
                        total_expected_records=row_count,
                    )
                )
            except (OSError, TypeError, ValueError, RuntimeError, KeyError) as error:
                Logger.error(
                    f"Error writing {file.file_name} to {writer.OUTPUT_NAME}: {error}"
                )
                failed[writer.OUTPUT_NAME] = str(error)
        return failed

    def _record_result(  # pylint: disable=too-many-arguments
        self,
        parser: BaseFileConverter,
        file,
        verified_rows: Optional[list],
        row_count: int,
        content_sha256: Optional[str],
        successful: List[str],
        failed: Dict[str, str],
    ) -> bool:
        """Record the dump's one outcome, after its writes. False on failure.

        - no output got it: failed, with each output's error;
        - verification mismatch: failed (the rows stay, as before);
        - otherwise: processed, listing the outputs that got it and those that
          did not (they get it next run).
        """
        if not successful:
            self.parser_status.register_failed_file(
                file,
                row_count,
                RuntimeError(f"no output took the file: {failed}"),
                "write to outputs",
                failed_outputs=failed,
            )
            return False

        if verified_rows is not None:
            try:
                parser.verify_extraction(file, verified_rows)
            except ValueError as error:
                Logger.error(
                    f"Extraction verification failed for {file.file_name}: {error}"
                )
                self.parser_status.register_failed_file(
                    file,
                    row_count,
                    error,
                    f"extraction verification ({type(error).__name__})",
                )
                return False

        self.parser_status.register_processed_file(
            file,
            row_count,
            content_sha256,
            successful_outputs=successful,
            failed_outputs=failed,
        )
        Logger.debug(
            f"Successfully processed file {file.file_name} with {row_count} rows"
        )
        return not failed

    def get_parser_status(self) -> ParserStatus:
        """Return the status tracker used by this pipeline."""
        return self.parser_status
