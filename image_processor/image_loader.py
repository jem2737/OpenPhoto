from pathlib import Path
import itertools


def batcher(path_list,chunkSize):
    return list(itertools.batched(path_list,chunkSize))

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
  
    image_files = [
        str(f)
        for f in dir.rglob("*")
        if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS]
    return image_files

def get_metadata(img_path):
    meta_path = Path(f"{img_path}.supplemental-metadata.json")
    
# print(load_images("/Users/jamesmcdonald/Documents"))
