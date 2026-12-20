"""CPU-only inference from explicitly prepared, revision-pinned local artifacts."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

MODEL = "BAAI/bge-small-en-v1.5"
REVISION = "c5ac6c397e27c80e0229ec647987f2e553fc0ba9"
DIMENSIONS = 384
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
MAX_TEXT = 4096
ARTIFACTS = {
    "model_quantized.onnx": (
        "onnx/model_quantized.onnx",
        34014426,
        "6c9c6101a956d62dfb5e7190c538226c0c5bb9cb27b651234b6df063ee7dbfe4",
    ),
    "tokenizer.json": (
        "tokenizer.json",
        711396,
        "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
    ),
}
_INFERENCE_LOCK = threading.Lock()
_BACKEND: tuple[SemanticConfig, OnnxBackend] | None = None


class SemanticError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code

    def as_dict(self) -> dict:
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class SemanticConfig:
    directory: Path
    enabled: bool = False
    batch_size: int = 16
    input_tokens: int = 128
    threads: int = 2

    def __post_init__(self):
        if not (
            1 <= self.batch_size <= 64
            and 32 <= self.input_tokens <= 512
            and 1 <= self.threads <= 8
        ):
            raise SemanticError(
                "invalid_config", "Invalid batch, token, or CPU thread limit."
            )

    @classmethod
    def from_environment(cls, cache_root: Path) -> SemanticConfig:
        try:
            return cls(
                directory=cache_root.absolute() / "models" / REVISION,
                enabled=os.getenv("CAREER_SCOUT_SEMANTIC") == "1",
                batch_size=int(os.getenv("CAREER_SCOUT_SEMANTIC_BATCH", "16")),
                input_tokens=int(os.getenv("CAREER_SCOUT_SEMANTIC_TOKENS", "128")),
                threads=int(os.getenv("CAREER_SCOUT_SEMANTIC_THREADS", "2")),
            )
        except ValueError:
            raise SemanticError(
                "invalid_config", "Semantic limits must be integers."
            ) from None

    @property
    def index_id(self) -> str:
        return f"{MODEL}@{REVISION}:title-description-v1-{self.input_tokens}:l2:f32le:{DIMENSIONS}"


class EmbeddingBackend(Protocol):
    def embed(self, texts: list[str], *, query: bool = False): ...


@contextmanager
def _inference_slot():
    if not _INFERENCE_LOCK.acquire(timeout=3):
        raise SemanticError(
            "backend_busy", "Local inference is busy. Retry after the current batch."
        )
    try:
        yield
    finally:
        _INFERENCE_LOCK.release()


@contextmanager
def _model_directory(directory: Path, *, create: bool = False):
    directory = directory.absolute()
    if ".." in directory.parts or directory == Path(directory.anchor):
        raise SemanticError("unsafe_model_path", "Invalid model directory.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory.anchor, flags)
    try:
        for part in directory.parts[1:]:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except FileNotFoundError:
        raise SemanticError(
            "model_missing", "Run semantic prepare to install the pinned model."
        ) from None
    except OSError:
        raise SemanticError(
            "model_io", "Cannot safely access the model directory or files."
        ) from None
    finally:
        os.close(fd)


def _verified_artifact(directory_fd: int, name: str) -> bytes:
    _, size, checksum = ARTIFACTS[name]
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise SemanticError("model_corrupt", f"Invalid artifact: {name}.")
        data = file.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != checksum:
        raise SemanticError("model_corrupt", f"Checksum mismatch: {name}.")
    return data


def backend_status(config: SemanticConfig) -> dict:
    installed = all(
        importlib.util.find_spec(name) is not None
        for name in ("onnxruntime", "tokenizers", "numpy")
    )
    try:
        with _model_directory(config.directory) as fd:
            for name in ARTIFACTS:
                _verified_artifact(fd, name)
        error = None
    except SemanticError as exc:
        error = exc.as_dict()
    return {
        "enabled": config.enabled,
        "dependencies_installed": installed,
        "model_available": error is None,
        "model_error": error,
        "model": MODEL,
        "revision": REVISION,
        "index_id": config.index_id,
        "model_bytes": sum(entry[1] for entry in ARTIFACTS.values()),
    }


async def prepare_model(config: SemanticConfig) -> dict:
    """Download public artifacts under an explicit command, with no user inputs in URLs."""
    import asyncio

    import httpx

    from career_scout.net_security import create_ssrf_safe_http_client

    with _model_directory(config.directory, create=True) as fd:
        async with create_ssrf_safe_http_client(
            timeout=httpx.Timeout(25),
            headers={"Accept-Encoding": "identity"},
            max_connections=1,
        ) as client:
            client.max_redirects = 5
            for name, (remote_path, size, checksum) in ARTIFACTS.items():
                try:
                    _verified_artifact(fd, name)
                    continue
                except (OSError, SemanticError):
                    pass
                # Only a verified artifact is installed. Replace a leaf symlink
                # atomically without reading or writing its target.
                temporary = f".download-{os.urandom(16).hex()}"
                digest = hashlib.sha256()
                length = 0
                try:
                    handle = os.open(
                        temporary,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                        dir_fd=fd,
                    )
                    with os.fdopen(handle, "wb") as output:
                        async with asyncio.timeout(120):
                            async with client.stream(
                                "GET",
                                f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{remote_path}",
                                follow_redirects=True,
                            ) as response:
                                response.raise_for_status()
                                async for chunk in response.aiter_raw(chunk_size=65536):
                                    length += len(chunk)
                                    if length > size:
                                        raise SemanticError(
                                            "model_corrupt",
                                            "Model download exceeds pinned size.",
                                        )
                                    digest.update(chunk)
                                    output.write(chunk)
                        if length != size or digest.hexdigest() != checksum:
                            raise SemanticError(
                                "model_corrupt",
                                "Downloaded model does not match the pinned artifact.",
                            )
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                except (httpx.HTTPError, TimeoutError):
                    raise SemanticError(
                        "download_failed",
                        "Unable to download the pinned model artifacts.",
                    ) from None
                finally:
                    try:
                        os.unlink(temporary, dir_fd=fd)
                    except FileNotFoundError:
                        pass
    return backend_status(config)


class OnnxBackend:
    def __init__(self, config: SemanticConfig):
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError:
            raise SemanticError(
                "dependency_missing", "Install career-scout-mcp[semantic]."
            ) from None

        with _model_directory(config.directory) as fd:
            model = _verified_artifact(fd, "model_quantized.onnx")
            tokenizer = _verified_artifact(fd, "tokenizer.json")
        try:
            ort.disable_telemetry_events()
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = config.threads
            opts.inter_op_num_threads = 1
            opts.use_deterministic_compute = True
            self.session = ort.InferenceSession(
                model, opts, providers=["CPUExecutionProvider"]
            )
            self.tokenizer = Tokenizer.from_str(tokenizer.decode("utf-8"))
            self.tokenizer.enable_truncation(max_length=config.input_tokens)
            self.tokenizer.enable_padding()
        except Exception:  # noqa: BLE001 - native libraries expose several error types
            raise SemanticError(
                "model_load_failed",
                "The pinned model could not initialize on this CPU.",
            ) from None
        self.np = np
        self.config = config

    def embed(self, texts: list[str], *, query: bool = False):
        if not 1 <= len(texts) <= self.config.batch_size:
            raise SemanticError("input_limit", "Invalid embedding batch size.")
        prefix = QUERY_PREFIX if query else ""
        with _inference_slot():
            try:
                encoded = self.tokenizer.encode_batch(
                    [prefix + text[:MAX_TEXT] for text in texts]
                )
                output = self.session.run(
                    ["last_hidden_state"],
                    {
                        "input_ids": self.np.asarray(
                            [e.ids for e in encoded], dtype="int64"
                        ),
                        "attention_mask": self.np.asarray(
                            [e.attention_mask for e in encoded], dtype="int64"
                        ),
                        "token_type_ids": self.np.asarray(
                            [e.type_ids for e in encoded], dtype="int64"
                        ),
                    },
                )[0][:, 0, :]
                return output
            except Exception:  # noqa: BLE001 - native libraries expose several error types
                raise SemanticError(
                    "inference_failed", "Local embedding inference failed."
                ) from None


def get_backend(config: SemanticConfig) -> EmbeddingBackend:
    global _BACKEND
    if not config.enabled:
        raise SemanticError(
            "disabled", "Set CAREER_SCOUT_SEMANTIC=1 to enable local inference."
        )
    with _inference_slot():
        if _BACKEND is None or _BACKEND[0] != config:
            _BACKEND = (config, OnnxBackend(config))
        return _BACKEND[1]
