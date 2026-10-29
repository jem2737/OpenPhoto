from pathlib import Path

def load_images(target_dir):
    dir = Path(target_dir)
    # Expand this tuple to include any rare formats you might have
    IMAGE_EXTENSIONS = (
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".tiff",
        ".bmp",
        ".svg",
        ".heic",
    )

    # Use .rglob('*') instead of .glob('*') to search recursively through subfolders
    image_files = [
        str(f)
        for f in dir.rglob("*")
        if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS]
    return image_files

print(load_images("/Users/jamesmcdonald/Documents"))