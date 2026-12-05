"""Data classes defining the output format contract for parser status.

Mirrors il_supermarket_scarper.utils.scraper_status_contract.
"""

# Pydantic models are data-only; min-public-methods in pylint is not applicable.
# pylint: disable=too-few-public-methods

from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional, Set, Union

from pydantic import BaseModel, Field


def _omitted_when_empty():
    """An optional field left out of the record when it is None or empty."""
    return Field(None, exclude_if=lambda value: not value)


# -- Output state (#163) --


class OutputState(BaseModel):
    """The job's CSV size after a recorded step (#163).

    A parse job writes at most one CSV (other outputs keep no local file). The
    parser records its size after every step that changes it: a dump's rows
    appended, or the header rewritten for a new column. At the next start,
    the bytes past the latest recorded size came from a step that was never
    recorded, and are cut off without reading the file.
    """

    path: str
    size: int = 0  # bytes; 0 means the file did not exist


# -- Global status events --
class StartedParsingStatus(BaseModel):
    """Status event recorded when a parsing run begins."""

    status: str = "started"
    system_timestamp: datetime
    limit: Optional[int] = None
    scraper: str
    files_types: str
    task_id: str
    outputs: Optional[List[str]] = _omitted_when_empty()  # the configured outputs
    # The CSV as found at start, after any cut-back (#163).
    output_state: Optional[OutputState] = _omitted_when_empty()


class CompletedParsingStatus(BaseModel):
    """Status event recorded when a parsing run finishes."""

    status: str = "completed"
    system_timestamp: datetime
    store_name: str
    files_types: str
    had_errors: bool = False
    output_path: str
    total_files: int = 0
    task_id: str


# -- Per-file events --


class ProcessedFileStatus(BaseModel):
    """Event recorded when a file is parsed successfully."""

    status: str = "processed"
    system_timestamp: datetime
    file_name: str
    store_folder: str
    file_type: str
    row_count: int
    task_id: str
    successful_outputs: Optional[List[str]] = _omitted_when_empty()  # got the rows
    failed_outputs: Optional[Dict[str, str]] = _omitted_when_empty()  # output -> error
    # The CSV right after this dump's write (#163).
    output_state: Optional[OutputState] = _omitted_when_empty()


class RegisteredFileToProcessStatus(BaseModel):
    """Event recorded when a file is registered to be processed."""

    status: str = "registered"
    system_timestamp: datetime
    file_name: str
    store_folder: str
    file_type: str
    task_id: str


class SkippedFileStatus(BaseModel):
    """Event recorded when a file is skipped (not readable / empty)."""

    status: str = "skipped"
    system_timestamp: datetime
    file_name: str
    store_folder: str
    file_type: str
    task_id: str


class FailedFileStatus(BaseModel):
    """Event recorded when a file fails during processing."""

    status: str = "failed"
    system_timestamp: datetime
    file_name: str
    store_folder: str
    file_type: str
    error: str
    trace: str
    row_count: int = 0
    task_id: str
    failed_outputs: Optional[Dict[str, str]] = _omitted_when_empty()  # output -> error
    # The CSV right after this dump's write (#163).
    output_state: Optional[OutputState] = _omitted_when_empty()


# -- Parsed-file registry --


class ParsedFile(BaseModel):
    """Durable record that a file was resolved by the parser.

    Mirrors the scraper's ``verified_downloads``: survives dump cleanup so
    callers can diff "downloaded so far" against "parsed so far". Written for
    processed and skipped (empty) files; failed files are left out so they
    stay eligible for a forced re-download.
    """

    file_name: str
    store_folder: str
    file_type: str
    row_count: Optional[int] = None
    # SHA-256 of the dump as parsed (#154). None for entries written before it.
    content_sha256: Optional[str] = None
    task_id: str
    system_timestamp: datetime
    failed_outputs: Optional[List[str]] = _omitted_when_empty()  # did not get it
    # The CSV right after this dump's write (#163).
    output_state: Optional[OutputState] = _omitted_when_empty()


