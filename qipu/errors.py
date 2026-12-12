"""Typed errors for the qipu engine."""

from __future__ import annotations


class QipuError(Exception):
    """Base class for all qipu errors."""


class FormatError(QipuError):
    """The byte stream violates the qipu-stream/1 grammar."""


class DigestMismatch(FormatError):
    """A volume boundary digest does not match the segment bytes."""


class VolumeConflict(QipuError):
    """A committed volume number is re-introduced with different content."""


class UnknownRef(QipuError):
    """A citable reference does not exist in the committed index."""


class DraftIsolationError(QipuError):
    """An unconfirmed draft identifier was used as a citable reference."""
