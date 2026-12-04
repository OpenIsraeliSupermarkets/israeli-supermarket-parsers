from abc import ABC, abstractmethod
from typing import AsyncIterator, Optional
from ..loading_utils import DumpFile


class BaseDataLoader(ABC):
    """Abstract base class for data loaders"""

    # True when the dumps stay on disk between runs, so a dump a run left
    # unfinished can be found and parsed again first (#163).
    KEEPS_DUMPS = False

    def loader_label(self) -> str:
        """Short name for this loader (for logging and diagnostics)."""
        return self.__class__.__name__

    @abstractmethod
    async def load(
        self,
        limit: Optional[int] = None,
        enabled_scraper: Optional[list] = None,
        files_types: Optional[list] = None,
    ) -> AsyncIterator[DumpFile]:
        """
        Load dump files as async generator

        Args:
            limit: Optional limit on number of files to load
            enabled_scraper: Optional list of store names to filter
            files_types: Optional list of file types to filter

        Yields:
            DumpFile objects as they are discovered
        """
        raise NotImplementedError
