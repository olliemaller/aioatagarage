"""Errors raised by aioatagarage."""

from __future__ import annotations


class AtaGarageError(Exception):
    """Base class for every aioatagarage error."""


class AtaConnectionError(AtaGarageError):
    """The hub, or the vendor cloud during pairing, could not be reached."""


class AtaAuthError(AtaGarageError):
    """The hub or the cloud refused the credentials."""


class AtaPairingError(AtaGarageError):
    """The one-time pairing handshake failed part way."""


class AtaCommandError(AtaGarageError):
    """The hub answered a command with an explicit error.

    The usual cause is the hub's phone lockout being on: it blocks every
    app command, while status reads keep working.
    """

    def __init__(self, code: int | str, message: str) -> None:
        super().__init__(f"hub refused the command ({code}): {message}")
        self.code = code
        self.message = message
