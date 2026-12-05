import asyncio
from typing import Callable, List, Optional

from .base_output_writer import BaseOutputWriter
from ..types import FileCompleteMessage
from ..loading_utils import DumpFile
from ..status.parser_status_contract import OutputState


class MultiOutputWriter(BaseOutputWriter):
    """Fan-out writer that delegates every call concurrently to multiple writers."""

    def __init__(self, writers: List[BaseOutputWriter]):
        # The status keys results by output name, so names must be unique.
        names = {w.OUTPUT_NAME for w in writers}
        if len(names) != len(writers):
            raise ValueError("each output kind may be configured once")
        self._writers = writers

    @property
    def writers(self) -> List[BaseOutputWriter]:
        """The outputs this writer fans out to."""
        return list(self._writers)

    async def initialize(self) -> None:
        await asyncio.gather(*(w.initialize() for w in self._writers))

    async def initialize_new_file(self, file: DumpFile) -> None:
        await asyncio.gather(*(w.initialize_new_file(file) for w in self._writers))

    async def write_row(self, row: dict) -> None:
        await asyncio.gather(*(w.write_row(row) for w in self._writers))

    async def write_file_complete(self, message: FileCompleteMessage) -> None:
        await asyncio.gather(*(w.write_file_complete(message) for w in self._writers))

    async def close(self) -> None:
        await asyncio.gather(*(w.close() for w in self._writers))

    def output_state(self) -> Optional[OutputState]:
        """The state of the one child with a local file (the CSV), if any.

        Output kinds are unique (see __init__), so there is at most one.
        """
        states = [w.output_state() for w in self._writers]
        return next((state for state in states if state is not None), None)

    async def restore_output(self, recorded: Optional[OutputState]) -> None:
        await asyncio.gather(*(w.restore_output(recorded) for w in self._writers))

    def record_header_rewrites_with(
        self, record: Callable[[List[str], OutputState], None]
    ) -> None:
        for writer in self._writers:
            writer.record_header_rewrites_with(record)

    def exists(self) -> bool:
        return any(w.exists() for w in self._writers)

    def get_path(self) -> str:
        return ",".join(w.get_path() for w in self._writers)

    def get_existing_columns(self) -> List[str]:
        seen = set()
        columns = []
        for w in self._writers:
            for col in w.get_existing_columns():
                if col not in seen:
                    seen.add(col)
                    columns.append(col)
        return columns
