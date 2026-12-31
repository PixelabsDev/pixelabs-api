"""On-demand Telegram TinyASR inference service for PixelAbs API.

Designed for a low-RAM (~2 GB) Linux VPS:
- Zero models are bundled or pre-downloaded on disk or in Docker.
- Language packs (~30-39 MB .tzf.gz) are fetched on demand from GitHub
  into TINYASR_CACHE_DIR (default /tmp/pixelabs-tinyasr), gunzipped to .tzf,
  and streamed into memory with tinyasr_load_file().
- Concurrent requests for the same pack share a single download (single-flight).
- At most ONE model is kept loaded in RAM at a time; switching languages frees
  the previous model first.
- An idle cleanup task unloads the model from RAM and deletes temporary model
  files after TINYASR_IDLE_TIMEOUT_SECS (default 600s / 10 min).
- Audio uploads and decoded PCM temp files are deleted immediately after each
  request.

Audio preprocessing matches Telegram TinyASR's exact contract (include/tinyasr.h):
- 16 kHz, mono (1 channel), 32-bit float little-endian PCM clamped to [-1.0, 1.0].
  TinyASR computes Kaldi 80-bin log-mel filterbanks internally.
"""

from __future__ import annotations

import array
import asyncio
import ctypes
import gc
import gzip
import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import HTTPException

logger = logging.getLogger("pixelabs.asr")

SAMPLE_RATE = 16000
CHANNELS = 1
BYTES_PER_SAMPLE = 4  # float32
CHUNK_SAMPLES = SAMPLE_RATE * 5  # 5 seconds (~320 KB) per push
MAX_DOWNLOAD_BYTES = 120 * 1024 * 1024  # hard safety cap for remote model fetch
DOWNLOAD_CHUNK_BYTES = 256 * 1024


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("Invalid integer for %s=%r; using default %d", name, raw, default)
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _load_registry() -> dict[str, Any]:
    path = Path(os.environ.get("TINYASR_CONFIG_PATH") or (Path(__file__).with_name("asr_languages.json")))
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data


def _join_words(words: list[dict[str, Any]]) -> str:
    """Format TinyASR word entries into plain text (matching upstream web/index.html)."""
    parts: list[str] = []
    prev_was_break = True
    for w in words:
        tok = str(w.get("text", ""))
        if not tok:
            continue
        if tok in ("\n", "\n\n"):
            parts.append(tok)
            prev_was_break = True
            continue
        if not prev_was_break and not w.get("join"):
            parts.append(" ")
        parts.append(tok)
        prev_was_break = False
    return "".join(parts).strip()


def _clamp_f32_chunk(samples: array.array) -> None:
    """Clamp float32 samples in-place to [-1.0, 1.0], replacing NaN/Inf with 0.0."""
    for i, val in enumerate(samples):
        if not math.isfinite(val):
            samples[i] = 0.0
        elif val > 1.0:
            samples[i] = 1.0
        elif val < -1.0:
            samples[i] = -1.0


def _ensure_http_url(url: str) -> str:
    if not (url.startswith("https://") or url.startswith("http://")):
        raise ValueError(f"Unsupported model URL scheme: {url!r}")
    return url


