"""Seek-accurate Opus preview copies of editor audio (services/preview_audio.py)."""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest
from app.services.preview_audio import ensure_preview

ffmpeg_missing = shutil.which('ffmpeg') is None or shutil.which('ffprobe') is None
pytestmark = pytest.mark.skipif(ffmpeg_missing, reason='ffmpeg/ffprobe not installed')


def _make_vorbis(path, seconds=3.0, freq=440):
    subprocess.run(
        [
            'ffmpeg',
            '-y',
            '-f',
            'lavfi',
            '-i',
            f'sine=frequency={freq}:r=44100',
            '-t',
            str(seconds),
            '-c:a',
            'libvorbis',
            str(path),
        ],
        capture_output=True,
        check=True,
    )


def _probe(path):
    out = subprocess.run(
        [
            'ffprobe',
            '-v',
            'error',
            '-select_streams',
            'a:0',
            '-show_entries',
            'stream=codec_name:format=duration,format_name',
            '-of',
            'default=nw=1',
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return dict(line.split('=', 1) for line in out.split())


def test_builds_ogg_opus_copy_outside_source_folder(tmp_path):
    src_dir = tmp_path / 'beatmap'
    src_dir.mkdir()
    src = src_dir / 'song.ogg'
    _make_vorbis(src)
    cache = tmp_path / 'preview-audio'

    out = ensure_preview(src, cache)

    assert out is not None and out.parent == cache
    info = _probe(out)
    assert info['codec_name'] == 'opus'
    assert info['format_name'] == 'ogg'
    assert abs(float(info['duration']) - float(_probe(src)['duration'])) < 0.01
    # Nothing is added to the source folder (it gets zipped and published).
    assert sorted(p.name for p in src_dir.iterdir()) == ['song.ogg']


def test_reuses_cached_copy_until_source_changes(tmp_path):
    src = tmp_path / 'song.ogg'
    _make_vorbis(src, seconds=3.0)
    cache = tmp_path / 'preview-audio'

    first = ensure_preview(src, cache)
    mtime = first.stat().st_mtime_ns
    assert ensure_preview(src, cache) == first
    assert first.stat().st_mtime_ns == mtime  # not rebuilt

    # Replace the source with a shorter file but keep its old mtime, like a
    # shutil.copy2 of an older file would: still detected via size.
    st = src.stat()
    _make_vorbis(src, seconds=1.5, freq=880)
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))

    second = ensure_preview(src, cache)
    assert second == first
    assert abs(float(_probe(second)['duration']) - 1.5) < 0.05


def test_non_audio_and_broken_files_fall_back(tmp_path):
    cache = tmp_path / 'preview-audio'
    chart = tmp_path / 'notes.chart'
    chart.write_text('[Song]\n{\n}\n')
    assert ensure_preview(chart, cache) is None

    broken = tmp_path / 'song.ogg'
    broken.write_bytes(b'not audio at all')
    assert ensure_preview(broken, cache) is None
    # No half-written temp files left behind.
    assert not cache.exists() or not any(p.suffix == '.tmp' for p in cache.iterdir())
