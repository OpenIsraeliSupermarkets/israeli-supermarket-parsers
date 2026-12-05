"""Parser execution status tracker.

Mirrors the ScraperStatus pattern from il_supermarket_scarper:
  - ParserStatus        ↔  ScraperStatus
  - create_parser_status ↔  create_status_database_for_scraper

Reuses the JsonDataBase / MongoDataBase backends from the scraper package
so that both systems write structured, collection-based JSON files with
the same on-disk format.
"""

import hashlib
import os
import uuid
from datetime import datetime
from typing import Dict, List, Optional, Set

from il_supermarket_scarper.utils.databases.base import AbstractDataBase

from ..loading_utils import DumpFile
from ..logger import Logger
from ..types import FileExecutionLog
from .parser_status_contract import (
    AlreadyParsedFile,
    CompletedParsingStatus,
    FailedFileStatus,
    HeaderRewrite,
    OutputState,
    ParsedFile,
    ProcessedFileStatus,
    SkippedFileStatus,
    StartedParsingStatus,
    RegisteredFileToProcessStatus,
)


# Each status document's contract model, by its "status" field.
_MODEL_BY_STATUS = {
    "started": StartedParsingStatus,
    "completed": CompletedParsingStatus,
    "registered": RegisteredFileToProcessStatus,
    "skipped": SkippedFileStatus,
    "processed": ProcessedFileStatus,
    "failed": FailedFileStatus,
}


def _now() -> datetime:
    return datetime.now()


