"""Errors raised by aioatagarage."""

from __future__ import annotations


class AtaGarageError(Exception):
    """Base class for every aioatagarage error."""


class AtaConnectionError(AtaGarageError):
    """The hub, or the vendor cloud during pairing, could not be reached."""


class AtaCertificateError(AtaConnectionError):
    """The TLS certificate isn't the one pinned at pairing. Nothing was sent."""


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


class AtaCommandExpiredError(AtaGarageError):
    """The command waited too long for its turn, so it was not sent."""


class AtaNotConfirmedError(AtaGarageError):
    """The command was sent, but the hub never said it was done.

    The door may have moved. Read its state before deciding to send it again.
    """