class HeaderRewrite(BaseModel):
    """The CSV header was rewritten to add a dump's new columns (#163).

    Recorded before the rewritten file replaces the old one: a stop between
    the two leaves the CSV smaller than recorded, which is kept as is, and
    never larger, which would be cut mid-row. Kept apart from ``events``,
    which holds one lifecycle per dump.
    """

    system_timestamp: datetime
    new_columns: List[str]
    output_state: OutputState
    task_id: str


class AlreadyParsedFile(BaseModel):
    """A dump left out because the same name and content was parsed before (#154).

    Kept apart from ``events`` so the per-file event checks are unchanged.
    """

    system_timestamp: datetime
    file_name: str
    store_folder: str
    file_type: str
    content_sha256: str
    task_id: str


# -- Aggregate output --


class ParserStatusOutput(BaseModel):
    """Complete output format for a single parser status database.

    Structure mirrors ScraperStatusOutput:
    - global_status: started + completed events for the run
    - events: one entry per file (processed, skipped, or failed)
    - parsed_files: durable registry of every file resolved so far
    - already_parsed: dumps skipped because they were parsed before (#154)
    """

    global_status: List[Union[StartedParsingStatus, CompletedParsingStatus]] = Field(
        default_factory=list
    )
    events: List[
        Union[
            RegisteredFileToProcessStatus,
            SkippedFileStatus,
            ProcessedFileStatus,
            FailedFileStatus,
        ]
    ] = Field(default_factory=list)
    parsed_files: List[ParsedFile] = Field(default_factory=list)
    already_parsed: List[AlreadyParsedFile] = Field(default_factory=list)

    def parsed_file_names(self) -> Set[str]:
        """Return every file name recorded in the parsed-file registry."""
        return {row.file_name for row in self.parsed_files}

    def _build_per_file_status_data(self):
        """Build per-file status records and status counters.

        A file may be parsed again in a later run (forced re-download), so
        records are keyed by ``(task_id, file_name)``.

        Returns:
            A tuple of (per_file_dict, per_file_status_counter_dict)
            - per_file_dict: Maps (task_id, file name) to status flags
                (registered, processed, skipped, failed)
            - per_file_status_counter_dict: Maps (task_id, file name) to list
                of status types for duplicate detection
        """
        per_file = defaultdict(
            lambda: {
                "registered": False,
                "processed": False,
                "skipped": False,
                "failed": False,
            }
        )
        per_file_status_counter = defaultdict(list)

        for event in self.events:
            fn = (event.task_id, event.file_name)
            if isinstance(event, RegisteredFileToProcessStatus):
                per_file[fn]["registered"] = True
                per_file_status_counter[fn].append("registered")
            elif isinstance(event, ProcessedFileStatus):
                per_file[fn]["processed"] = True
                per_file_status_counter[fn].append("processed")
            elif isinstance(event, SkippedFileStatus):
                per_file[fn]["skipped"] = True
                per_file_status_counter[fn].append("skipped")
            elif isinstance(event, FailedFileStatus):
                per_file[fn]["failed"] = True
                per_file_status_counter[fn].append("failed")

        return per_file, per_file_status_counter

    @staticmethod
    def _validate_file_lifecycle(status: dict) -> bool:
        """Validate a single file's lifecycle.

        Rules:
        - Must be registered.
        - processed, skipped, or failed each require a prior registered event.
        """
        if not status["registered"]:
            return False
        return True

    @staticmethod
    def _has_duplicate_statuses(status_counter_list: list) -> bool:
        """Check if a file has duplicate status types."""
        from collections import Counter  # pylint: disable=import-outside-toplevel

        status_counter = Counter(status_counter_list)
        for count in status_counter.values():
            if count > 1:
                return True
        return False

    def validate_file_status(self) -> bool:
        """Validate that every attempted file has a coherent lifecycle.

        Ensures that for every file that was processed, skipped, or failed,
        there is a 'registered' event. Also checks that no file appears
        under the same status type more than once.

        Files that were only registered but never resolved are not validated,
        as they may have been deferred due to limit constraints.
        """
        per_file, per_file_status_counter = self._build_per_file_status_data()

        for fn, status in per_file.items():
            if status["registered"] and not (
                status["processed"] or status["skipped"] or status["failed"]
            ):
                continue

            if not self._validate_file_lifecycle(status):
                return False
            if self._has_duplicate_statuses(per_file_status_counter[fn]):
                return False

        return True
