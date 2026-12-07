"""Public API for indexing and searching a photo library."""

__version__ = "1.1.0"

from .errors import (
    AlbumNotFound,
    DatabaseInUse,
    FileTooLarge,
    FolderNotAllowed,
    IndexBusy,
    InvalidArgument,
    InvalidFolder,
    NotEmbedded,
    NotEnoughSpace,
    OpenPhotoError,
    PhotoInTrash,
    PhotoNotFound,
    SchemaMismatch,
    ServiceClosed,
    SettingsUnreadable,
    SettingsWriteFailed,
    StorageNotConfigured,
    UnsupportedFile,
    UpgradeFailed,
)

__all__ = [
    "OpenPhoto", "ModelHost", "Hit", "IndexStatus", "IndexSummary", "ImportSummary", "Progress", "Stats",
    "OpenPhotoError", "SchemaMismatch", "DatabaseInUse", "UpgradeFailed", "PhotoNotFound", "PhotoInTrash",
    "AlbumNotFound", "NotEmbedded", "StorageNotConfigured", "UnsupportedFile", "FileTooLarge", "NotEnoughSpace",
    "InvalidFolder", "FolderNotAllowed", "IndexBusy", "InvalidArgument", "ServiceClosed", "SettingsUnreadable",
    "SettingsWriteFailed",
]


def __getattr__(name: str):
    # The database imports openphoto.errors. Load exports that depend on the database
    # only after that import has finished.
    if name == "OpenPhoto":
        from .service import OpenPhoto

        return OpenPhoto
    if name == "ModelHost":
        from .model import ModelHost

        return ModelHost
    if name == "ImportSummary":
        from .importer import ImportSummary

        return ImportSummary
    if name in {"Hit", "IndexStatus", "IndexSummary", "Progress", "Stats"}:
        from . import results

        return getattr(results, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
