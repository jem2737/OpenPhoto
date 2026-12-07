"""Exceptions raised by the OpenPhoto API."""


class OpenPhotoError(Exception):
    """Base class for OpenPhoto errors."""


class SchemaMismatch(OpenPhotoError, RuntimeError):
    """The database schema, model or vector dimension does not match."""


class DatabaseInUse(OpenPhotoError):
    """Another process has the database open during an upgrade."""


class UpgradeFailed(OpenPhotoError):
    """The database could not be upgraded."""


class PhotoNotFound(OpenPhotoError, LookupError):
    """The database has no photo matching the reference."""


class PhotoInTrash(OpenPhotoError):
    """The requested operation requires a photo outside trash."""


class NotInTrash(OpenPhotoError):
    """The requested photo must be in trash before permanent deletion."""


class StorageNotConfigured(OpenPhotoError):
    """The operation requires a configured photo storage folder."""


class AlbumNotFound(OpenPhotoError, LookupError):
    """The database has no album matching the id."""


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


class UnsupportedFile(OpenPhotoError):
    """The file is not a supported photo."""


class FileTooLarge(OpenPhotoError):
    """The upload exceeds the per-file size limit."""


class NotEnoughSpace(OpenPhotoError):
    """The photo storage folder does not have enough free space."""


class SettingLocked(OpenPhotoError):
    """An environment variable overrides the setting, so the settings file cannot change it."""


class KeyNotChangeable(OpenPhotoError):
    """The access key cannot be replaced from the API. `code` says why."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SettingsUnreadable(OpenPhotoError):
    """The settings file could not be loaded."""

    def __init__(self):
        super().__init__("the settings file could not be read; fix or remove it and restart OpenPhoto")


class SettingsWriteFailed(OpenPhotoError):
    """The settings file or key file could not be saved or read back."""

    MESSAGE = "could not save the settings file; check the server's disk and permissions"

    def __init__(self, message: str = MESSAGE):
        super().__init__(message)
