"""Local embedding generation.

Uses sentence-transformers (all-MiniLM-L6-v2 by default) when installed —
fully local, no API calls. Falls back to a deterministic feature-hashing
embedder so Dot remains functional (and testable) without the ML stack.

Embeddings are cached in-process by content hash and computed in batches.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
import math
import re
import threading

logger = logging.getLogger(__name__)

HASH_DIM = 384  # match MiniLM's dimensionality so stores are interchangeable
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]+|\d+")


def _hash_embed(text: str, dim: int = HASH_DIM) -> list[float]:
    """Deterministic feature-hashing embedding (bag of identifiers).

    Nowhere near as good as a learned model, but it preserves lexical
    similarity, needs zero dependencies, and is instant.
    """
    vector = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    for token in tokens:
        digest = hashlib.md5(token.encode()).digest()
        index = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vector[index] += sign
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot_product = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a)) or 1.0
    norm_b = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot_product / (norm_a * norm_b)


class Embedder:
    """Batched, cached, local embedding generation.

    Backend tiers, best available wins:
    1. sentence-transformers (the [ml] extra — torch)
    2. fastembed (default dependency — ONNX, no torch; same MiniLM weights,
       so its vectors live in the same space as tier 1's)
    3. deterministic feature hashing (no dependencies at all)
    """

    def __init__(self, model_name: str = "all-MiniLM-L6-v2", batch_size: int = 64) -> None:
        self.model_name = model_name
        self.batch_size = batch_size
        self._encode: object | None = None  # callable(list[str]) -> list[list[float]]
        self._backend_name: str | None = None
        self._model_failed = False
        self._cache: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @property
    def backend(self) -> str:
        if self._backend_name is not None:
            return self._backend_name
        if not self._model_failed:
            # Nothing embedded yet: name the backend that the first embed will try.
            for module, name in (
                ("sentence_transformers", "sentence-transformers"),
                ("fastembed", "fastembed"),
            ):
                if importlib.util.find_spec(module) is not None:
                    return f"{name}/{self.model_name} (loads on first use)"
        return "feature-hashing (install dot-context[ml] for semantic embeddings)"

    @property
    def identity(self) -> str | None:
        """Stable id of the vector space in use, or None until the first embed.

        sentence-transformers and fastembed run the *same* model weights, so
        they share an identity (keyed by model name); the hash embedder is its
        own incompatible space. The store records this id so a backend switch
        is detected instead of silently mixing spaces.
        """
        if self._backend_name is not None:
            return f"model/{self.model_name}"
        if self._model_failed:
            return f"feature-hashing/{HASH_DIM}"
        return None

    def _load_model(self):
        if self._encode is not None or self._model_failed:
            return self._encode
        with self._lock:
            if self._encode is not None or self._model_failed:
                return self._encode
            try:
                from sentence_transformers import (
                    SentenceTransformer,  # type: ignore[import-not-found]
                )

                logger.info("loading embedding model %s (sentence-transformers)", self.model_name)
                model = SentenceTransformer(self.model_name)

                def _st_encode(batch: list[str]) -> list[list[float]]:
                    encoded = model.encode(
                        batch, show_progress_bar=False, normalize_embeddings=True
                    )
                    return [vector.tolist() for vector in encoded]

                self._encode = _st_encode
                self._backend_name = f"sentence-transformers/{self.model_name}"
                return self._encode
            except ImportError:
                pass
            except Exception:
                logger.exception("failed to load %s via sentence-transformers", self.model_name)
            try:
                from fastembed import TextEmbedding  # type: ignore[import-not-found]

                fastembed_name = self.model_name
                if "/" not in fastembed_name:
                    fastembed_name = f"sentence-transformers/{fastembed_name}"
                logger.info("loading embedding model %s (fastembed)", fastembed_name)
                model = TextEmbedding(model_name=fastembed_name)

                def _fe_encode(batch: list[str]) -> list[list[float]]:
                    return [vector.tolist() for vector in model.embed(batch)]

                self._encode = _fe_encode
                self._backend_name = f"fastembed/{self.model_name}"
                return self._encode
            except ImportError:
                logger.info(
                    "no embedding backend installed (sentence-transformers/fastembed); "
                    "using hash embedder"
                )
                self._model_failed = True
            except Exception:
                logger.exception("failed to load %s via fastembed; using hash embedder", self.model_name)
                self._model_failed = True
        return self._encode

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts, using the cache where possible."""
        results: list[list[float] | None] = [None] * len(texts)
        missing: list[tuple[int, str]] = []
        for index, text in enumerate(texts):
            key = hashlib.sha256(text.encode()).hexdigest()
            cached = self._cache.get(key)
            if cached is not None:
                results[index] = cached
            else:
                missing.append((index, text))

        if missing:
            encode = self._load_model()
            missing_texts = [text for _, text in missing]
            if encode is not None:
                vectors = []
                for start in range(0, len(missing_texts), self.batch_size):
                    batch = missing_texts[start : start + self.batch_size]
                    vectors.extend(encode(batch))
            else:
                vectors = [_hash_embed(text) for text in missing_texts]

            # Bound the cache: the daemon lives for days and a large repo can
            # push this into hundreds of MB otherwise.
            if len(self._cache) >= 20_000:
                self._cache.clear()
            for (index, text), vector in zip(missing, vectors):
                key = hashlib.sha256(text.encode()).hexdigest()
                self._cache[key] = vector
                results[index] = vector

        return [vector for vector in results if vector is not None]

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]