def dump_file_sha256(dump_file: DumpFile) -> Optional[str]:
    """SHA-256 of the dump's bytes, or None when the file is not there (#154).

    Queue-based dumps hash their in-memory content; folder dumps are read in
    1 MiB chunks so a large file is never held in memory.
    """
    digest = hashlib.sha256()
    if dump_file.is_queue_based:
        digest.update(dump_file.file_content)
        return digest.hexdigest()
    if not os.path.exists(dump_file.get_full_path):
        return None
    with open(dump_file.get_full_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ParserStatus:
    """Abstracts the database interface for parser execution status.

    Analogous to ScraperStatus in il_supermarket_scarper.

    Each parsing run (one store × one file-type combination) should use
    its own ParserStatus instance backed by a dedicated database.

    Event lifecycle:
        on_parsing_start()
        → register_skipped_file()   (0..n times)
        → register_processed_file() (0..n times)
        → register_failed_file()    (0..n times)
        on_parsing_completed()
    """

    STARTED = "started"
    PROCESSED = "processed"
    SKIPPED = "skipped"
    FAILED = "failed"
    COMPLETED = "completed"
    PARSED_FILES = "parsed_files"
    HEADER_REWRITES = "header_rewrites"
    ALREADY_PARSED = "already_parsed"

    def __init__(self, status_database: AbstractDataBase) -> None:
        self.database = status_database
        self._file_logs: List[FileExecutionLog] = []
        self.task_id: uuid.UUID = str(uuid.uuid4())
        # file name -> its parsed-file registry rows. Read once, then kept up
        # to date in memory.
        self._parsed_files: Optional[Dict[str, List[ParsedFile]]] = None

    def _dumpfile_to_event_fields(self, dump_file: DumpFile) -> dict:
        """Minimal fields shared by all per-file contract events."""
        return {
            "file_name": dump_file.file_name,
            "store_folder": dump_file.store_folder,
            "file_type": (
                dump_file.detected_filetype.name
                if hasattr(dump_file.detected_filetype, "name")
                else str(dump_file.detected_filetype)
            ),
        }

    def _dumpfile_to_execution_log_fields(self, dump_file: DumpFile) -> dict:
        """Fields needed to build a FileExecutionLog (in-memory return value)."""
        file_size = 0
        if dump_file.is_queue_based:
            file_size = len(dump_file.file_content) if dump_file.file_content else 0
        else:
            file_path = dump_file.get_full_path
            if os.path.exists(file_path):
                file_size = os.path.getsize(file_path)

        return {
            "store_folder": dump_file.store_folder,
            "file_name": dump_file.file_name,
            "prefix_file_name": dump_file.prefix_file_name,
            "extracted_store_number": dump_file.extracted_store_number,
            "extracted_chain_id": dump_file.extracted_chain_id,
            "extracted_date": (
                dump_file.extracted_date.isoformat()
                if isinstance(dump_file.extracted_date, datetime)
                else str(dump_file.extracted_date)
            ),
            "detected_filetype": (
                dump_file.detected_filetype.name
                if hasattr(dump_file.detected_filetype, "name")
                else str(dump_file.detected_filetype)
            ),
            "size": str(file_size),
            "is_expected_to_have_records": dump_file.is_expected_to_have_records,
        }

    def _record_parsed_file(
        self,
        dump_file: DumpFile,
        row_count: Optional[int],
        content_sha256: Optional[str],
        failed_outputs: Optional[List[str]] = None,
        output_state: Optional[OutputState] = None,
    ) -> None:
        """Append the file to the durable parsed-file registry."""
        row = ParsedFile(
            system_timestamp=_now(),
            row_count=row_count,
            content_sha256=content_sha256,
            task_id=self.task_id,
            failed_outputs=failed_outputs,
            output_state=output_state,
            **self._dumpfile_to_event_fields(dump_file),
        )
        self.database.insert_document(self.PARSED_FILES, row.dict())
        self._registry().setdefault(row.file_name, []).append(row)

    # -- already-parsed check (#154) ---------------------------------------

    def _registry(self) -> Dict[str, List[ParsedFile]]:
        """The parsed-file registry by file name, read from the database once."""
        if self._parsed_files is None:
            self._parsed_files = {}
            for doc in self.database.list_documents(self.PARSED_FILES):
                row = ParsedFile(**doc)
                self._parsed_files.setdefault(row.file_name, []).append(row)
        return self._parsed_files

    def was_parsed(
        self,
        file_name: str,
        content_sha256: Optional[str],
        output: Optional[str] = None,
    ) -> bool:
        """True when this dump, same name and same content, was parsed before.

        With ``output``, registry rows where that output's write failed do not
        count.

        - Name never parsed: False.
        - Name parsed before hashes were recorded: True (we can't tell, and
          parsing it again would duplicate its rows).
        - Otherwise: True only for a hash seen before. The scraper downloads a
          file again under the same name when its content changed, and that
          new content must be parsed.
        - No hash (the file is missing): False, so the normal path handles it.
        """
        rows = self._registry().get(file_name)
        if not rows or content_sha256 is None:
            return False
        hashes = {
            row.content_sha256
            for row in rows
            if output not in (row.failed_outputs or [])
        }
        return None in hashes or content_sha256 in hashes

    def register_already_parsed_file(
        self, dump_file: DumpFile, content_sha256: str
    ) -> None:
        """Record a dump left out because it was parsed before."""
        row = AlreadyParsedFile(
            system_timestamp=_now(),
            content_sha256=content_sha256,
            task_id=self.task_id,
            **self._dumpfile_to_event_fields(dump_file),
        )
        self.database.insert_document(self.ALREADY_PARSED, row.dict())

    def parsed_file_names(self) -> Set[str]:
        """Return every file name recorded in the parsed-file registry."""
        return {
            doc["file_name"]
            for doc in self.database.list_documents(self.PARSED_FILES)
            if doc.get("file_name")
        }

    # -- output state (#163) ------------------------------------------------

    def _load(self, collection: str) -> list:
        """A status collection's documents, each loaded into its contract model:
        by its "status" field, or by the collection for one without it."""
        model_without_status = {
            self.PARSED_FILES: ParsedFile,
            self.HEADER_REWRITES: HeaderRewrite,
        }
        return [
            (
                _MODEL_BY_STATUS[doc["status"]](**doc)
                if "status" in doc
                else model_without_status[collection](**doc)
            )
            for doc in self.database.list_documents(collection)
        ]

    def recorded_output_state(self) -> Optional[OutputState]:
        """The latest recorded state of the job's CSV, or None if there is none.

        Every record is written only after its step is done (the CSV found at
        start, a dump's rows appended, a failed check that kept its rows), or
        just before a header rewrite takes effect. So the latest one says how
        far the CSV is known to be complete. Collections are listed in step
        order, so a timestamp tie goes to the later step.
        """
        records = [
            record
            for collection in (
                "global_status",
                self.HEADER_REWRITES,
                "events",
                self.PARSED_FILES,
            )
            for record in self._load(collection)
            if getattr(record, "output_state", None)
        ]
        if not records:
            return None
        latest = sorted(records, key=lambda record: record.system_timestamp)[-1]
        return latest.output_state

    def register_header_rewrite(
        self, new_columns: List[str], output_state: OutputState
    ) -> None:
        """Record the CSV's size once its header is rewritten for new columns.

        Called with the rewritten copy's size, before it replaces the CSV.
        """
        record = HeaderRewrite(
            system_timestamp=_now(),
            new_columns=new_columns,
            output_state=output_state,
            task_id=self.task_id,
        )
        self.database.insert_document(self.HEADER_REWRITES, record.dict())

    def interrupted_dump(self) -> Optional[RegisteredFileToProcessStatus]:
        """The dump a previous run started but never finished, or None.

        Each dump gets "registered" before it is parsed and a result
        ("processed" or "failed") after its write, one dump at a time. So the
        last "registered" with no result after it is the interrupted dump.
        """
        interrupted = None
        for event in self._load("events"):
            if isinstance(event, RegisteredFileToProcessStatus):
                interrupted = event
            elif interrupted and event.file_name == interrupted.file_name:
                interrupted = None
        return interrupted

    def register_interrupted_dump_missing(
        self, interrupted: RegisteredFileToProcessStatus
    ) -> None:
        """Record that the interrupted dump is gone, so it can't be finished."""
        event = FailedFileStatus(
            system_timestamp=_now(),
            file_name=interrupted.file_name,
            store_folder=interrupted.store_folder,
            file_type=interrupted.file_type,
            error="the interrupted dump is missing, so its rows can't be written",
            trace="resume interrupted dump",
            task_id=self.task_id,
        )
        self.database.insert_document("events", event.dict())

    def on_parsing_start(
        self,
        limit: Optional[int],
        enabled_file_types: Optional[List[str]],
        enabled_scraper: Optional[str],
        outputs: Optional[List[str]] = None,
        output_state: Optional[OutputState] = None,
    ) -> None:
        """Record that a parsing run has started: its outputs, and the CSV as
        found after any cut-back."""
        event = StartedParsingStatus(
            system_timestamp=_now(),
            limit=limit,
            scraper=enabled_scraper,
            files_types=enabled_file_types,
            task_id=self.task_id,
            outputs=outputs,
            output_state=output_state,
        )
        self.database.insert_document("global_status", event.dict())

    def register_skipped_file(
        self, dump_file: DumpFile, content_sha256: Optional[str] = None
    ) -> None:
        """Record that a file was skipped because it is not readable."""
        event = SkippedFileStatus(
            system_timestamp=_now(),
            task_id=self.task_id,
            **self._dumpfile_to_event_fields(dump_file),
        )
        self.database.insert_document("events", event.dict())
        self._record_parsed_file(dump_file, None, content_sha256)

        fields = self._dumpfile_to_execution_log_fields(dump_file)
        fields.update({"loaded": False, "succusfull": None})
        self._file_logs.append(FileExecutionLog(**fields))

    def registered_file_to_process(self, dump_file: DumpFile) -> None:
        """Record that a file was registered to be processed."""
        event = RegisteredFileToProcessStatus(
            system_timestamp=_now(),
            task_id=self.task_id,
            **self._dumpfile_to_event_fields(dump_file),
        )
        self.database.insert_document("events", event.dict())

    def register_processed_file(
        self,
        dump_file: DumpFile,
        row_count: int,
        content_sha256: Optional[str] = None,
        successful_outputs: Optional[List[str]] = None,
        failed_outputs: Optional[Dict[str, str]] = None,
        output_state: Optional[OutputState] = None,
    ) -> None:
        """Record that a file was parsed and written to its outputs.

        Call it after the writes. ``failed_outputs`` names the outputs whose
        write failed; they get it next run. ``output_state`` is the CSV right
        after the write (#163).
        """
        event = ProcessedFileStatus(
            system_timestamp=_now(),
            row_count=row_count,
            task_id=self.task_id,
            successful_outputs=successful_outputs,
            failed_outputs=failed_outputs,
            output_state=output_state,
            **self._dumpfile_to_event_fields(dump_file),
        )
        self.database.insert_document("events", event.dict())
        self._record_parsed_file(
            dump_file,
            row_count,
            content_sha256,
            list(failed_outputs or {}),
            output_state,
        )

        fields = self._dumpfile_to_execution_log_fields(dump_file)
        fields.update(
            {"loaded": True, "succusfull": True, "detected_num_rows": row_count}
        )
        self._file_logs.append(FileExecutionLog(**fields))

    def register_failed_file(
        self,
        dump_file: DumpFile,
        row_count: int,
        error: Exception,
        trace: str,
        failed_outputs: Optional[Dict[str, str]] = None,
        output_state: Optional[OutputState] = None,
    ) -> None:
        """Record that a file failed (parse, check, or every output's write).

        ``output_state`` is the CSV after the failed step: unchanged when
        nothing was written, or with the rows a failed check kept (#163).
        """
        event = FailedFileStatus(
            system_timestamp=_now(),
            row_count=row_count,
            error=str(error),
            trace=trace,
            task_id=self.task_id,
            failed_outputs=failed_outputs,
            output_state=output_state,
            **self._dumpfile_to_event_fields(dump_file),
        )
        self.database.insert_document("events", event.dict())

        fields = self._dumpfile_to_execution_log_fields(dump_file)
        fields.update(
            {
                "loaded": True,
                "succusfull": False,
                "detected_num_rows": row_count,
                "error": str(error),
                "trace": trace,
            }
        )
        self._file_logs.append(FileExecutionLog(**fields))

    def on_parsing_completed(
        self,
        enabled_scraper: str,
        enabled_file_types: str,
        had_errors: bool,
        output_path: str,
        total_files: int,
    ) -> None:
        """Record that the parsing run has finished."""
        event = CompletedParsingStatus(
            system_timestamp=_now(),
            store_name=enabled_scraper,
            files_types=enabled_file_types,
            had_errors=had_errors,
            output_path=output_path,
            total_files=total_files,
            task_id=self.task_id,
        )
        self.database.insert_document("global_status", event.dict())
        Logger.info(
            "Parser status saved: store=%s, enabled_file_types=%s "
            "files=%s, errors=%s",
            enabled_scraper,
            enabled_file_types,
            total_files,
            had_errors,
        )

    def get_file_logs(self) -> List[FileExecutionLog]:
        """Return in-memory file logs for building an ExecutionLog return value."""
        return list(self._file_logs)
