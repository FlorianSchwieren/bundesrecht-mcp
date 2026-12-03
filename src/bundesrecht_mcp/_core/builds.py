"""Parts every interface shares: opening the build for a request's date and the
source_status tool.

A store is whatever an interface reads one build with (a LawStore, a
TableStore). StoreProvider opens it for the build that answers a request and
keeps it open, so as_of works the same in every interface.
"""

import os
from collections.abc import Callable
from typing import Any, Generic, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from bundesrecht_mcp._core import datadir

READ_ONLY = ToolAnnotations(readOnlyHint=True,
                            destructiveHint=False,
                            idempotentHint=True,
                            openWorldHint=False)

StoreT = TypeVar('StoreT')


class StoreProvider(Generic[StoreT]):
    """Opens the store of the build that answers a request."""

    def __init__(self, data_dir: datadir.DataDir, open_store: Callable[[str],
                                                                       StoreT]):
        """Creates a StoreProvider.

        Args:
          data_dir: The data folder.
          open_store: Opens the store of a build folder.
        """
        self._data_dir = data_dir
        self._open_store = open_store
        self._stores: dict[tuple[str, int], StoreT] = {}

    def get(self, as_of: str | None) -> tuple[str, StoreT]:
        """Returns the build date and store for a request.

        Raises:
          ToolError: There is no data for the date, or the date is invalid.
        """
        try:
            date = self._data_dir.resolve(as_of)
        except (datadir.NoDataError, ValueError) as e:
            raise ToolError(str(e)) from e
        return date, self._store(date)

    def all(self) -> list[tuple[str, StoreT]]:
        """Returns every build in use or older, oldest first."""
        current = self._data_dir.current()
        return [(date, self._store(date))
                for date in self._data_dir.build_dates()
                if current is not None and date <= current]

    def _store(self, date: str) -> StoreT:
        build_dir = self._data_dir.build_dir(date)
        # A rebuild of the same date replaces the folder, so the cache key
        # includes when its build.json was written.
        built = os.stat(os.path.join(build_dir, datadir.BUILD_FILE)).st_mtime_ns
        key = (date, built)
        if key not in self._stores:
            self._stores[key] = self._open_store(build_dir)
        return self._stores[key]


def register_status_tool(server: MCPServer,
                         status: Callable[[], dict[str, Any]]) -> None:
    """Adds the source_status tool."""

    @server.tool(annotations=READ_ONLY)
    def source_status() -> dict[str, Any]:
        """Returns how recent the data is, which snapshots exist and known gaps."""
        return status()
