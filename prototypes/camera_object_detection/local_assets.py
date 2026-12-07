"""PROTOTYPE (unqualified Fixture): strictly local model assets and the offline guard.

Only the repository-provisioned files in ``.local-runtime/assets`` (see
``experiments/vision/assets.json``) are ever loaded, and only after their exact size and SHA-256
match. Ultralytics is forced offline before it is imported, and model loading/inference run
under a per-thread network-denial audit hook so no checkpoint or text encoder can be fetched.
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]

YOLOE_MODELS = ("yoloe-26s-seg.pt", "yoloe-26n-seg.pt")
DEFAULT_MODEL = YOLOE_MODELS[0]
HAND_LANDMARKER = "hand_landmarker.task"
# YOLOE-26 text prompts (``text_model: mobileclip2:b`` in yoloe-26-seg.yaml). Provisioned once into
# .local-runtime/assets by hand (see README); optional: without them only visual prompts work.
TEXT_ENCODER = "mobileclip2_b.ts"
CLIP_VOCAB = "bpe_simple_vocab_16e6.txt.gz"
TEXT_ASSETS = (TEXT_ENCODER, CLIP_VOCAB)

# name -> (exact bytes, sha256); the first three mirror experiments/vision/assets.json
ASSETS: dict[str, tuple[int, str]] = {
    "yoloe-26s-seg.pt": (31_072_171, "48f24206bc8680d60cbbfa296b0140da849669b9515058b72f5a945142df0654"),
    "yoloe-26n-seg.pt": (11_710_443, "1741c1f8da3cea47e2c01829c334a50dc0b9bbd05e685b90a3ce84fae32c8c1b"),
    HAND_LANDMARKER: (7_819_105, "fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1"),
    # github.com/ultralytics/assets/releases/download/v8.4.0/mobileclip2_b.ts
    TEXT_ENCODER: (253_794_476, "35d7f213e4d75f38514e4656ad3cb91158bd33e3805d8ac349f23b186f66982f"),
    # github.com/openai/CLIP/blob/main/clip/bpe_simple_vocab_16e6.txt.gz (MIT)
    CLIP_VOCAB: (1_356_917, "924691ac288e54409236115652ad4aa250f48203de50a9e4722a6ecd48d6804a"),
}

NETWORK_EVENTS = frozenset({
    "socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
    "urllib.Request",
})


class AssetError(ValueError):
    """A local model asset is missing or does not match the pinned size and SHA-256."""


def default_assets_dir() -> Path:
    override = os.environ.get("LAF_YOLOE_ASSETS")
    return Path(override) if override else REPO_ROOT / ".local-runtime" / "assets"


def verify_asset(assets_dir: Path, name: str, manifest: dict[str, tuple[int, str]] | None = None) -> Path:
    """Return the asset path after checking its exact size and SHA-256, else raise ``AssetError``."""
    pins = ASSETS if manifest is None else manifest
    if name not in pins:
        raise AssetError(f"'{name}' is not a pinned local asset.")
    size, digest = pins[name]
    path = Path(assets_dir) / name
    try:
        with path.open("rb") as stream:
            actual = os.fstat(stream.fileno()).st_size
            if actual != size:
                raise AssetError(f"{name}: expected {size} bytes, found {actual}.")
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise AssetError(f"{name}: SHA-256 does not match the pinned asset.")
    except OSError as exc:
        raise AssetError(f"{name}: cannot read {path} ({exc.strerror or exc}).") from exc
    return path


@dataclass(frozen=True)
class AssetStatus:
    name: str
    ok: bool
    error: str | None

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "ok": self.ok, "error": self.error}


def check_assets(assets_dir: Path, manifest: dict[str, tuple[int, str]] | None = None) -> dict[str, AssetStatus]:
    pins = ASSETS if manifest is None else manifest
    report: dict[str, AssetStatus] = {}
    for name in pins:
        try:
            verify_asset(assets_dir, name, pins)
            report[name] = AssetStatus(name, True, None)
        except AssetError as exc:
            report[name] = AssetStatus(name, False, str(exc))
    return report


def enforce_offline_env(config_dir: Path | None = None) -> None:
    """Force Ultralytics offline. Must run before ``ultralytics`` is imported."""
    os.environ["YOLO_OFFLINE"] = "true"
    os.environ["YOLO_AUTOINSTALL"] = "false"
    if config_dir is not None and "YOLO_CONFIG_DIR" not in os.environ:
        (config_dir / "Ultralytics").mkdir(parents=True, exist_ok=True)
        os.environ["YOLO_CONFIG_DIR"] = str(config_dir)


class NetworkGuard:
    """Per-thread network denial built on a process audit hook (installed once, never removed).

    Inside ``deny()`` any socket connect / DNS lookup / urllib request raised on *that* thread is
    refused and counted. Other threads (the ESP32-CAM reader, the HTTP server) are unaffected.
    """

    def __init__(self) -> None:
        self._local = threading.local()
        self._lock = threading.Lock()
        self._installed = False
        self._count = 0
        self.attempts: list[str] = []

    def _hook(self, event: str, args: tuple[object, ...]) -> None:
        if event not in NETWORK_EVENTS or not getattr(self._local, "depth", 0):
            return
        detail = f"{event} {args[:2]!r}"[:200]
        with self._lock:
            self._count += 1
            self.attempts.append(detail)
            del self.attempts[:-20]
        raise RuntimeError(f"Network access denied for local models ({event}).")

    def install(self) -> None:
        with self._lock:
            if not self._installed:
                sys.addaudithook(self._hook)
                self._installed = True

    @property
    def attempt_count(self) -> int:
        with self._lock:
            return self._count

    @contextmanager
    def deny(self) -> Iterator[None]:
        self.install()
        self._local.depth = getattr(self._local, "depth", 0) + 1
        try:
            yield
        finally:
            self._local.depth -= 1


GUARD = NetworkGuard()