def _download_and_prepare_sync(
    url: str,
    dest_path: Path,
    timeout_s: int,
    expected_sha256: str | None = None,
) -> int:
    """Download a model file (optionally gzipped) to dest_path atomically.

    Streams directly to disk so a ~35 MB pack never sits in Python RAM.
    """
    _ensure_http_url(url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dl = dest_path.with_name(dest_path.name + ".dl.part")
    tmp_out = dest_path.with_name(dest_path.name + ".out.part")
    hasher = hashlib.sha256() if expected_sha256 else None
    downloaded = 0

    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "PixelAbs-API-TinyASR/1.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"HTTP {status} fetching {dest_path.name}")
            cl_raw = resp.headers.get("Content-Length")
            if cl_raw:
                try:
                    cl = int(cl_raw)
                    if cl > MAX_DOWNLOAD_BYTES:
                        raise RuntimeError(f"Model download exceeds safety limit ({cl} bytes)")
                except ValueError:
                    pass
            with tmp_dl.open("wb") as out:
                while True:
                    chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_DOWNLOAD_BYTES:
                        raise RuntimeError("Model download exceeded safety limit")
                    if hasher is not None:
                        hasher.update(chunk)
                    out.write(chunk)

        if hasher is not None and expected_sha256:
            actual = hasher.hexdigest().lower()
            if actual != expected_sha256.lower():
                raise RuntimeError(
                    f"Checksum mismatch for {dest_path.name}: expected {expected_sha256[:12]}, got {actual[:12]}"
                )

        # Peek magic bytes: unpack if gzip-compressed, otherwise move straight into place.
        with tmp_dl.open("rb") as fh:
            magic = fh.read(2)

        if magic == b"\x1f\x8b":
            with gzip.open(tmp_dl, "rb") as gz, tmp_out.open("wb") as plain:
                shutil.copyfileobj(gz, plain, length=DOWNLOAD_CHUNK_BYTES)
            os.replace(tmp_out, dest_path)
            tmp_dl.unlink(missing_ok=True)
        else:
            os.replace(tmp_dl, dest_path)

        return downloaded
    except BaseException:
        tmp_dl.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)
        raise


class _TinyAsrLib:
    """Thin ctypes wrapper around Apache-2.0 libtinyasr.so (include/tinyasr.h)."""

    def __init__(self, lib_path: str):
        self.lib_path = lib_path
        lib = ctypes.CDLL(lib_path)

        lib.tinyasr_version.argtypes = []
        lib.tinyasr_version.restype = ctypes.c_uint32

        lib.tinyasr_load_file.argtypes = [
            ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t
        ]
        lib.tinyasr_load_file.restype = ctypes.c_void_p

        lib.tinyasr_set_para_file.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t
        ]
        lib.tinyasr_set_para_file.restype = ctypes.c_int

        lib.tinyasr_set_threads.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.tinyasr_set_threads.restype = None

        lib.tinyasr_free.argtypes = [ctypes.c_void_p]
        lib.tinyasr_free.restype = None

        lib.tinyasr_file_new.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t
        ]
        lib.tinyasr_file_new.restype = ctypes.c_void_p

        lib.tinyasr_file_push.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_size_t
        ]
        lib.tinyasr_file_push.restype = None

        lib.tinyasr_file_finish.argtypes = [ctypes.c_void_p]
        lib.tinyasr_file_finish.restype = None

        lib.tinyasr_file_next.argtypes = [ctypes.c_void_p]
        lib.tinyasr_file_next.restype = ctypes.c_char_p

        lib.tinyasr_file_lang.argtypes = [ctypes.c_void_p]
        lib.tinyasr_file_lang.restype = ctypes.c_char_p

        lib.tinyasr_file_free.argtypes = [ctypes.c_void_p]
        lib.tinyasr_file_free.restype = None

        self.lib = lib
        self.version = int(lib.tinyasr_version())


