"""Public API for indexing and searching a photo library."""

from .errors import (
    FolderNotAllowed,
    IndexBusy,
    InvalidArgument,
    InvalidFolder,
    NotEmbedded,
    OpenPhotoError,
    PhotoNotFound,
    SchemaMismatch,
    ServiceClosed,
)

__all__ = [
    "OpenPhoto", "ModelHost", "Hit", "IndexStatus", "IndexSummary", "Progress", "Stats",
    "OpenPhotoError", "SchemaMismatch", "PhotoNotFound", "NotEmbedded",
    "InvalidFolder", "FolderNotAllowed", "IndexBusy", "InvalidArgument", "ServiceClosed",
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
    if name in {"Hit", "IndexStatus", "IndexSummary", "Progress", "Stats"}:
        from . import results

        return getattr(results, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
