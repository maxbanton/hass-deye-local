"""What the rest of the integration needs from a link to the inverter."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class TransportError(Exception):
    """The logger could not be reached or did not answer."""


class RegisterUnavailable(TransportError):
    """The inverter reports that the requested registers do not exist."""


class Transport(ABC):
    """Reads and writes the inverter's registers, one request at a time."""

    # Longest read, in registers.
    max_block: int

    @property
    @abstractmethod
    def connected(self) -> bool: ...

    @abstractmethod
    async def async_connect(self) -> None:
        """Open the link; does nothing while it is open."""

    @abstractmethod
    async def async_read(self, start: int, count: int) -> list[int]: ...

    @abstractmethod
    async def async_write(self, start: int, values: list[int]) -> None: ...

    @abstractmethod
    async def async_disconnect(self) -> None: ...

    @abstractmethod
    async def async_close(self) -> None:
        """Disconnect for good; later connection attempts are refused."""

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        """What is known about the logger, for the diagnostics."""
