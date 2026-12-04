"""SigLIP2 image/text embedder. Loads the model once and returns unit-length float32 vectors.

Database-agnostic by design: callers map the returned {path: vector} into storage themselves.

Images go through fixed stages (later code subclasses and times them, so the names are fixed):
_decode_batch (parallel _open_image) -> _preprocess -> _forward_images.
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import numpy as np
import torch
from PIL import Image, ImageOps
from PIL.JpegImagePlugin import JpegImageFile
from pillow_heif import register_heif_opener
from transformers import AutoModel, AutoProcessor

from openphoto.database.config import Config, ConfigError

log = logging.getLogger(__name__)

# JPEG draft target: the decoder picks the smallest 1/2, 1/4 or 1/8 scale that keeps both sides
# at least this size, which is twice the model's 224 px input.
DRAFT_SIZE = (448, 448)


def resolve_device(setting: str) -> str:
    """auto -> cuda if available, else cpu. Asking for cuda without CUDA is an error."""
    if setting == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    if setting == "cuda" and not torch.cuda.is_available():
        raise ConfigError("OPENPHOTO_DEVICE is cuda, but CUDA is not available")
    if setting not in ("cuda", "cpu"):
        raise ConfigError(f"OPENPHOTO_DEVICE must be one of auto, cuda, cpu, got {setting!r}")
    return setting


def resolve_dtype(device: str, precision: str) -> torch.dtype:
    """auto -> fp16 on cuda, fp32 on cpu. fp16 on the CPU is an error."""
    on_cuda = device.startswith("cuda")
    if precision == "auto":
        return torch.float16 if on_cuda else torch.float32
    if precision == "fp32":
        return torch.float32
    if precision == "fp16":
        if not on_cuda:
            raise ConfigError("OPENPHOTO_PRECISION fp16 needs CUDA; use fp32 or auto on the CPU")
        return torch.float16
    raise ConfigError(f"OPENPHOTO_PRECISION must be one of auto, fp16, fp32, got {precision!r}")


def _features(out) -> torch.Tensor:
    """transformers 5.x returns a model-output object; older versions return a plain tensor."""
    return out if isinstance(out, torch.Tensor) else out.pooler_output


def _normalise(feats: torch.Tensor) -> np.ndarray:
    # Divide in float32: in fp16 the norm's rounding error (~1e-4..5e-4) would leave the
    # vectors visibly off unit length.
    feats = feats.float()
    feats = feats / feats.norm(dim=-1, keepdim=True)
    return feats.cpu().numpy()


class Embedder:
    def __init__(self, model_name: str, device: str = "auto", precision: str = "auto",
                 decode_threads: int = 1, fast_jpeg_decode: bool = False) -> None:
        if decode_threads < 1:
            raise ValueError(f"decode_threads must be at least 1, got {decode_threads}")
        register_heif_opener()  # idempotent; lets PIL open .heic/.heif
        self.model_name = model_name
        self.device = resolve_device(device)
        self.dtype = resolve_dtype(self.device, precision)
        self.decode_threads = decode_threads
        self.fast_jpeg_decode = fast_jpeg_decode
        self.model = AutoModel.from_pretrained(model_name, dtype=self.dtype).to(self.device)
        self.model.eval()
        self.processor = AutoProcessor.from_pretrained(model_name)
        self.dim: int = self.model.config.vision_config.hidden_size
        # Decoding (PIL releases the GIL) overlaps across threads; one pool for the embedder's life.
        self._pool: Optional[ThreadPoolExecutor] = (
            ThreadPoolExecutor(decode_threads, thread_name_prefix="openphoto-decode")
            if decode_threads > 1 else None)
        log.info("Loaded %s on %s as %s (dim=%d, decode threads=%d, fast JPEG=%s)",
                 model_name, self.device, self.dtype, self.dim, decode_threads, fast_jpeg_decode)

    @classmethod
    def from_config(cls, cfg: Config) -> "Embedder":
        return cls(cfg.model_name, device=cfg.device, precision=cfg.precision,
                   decode_threads=cfg.decode_threads, fast_jpeg_decode=cfg.fast_jpeg_decode)

    def close(self) -> None:
        """Stop the decode threads. Safe to call twice; decoding is serial afterwards."""
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)

    def __enter__(self) -> "Embedder":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _open_image(self, path: str) -> Optional[Image.Image]:
        try:
            with Image.open(path) as img:
                # By content (JPEGs inside .heic names count too); JpegImageFile also covers MPO,
                # the multi-picture JPEGs phone cameras write.
                if self.fast_jpeg_decode and isinstance(img, JpegImageFile):
                    img.draft("RGB", DRAFT_SIZE)
                img = ImageOps.exif_transpose(img)  # rotate after the draft, before converting
                return img.convert("RGB")
        except Exception as exc:
            log.warning("Skipping unreadable image %s: %s", path, exc)
            return None

    def _decode_batch(self, paths: list[str]) -> list[tuple[str, Image.Image]]:
        """Open every path (in parallel when there is a pool); input order, unreadable files dropped."""
        opened = self._pool.map(self._open_image, paths) if self._pool else map(self._open_image, paths)
        return [(p, img) for p, img in zip(paths, opened) if img is not None]

    def _preprocess(self, images: list[Image.Image]):
        """Resize/normalise on the CPU, then move to the device; pixel_values in the model dtype."""
        # BatchFeature.to casts only floating-point tensors, so integer tensors keep their type.
        return self.processor(images=images, return_tensors="pt").to(self.device, dtype=self.dtype)

    def _forward_images(self, inputs) -> np.ndarray:
        with torch.inference_mode():
            feats = _features(self.model.get_image_features(**inputs))
        return _normalise(feats)

    def embed_images(self, paths: list[str]) -> dict[str, np.ndarray]:
        opened = self._decode_batch(paths)
        if not opened:
            return {}
        images = [img for _, img in opened]
        try:
            inputs = self._preprocess(images)
        finally:
            for img in images:
                img.close()
        vecs = self._forward_images(inputs)
        return {p: vecs[i] for i, (p, _) in enumerate(opened)}

    def embed_text(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.empty((0, self.dim), dtype=np.float32)
        inputs = self.processor(
            text=list(texts), padding="max_length", max_length=64, return_tensors="pt"
        ).to(self.device)  # input_ids stay integer
        with torch.inference_mode():
            feats = _features(self.model.get_text_features(**inputs))
        return _normalise(feats)
