from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Optional, TYPE_CHECKING

from ..status.parser_status_contract import OutputState

if TYPE_CHECKING:
    from ..types import FileCompleteMessage
    from ..loading_utils import DumpFile


class BaseOutputWriter(ABC):
    """Abstract base class for output writers"""

    # Key of this output in the parser status (outputs / failed_outputs).
    # Each concrete writer sets it: "csv", "queue", "kafka", "mongo".
    OUTPUT_NAME: str

    @property
    def writers(self) -> List["BaseOutputWriter"]:
        """The single outputs behind this writer (itself, unless a fan-out)."""
        return [self]

    @abstractmethod
    async def write_row(self, row: dict) -> None:
        """
        Write a single row to output

        Args:
            row: Dictionary representing a single row
        """
        raise NotImplementedError

    @abstractmethod
    async def initialize(self) -> None:
        """
        Initialize the output writer (e.g., create file, detect columns)
        Called before first row is written
        """
        raise NotImplementedError

    @abstractmethod
    async def initialize_new_file(self, file: DumpFile) -> None:
        """
        Initialize the output writer for a new file

        Args:
            file: File object
        """
        raise NotImplementedError

    @abstractmethod
    def exists(self) -> bool:
        """
        Check if output already exists

        Returns:
            True if output exists, False otherwise
        """
        raise NotImplementedError

    @abstractmethod
    def get_path(self) -> str:
        """
        Get the path/identifier for this output

        Returns:
            Path or identifier string
        """
        raise NotImplementedError

    @abstractmethod
    def get_existing_columns(self) -> List[str]:
        """
        Get existing columns from output for alignment

        Returns:
            List of column names, empty list if output doesn't exist
        """
        raise NotImplementedError

    async def write_file_complete(self, _message: "FileCompleteMessage") -> None:
        """Signal that all rows for a file have been written. No-op by default."""
        return

    # -- crash safety (#163) --------------------------------------------------
    #
    # The parser records a file only after its rows are written, together with
    # output_state(). At the next start, restore_output() gets the latest
    # recorded state and removes anything written after it. Writers that keep
    # no local file (Kafka, Mongo, queue) have nothing to restore.

    def output_state(self) -> Optional[OutputState]:
        """This writer's CSV right now; None for writers with no local file."""
        return None

    async def restore_output(self, recorded: Optional[OutputState]) -> None:
        """Cut each output back to its latest recorded state."""
        del recorded

    @abstractmethod
    async def close(self) -> None:
        """Close the output writer"""
        raise NotImplementedError