class TinyAsrManager:
    """Manages on-demand model fetching, single-model RAM caching, and idle cleanup."""

    def __init__(self) -> None:
        self.registry = _load_registry()
        self.languages: list[dict[str, Any]] = list(self.registry["languages"])
        self.lang_map: dict[str, dict[str, Any]] = {
            item["code"].lower(): item for item in self.languages
        }

        base_override = os.environ.get("TINYASR_MODEL_BASE_URL", "").strip().rstrip("/")
        self.base_url: str = base_override or str(self.registry["baseUrl"]).rstrip("/")

        self.cache_dir = Path(os.environ.get("TINYASR_CACHE_DIR", "/tmp/pixelabs-tinyasr"))
        self.lib_path = os.environ.get("TINYASR_LIB_PATH", "/usr/local/lib/libtinyasr.so")
        self.ffmpeg_bin = os.environ.get("FFMPEG_BIN", "ffmpeg")

        self.idle_timeout_s = _env_int("TINYASR_IDLE_TIMEOUT_SECS", 600, minimum=5)
        default_interval = min(60, max(5, self.idle_timeout_s // 4))
        self.cleanup_interval_s = _env_int("TINYASR_CLEANUP_INTERVAL_SECS", default_interval, minimum=1)
        self.download_timeout_s = _env_int("TINYASR_DOWNLOAD_TIMEOUT_SECS", 120, minimum=10)
        self.max_audio_bytes = _env_int("TINYASR_MAX_AUDIO_BYTES", 25 * 1024 * 1024, minimum=1024)
        self.max_audio_secs = _env_int("TINYASR_MAX_AUDIO_SECS", 900, minimum=5)
        self.inference_timeout_s = _env_int("TINYASR_INFERENCE_TIMEOUT_SECS", 180, minimum=10)
        self.threads = _env_int("TINYASR_THREADS", 2, minimum=1)
        self.beam = _env_int("TINYASR_BEAM", 4, minimum=1)
        self.use_para = _env_bool("TINYASR_USE_PARA", True)

        self._lib: _TinyAsrLib | None = None
        self._lib_error: str | None = None
        self._lib_checked = False

        # Download single-flight locks keyed by archive filename.
        self._dl_locks_guard = asyncio.Lock()
        self._dl_locks: dict[str, asyncio.Lock] = {}

        # Model lifecycle lock (protects RAM pointer + active request counter).
        self._state_lock = threading.Lock()
        self._model_ptr: int | None = None
        self._loaded_pack: str | None = None
        self._last_used: float = 0.0
        self._active_requests: int = 0

        self._cleanup_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None

    def model_url(self, archive_file: str) -> str:
        return f"{self.base_url}/{archive_file}"

    def _get_lib(self) -> _TinyAsrLib:
        if not self._lib_checked:
            self._lib_checked = True
            if not Path(self.lib_path).is_file():
                self._lib_error = f"libtinyasr library not found at {self.lib_path}"
            else:
                try:
                    self._lib = _TinyAsrLib(self.lib_path)
                    logger.info("Loaded TinyASR library %s (API v%d)", self.lib_path, self._lib.version)
                except OSError as exc:
                    self._lib_error = f"Failed to load {self.lib_path}: {exc}"
        if self._lib is None:
            raise HTTPException(503, self._lib_error or "TinyASR runtime unavailable on this server")
        return self._lib

    def health(self) -> dict[str, Any]:
        lib_exists = Path(self.lib_path).is_file()
        cached_files = []
        if self.cache_dir.exists():
            cached_files = sorted(
                p.name for p in self.cache_dir.iterdir()
                if p.is_file() and not p.name.endswith(".part")
            )
        with self._state_lock:
            loaded_pack = self._loaded_pack
            last_used = self._last_used
            active = self._active_requests
        return {
            "available": lib_exists and (self._lib_error is None),
            "loaded_pack": loaded_pack,
            "active_requests": active,
            "cached_files": cached_files,
            "idle_timeout_s": self.idle_timeout_s,
            "idle_for_s": int(time.monotonic() - last_used) if last_used > 0 else None,
            "max_audio_bytes": self.max_audio_bytes,
            "max_audio_secs": self.max_audio_secs,
        }

    def list_languages(self) -> dict[str, Any]:
        with self._state_lock:
            loaded_pack = self._loaded_pack
        langs = []
        for item in self.languages:
            langs.append({
                "code": item["code"],
                "name": item["name"],
                "modelFile": item["modelFile"],
                "archiveFile": item["archiveFile"],
                "sizeMb": item["sizeMb"],
                "sizeBytes": item["sizeBytes"],
                "url": self.model_url(item["archiveFile"]),
                "loadedOnServer": item["modelFile"] == loaded_pack,
            })
        return {
            "ok": True,
            "sampleRate": SAMPLE_RATE,
            "channels": CHANNELS,
            "maxAudioBytes": self.max_audio_bytes,
            "maxAudioSecs": self.max_audio_secs,
            "idleTimeoutSecs": self.idle_timeout_s,
            "languages": langs,
        }

    def resolve_language(self, language: str) -> dict[str, Any]:
        code = (language or "").strip().lower()
        if not code:
            raise HTTPException(400, "language is required")
        entry = self.lang_map.get(code)
        if entry is None:
            raise HTTPException(400, f"unsupported language '{language}'")
        return entry

    async def _get_dl_lock(self, key: str) -> asyncio.Lock:
        async with self._dl_locks_guard:
            lock = self._dl_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._dl_locks[key] = lock
            return lock

    async def _ensure_file(
        self,
        archive_file: str,
        dest_file: str,
        expected_sha256: str | None = None,
    ) -> tuple[Path, bool]:
        """Ensure dest_file exists in cache_dir using single-flight downloading.

        Returns (path, was_downloaded).
        """
        dest_path = self.cache_dir / dest_file
        if dest_path.is_file() and dest_path.stat().st_size > 0:
            return dest_path, False

        lock = await self._get_dl_lock(archive_file)
        async with lock:
            if dest_path.is_file() and dest_path.stat().st_size > 0:
                return dest_path, False
            url = self.model_url(archive_file)
            logger.info("Fetching TinyASR asset %s from %s", archive_file, url)
            try:
                await asyncio.to_thread(
                    _download_and_prepare_sync,
                    url,
                    dest_path,
                    self.download_timeout_s,
                    expected_sha256,
                )
            except (urllib.error.URLError, TimeoutError) as exc:
                logger.warning("Download failed for %s: %s", archive_file, exc)
                raise HTTPException(
                    502,
                    f"Failed to download speech model '{archive_file}' from remote host. Please retry.",
                )
            except Exception as exc:
                logger.warning("Model preparation failed for %s: %s", archive_file, exc)
                raise HTTPException(
                    502,
                    f"Could not prepare speech model '{archive_file}': {exc}",
                )
            return dest_path, True

    def _unload_model_locked(self) -> bool:
        """Free the currently loaded model from RAM (caller holds _state_lock)."""
        ptr = self._model_ptr
        self._model_ptr = None
        self._loaded_pack = None
        if ptr is not None and self._lib is not None:
            try:
                self._lib.lib.tinyasr_free(ctypes.c_void_p(ptr))
            except Exception:
                logger.exception("Error while freeing TinyASR model")
            gc.collect()
            return True
        return False

    def _load_model_sync(self, pack_file: str, asr_path: Path, vad_path: Path, para_path: Path | None) -> None:
        lib = self._get_lib()
        with self._state_lock:
            if self._loaded_pack == pack_file and self._model_ptr is not None:
                self._last_used = time.monotonic()
                return
            # Enforce at most ONE model loaded in RAM at any moment.
            self._unload_model_locked()

            err_buf = ctypes.create_string_buffer(512)
            ptr = lib.lib.tinyasr_load_file(
                os.fsencode(asr_path),
                os.fsencode(vad_path),
                err_buf,
                len(err_buf),
            )
            if not ptr:
                reason = err_buf.value.decode("utf-8", "replace") or f"failed to load {pack_file}"
                raise HTTPException(500, f"Could not load speech model: {reason}")

            if para_path is not None and para_path.is_file():
                para_err = ctypes.create_string_buffer(256)
                ok = lib.lib.tinyasr_set_para_file(
                    ctypes.c_void_p(ptr), os.fsencode(para_path), para_err, len(para_err)
                )
                if not ok:
                    logger.warning("tinypar load skipped: %s", para_err.value.decode("utf-8", "replace"))

            lib.lib.tinyasr_set_threads(ctypes.c_void_p(ptr), self.threads)
            self._model_ptr = int(ptr)
            self._loaded_pack = pack_file
            self._last_used = time.monotonic()
            logger.info("Loaded TinyASR pack %s into RAM (threads=%d)", pack_file, self.threads)

    def _convert_to_pcm_f32(self, src_path: Path, pcm_path: Path) -> float:
        """Convert any audio/video file to TinyASR's exact 16 kHz mono float32 LE format."""
        cmd = [
            self.ffmpeg_bin,
            "-hide_banner", "-loglevel", "error",
            "-y", "-i", str(src_path),
            "-vn", "-sn", "-dn",
            "-ac", str(CHANNELS),
            "-ar", str(SAMPLE_RATE),
            "-f", "f32le",
            "-acodec", "pcm_f32le",
            str(pcm_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=self.inference_timeout_s)
        except FileNotFoundError:
            raise HTTPException(503, "ffmpeg not installed on server")
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "Audio decoding timed out — try a shorter clip")
        if proc.returncode != 0:
            tail = proc.stderr.decode("utf-8", "ignore")[-240:].replace("\n", " ").strip()
            raise HTTPException(400, f"Could not decode audio file: {tail or 'unsupported format'}")

        size_bytes = pcm_path.stat().st_size if pcm_path.exists() else 0
        if size_bytes < BYTES_PER_SAMPLE:
            raise HTTPException(400, "Audio file contains no decodable audio samples")

        duration_s = size_bytes / (SAMPLE_RATE * BYTES_PER_SAMPLE)
        if duration_s > self.max_audio_secs:
            mins = self.max_audio_secs // 60
            raise HTTPException(413, f"Audio too long (max {mins} minutes)")
        return duration_s

    def _transcribe_pcm_sync(self, lang_code: str, pcm_path: Path, duration_s: float) -> tuple[list[dict[str, Any]], str]:
        lib = self._get_lib()
        with self._state_lock:
            ptr = self._model_ptr
            if ptr is None:
                raise HTTPException(500, "Speech model is not loaded")
            model_c = ctypes.c_void_p(ptr)

        err_buf = ctypes.create_string_buffer(512)
        f_ptr = lib.lib.tinyasr_file_new(
            model_c,
            lang_code.encode("utf-8"),
            self.beam,
            err_buf,
            len(err_buf),
        )
        if not f_ptr:
            reason = err_buf.value.decode("utf-8", "replace") or f"could not initialize '{lang_code}'"
            raise HTTPException(400, f"Speech recognition error: {reason}")

        words: list[dict[str, Any]] = []
        deadline = time.monotonic() + self.inference_timeout_s
        try:
            def drain() -> None:
                while True:
                    raw = lib.lib.tinyasr_file_next(f_ptr)
                    if not raw:
                        break
                    chunk_words = json.loads(raw.decode("utf-8"))
                    if isinstance(chunk_words, list):
                        words.extend(chunk_words)

            chunk_bytes = CHUNK_SAMPLES * BYTES_PER_SAMPLE
            with pcm_path.open("rb") as fh:
                while True:
                    if time.monotonic() > deadline:
                        raise HTTPException(504, "Transcription timed out — try a shorter clip")
                    data = fh.read(chunk_bytes)
                    if not data:
                        break
                    usable = (len(data) // BYTES_PER_SAMPLE) * BYTES_PER_SAMPLE
                    if usable == 0:
                        break
                    samples = array.array("f")
                    samples.frombytes(data[:usable])
                    _clamp_f32_chunk(samples)
                    addr, count = samples.buffer_info()
                    buf_ptr = ctypes.cast(addr, ctypes.POINTER(ctypes.c_float))
                    lib.lib.tinyasr_file_push(f_ptr, buf_ptr, count)
                    drain()

            lib.lib.tinyasr_file_finish(f_ptr)
            drain()
            resolved_raw = lib.lib.tinyasr_file_lang(f_ptr)
            resolved_lang = resolved_raw.decode("utf-8") if resolved_raw else lang_code
        finally:
            lib.lib.tinyasr_file_free(f_ptr)

        return words, resolved_lang

    async def transcribe_file(self, src_path: Path, language: str) -> dict[str, Any]:
        """Transcribe a temp audio file on disk. Caller deletes src_path's directory."""
        entry = self.resolve_language(language)
        # Check native runtime availability before spending bandwidth downloading a model.
        self._get_lib()

        t0 = time.monotonic()
        with self._state_lock:
            self._active_requests += 1
            self._last_used = t0

        pcm_path = src_path.with_name("decoded_16k_mono_f32.pcm")
        try:
            # Fetch model + VAD (+ optional tinypar) in parallel; single-flight per file.
            vad_info = self.registry["vad"]
            tasks = [
                self._ensure_file(entry["archiveFile"], entry["modelFile"]),
                self._ensure_file(
                    vad_info["archiveFile"], vad_info["file"], vad_info.get("sha256")
                ),
            ]
            para_info = self.registry.get("para")
            if self.use_para and para_info:
                tasks.append(
                    self._ensure_file(
                        para_info["archiveFile"], para_info["file"], para_info.get("sha256")
                    )
                )

            results = await asyncio.gather(*tasks, return_exceptions=True)
            asr_res, vad_res = results[0], results[1]
            if isinstance(asr_res, BaseException):
                raise asr_res
            if isinstance(vad_res, BaseException):
                raise vad_res
            asr_path, asr_downloaded = asr_res
            vad_path, vad_downloaded = vad_res

            para_path: Path | None = None
            if len(results) > 2:
                if isinstance(results[2], BaseException):
                    logger.warning("Optional tinypar unavailable; continuing without paragraphs: %s", results[2])
                else:
                    para_path = results[2][0]

            # Load (or reuse) the single in-RAM model.
            await asyncio.to_thread(
                self._load_model_sync, entry["modelFile"], asr_path, vad_path, para_path
            )

            # Preprocess audio to exact 16 kHz mono float32 [-1, 1].
            duration_s = await asyncio.to_thread(self._convert_to_pcm_f32, src_path, pcm_path)

            # Run streaming chunked transcription with bounded RAM.
            words, resolved_lang = await asyncio.to_thread(
                self._transcribe_pcm_sync, entry["code"], pcm_path, duration_s
            )
            elapsed_s = time.monotonic() - t0
            text = _join_words(words)

            return {
                "ok": True,
                "language": resolved_lang,
                "languageName": entry["name"],
                "modelPack": entry["modelFile"],
                "text": text,
                "words": words,
                "duration_s": round(duration_s, 3),
                "processing_ms": int(round(elapsed_s * 1000)),
                "rtf": round(elapsed_s / duration_s, 4) if duration_s > 0 else 0.0,
                "downloadedModel": bool(asr_downloaded or vad_downloaded),
                "sampleRate": SAMPLE_RATE,
                "channels": CHANNELS,
            }
        finally:
            pcm_path.unlink(missing_ok=True)
            with self._state_lock:
                self._active_requests = max(0, self._active_requests - 1)
                self._last_used = time.monotonic()

    def cleanup_if_idle(self, force: bool = False) -> bool:
        """Unload model from RAM and delete temp model files if idle past timeout."""
        with self._state_lock:
            if self._active_requests > 0 and not force:
                return False
            if not force:
                if self._last_used <= 0:
                    if not self.cache_dir.exists() or not any(self.cache_dir.iterdir()):
                        return False
                elif (time.monotonic() - self._last_used) < self.idle_timeout_s:
                    return False
            unloaded = self._unload_model_locked()
            self._last_used = 0.0

        removed_dir = False
        if self.cache_dir.exists():
            try:
                shutil.rmtree(self.cache_dir, ignore_errors=False)
                removed_dir = True
            except OSError as exc:
                logger.warning("Failed removing TinyASR cache dir %s: %s", self.cache_dir, exc)
        if unloaded or removed_dir:
            logger.info("TinyASR idle cleanup complete (unloaded=%s, removed_cache=%s)", unloaded, removed_dir)
        return unloaded or removed_dir

    async def _cleanup_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cleanup_interval_s)
                break
            except asyncio.TimeoutError:
                await asyncio.to_thread(self.cleanup_if_idle, False)

    def start_background_cleanup(self) -> None:
        if self._cleanup_task is not None and not self._cleanup_task.done():
            return
        self._stop_event = asyncio.Event()
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def stop_background_cleanup(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._cleanup_task is not None:
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None
        await asyncio.to_thread(self.cleanup_if_idle, True)


asr_manager = TinyAsrManager()
