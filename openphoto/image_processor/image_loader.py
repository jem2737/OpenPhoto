from pathlib import Path
from typing import Callable, Optional

from openphoto.errors import ServiceClosed

# File types PIL can open (.heic/.heif via pillow_heif)
IMAGE_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".tif",
    ".tiff",
    ".bmp",
    ".heic",
    ".heif",
)


def load_images(target_dir, *, should_stop: Optional[Callable[[], bool]] = None) -> list[str]:
    root = Path(target_dir)
    images = []
    for path in root.rglob("*"):
        if should_stop is not None and should_stop():
            raise ServiceClosed("OpenPhoto is closed")
        if path.suffix.lower() in IMAGE_EXTENSIONS and path.is_file():
            images.append(str(path))
    return sorted(images)

