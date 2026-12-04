"""A lazy embedder and the locks shared by its photo libraries."""

import logging
import threading
from copy import copy
from typing import Any, Callable, Literal

from openphoto.database.config import Config

from .errors import ServiceClosed

log = logging.getLogger(__name__)


def default_embedder_factory(config: Config):
    """Load with the configured device, precision, decode threads and JPEG options."""
    import warnings

    # The cu132 wheel falls back to working sm_80 kernels on the Orin's sm_87 GPU.
    warnings.filterwarnings("ignore", message=r"Found GPU\d+ .*compute capability", category=UserWarning)
    from openphoto.image_processor.embed import Embedder

    return Embedder.from_config(config)


class ModelHost:
    """Own one embedder and coordinate inference and indexing across libraries."""

    def __init__(self, config: Config, embedder_factory: Callable[[str], Any] | None = None):
        self.model_lock = threading.Lock()
        self.index_lock = threading.Lock()
        # Keep the declared model and the lazy loader on the same configuration.
        self._config = copy(config)
        self._factory = embedder_factory
        self._embedder = None
        # Callers can hold model_lock during embedder() and keep it for inference.
        self._load_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._loading = False
        self._warm_up_thread = None
        self._closed = False

    @property
    def model_name(self) -> str:
        return self._config.model_name

    @property
    def embedding_dim(self) -> int:
        return self._config.embedding_dim

    def _ensure_open(self) -> None:
        if self._closed:
            raise ServiceClosed("ModelHost is closed")

    def _state(self) -> Literal["not_loaded", "loading", "ready"]:
        """Read the state with the state lock held."""
        if self._embedder is not None:
            return "ready"
        if self._loading or (self._warm_up_thread is not None and self._warm_up_thread.is_alive()):
            return "loading"
        return "not_loaded"

    @property
    def state(self) -> Literal["not_loaded", "loading", "ready"]:
        with self._state_lock:
            self._ensure_open()
            return self._state()

    def embedder(self) -> Any:
        """Return the embedder, loading it once and allowing retries after failure."""
        with self._load_lock:
            with self._state_lock:
                self._ensure_open()
                if self._embedder is not None:
                    return self._embedder
                self._loading = True
            embedder = None
            try:
                if self._factory is None:
                    embedder = default_embedder_factory(self._config)
                else:
                    embedder = self._factory(self._config.model_name)
            finally:
                with self._state_lock:
                    self._embedder = embedder
                    self._loading = False
            return embedder

    def start_warm_up(self) -> str:
        with self._state_lock:
            self._ensure_open()
            state = self._state()
            if state == "not_loaded":
                thread = threading.Thread(target=self._warm_up_worker, name="openphoto-warm-up")
                thread.start()
                self._warm_up_thread = thread
                return "loading"
            return state

    def _warm_up_worker(self) -> None:
        try:
            with self.model_lock:
                self.embedder()
        except ServiceClosed:
            pass
        except Exception:
            log.exception("OpenPhoto warm-up failed")

    def close(self) -> None:
        """Reject new model work, wait for current use, and release the embedder."""
        with self._state_lock:
            self._closed = True
        warm_up = None
        try:
            with self.model_lock, self._load_lock:
                with self._state_lock:
                    embedder, self._embedder = self._embedder, None
                    warm_up = self._warm_up_thread
                close = getattr(embedder, "close", None)
                if close is not None:
                    close()
        finally:
            if warm_up is not None:
                warm_up.join()
