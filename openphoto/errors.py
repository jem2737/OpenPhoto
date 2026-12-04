"""Exceptions raised by the OpenPhoto API."""


class OpenPhotoError(Exception):
    """Base class for OpenPhoto errors."""


class SchemaMismatch(OpenPhotoError, RuntimeError):
    """The database schema, model or vector dimension does not match."""


class PhotoNotFound(OpenPhotoError, LookupError):
    """The database has no photo matching the reference."""


class NotEmbedded(OpenPhotoError, LookupError):
    """The photo has no stored embedding."""


class InvalidFolder(OpenPhotoError, NotADirectoryError):
    """The path does not identify a readable directory."""


class FolderNotAllowed(OpenPhotoError, PermissionError):
    """The folder is outside the configured roots."""


class IndexBusy(OpenPhotoError):
    """An indexing job is already running on this service."""


class InvalidArgument(OpenPhotoError, ValueError):
    """An API argument has an invalid value."""


class UnreadableImage(OpenPhotoError):
    """A thumbnail could not be decoded from the original photo."""


class ServiceClosed(OpenPhotoError, RuntimeError):
    """An operation was requested after the service was closed."""
