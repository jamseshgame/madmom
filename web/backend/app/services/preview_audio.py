"""Seek-accurate preview copies of the audio the editors play.

The game wants ``song.ogg`` (and the stems) as Ogg *Vorbis*, but Chromium
seeks inaccurately inside Vorbis: after ``audio.currentTime = x`` the sound it
plays usually starts ~26 ms away from ``x``, and often 150-450 ms away. Played
from the top the two agree, so the editor highway (driven by ``currentTime``)
only drifts from the music after a skip, and stays off until the next one.

Ogg *Opus* stores its decoder pre-roll explicitly, and Chromium lands on the
exact sample. So the editors play an Opus transcode of the same audio, built
on first request and cached under ``<upload_dir>/preview-audio``. It lives
outside the beatmap and stem folders on purpose: those folders are zipped and
published wholesale, and the preview must never ship to the game.

A cache entry is keyed by the source's path and remembers the source's size
and mtime, so cropping or replacing the source rebuilds the preview.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import threading
from pathlib import Path

log = logging.getLogger(__name__)

PREVIEW_MEDIA_TYPE = 'audio/ogg'
PREVIEW_BITRATE = '160k'
AUDIO_SUFFIXES = {'.ogg', '.opus', '.mp3', '.wav', '.flac', '.m4a', '.aac', '.wma'}

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _signature(src: Path) -> str:
    st = src.stat()
    return f'{st.st_size}:{st.st_mtime_ns}'


def _paths(src: Path, cache_dir: Path) -> tuple[str, Path, Path]:
    key = hashlib.sha1(str(src.resolve()).encode('utf-8')).hexdigest()[:24]
    return key, cache_dir / f'{key}.opus', cache_dir / f'{key}.src'


def _is_fresh(preview: Path, sig_file: Path, sig: str) -> bool:
    try:
        return preview.is_file() and preview.stat().st_size > 0 and sig_file.read_text() == sig
    except OSError:
        return False


def ensure_preview(src: Path, cache_dir: Path) -> Path | None:
    """Return an up-to-date Ogg Opus copy of ``src``, building it if needed.

    Returns ``None`` when ``src`` isn't audio or the transcode fails, so the
    caller can fall back to serving the original file. Blocking (runs ffmpeg):
    call it from a worker thread in async code.
    """
    src = Path(src)
    if src.suffix.lower() not in AUDIO_SUFFIXES or not src.is_file():
        return None
    cache_dir = Path(cache_dir)
    key, preview, sig_file = _paths(src, cache_dir)
    sig = _signature(src)
    if _is_fresh(preview, sig_file, sig):
        return preview

    with _lock_for(key):
        sig = _signature(src)
        if _is_fresh(preview, sig_file, sig):
            return preview
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f'{key}.{os.getpid()}.{threading.get_ident()}.tmp'
        cmd = [
            'ffmpeg',
            '-nostdin',
            '-loglevel',
            'error',
            '-y',
            '-i',
            str(src),
            '-map',
            '0:a:0',
            '-vn',
            '-map_metadata',
            '-1',
            '-c:a',
            'libopus',
            '-b:a',
            PREVIEW_BITRATE,
            '-f',
            'opus',
            str(tmp),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            tmp.unlink(missing_ok=True)
            log.warning('preview transcode of %s failed: %s', src, e)
            return None
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            log.warning('preview transcode of %s failed: %s', src, (proc.stderr or '')[-400:])
            return None
        os.replace(tmp, preview)
        sig_file.write_text(sig)
        return preview
