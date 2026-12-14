"""Router surface for the editors' seek-accurate audio: ``?preview=1`` on the
track-stem and beatmap-file endpoints serves an Ogg Opus copy; without it the
original Vorbis file is served unchanged."""

from __future__ import annotations

import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

ffmpeg_missing = shutil.which('ffmpeg') is None or shutil.which('ffprobe') is None
pytestmark = pytest.mark.skipif(ffmpeg_missing, reason='ffmpeg/ffprobe not installed')


@pytest.fixture(autouse=True)
def _bypass_auth():
    from app.main import app
    from app.routers.auth import require_auth

    app.dependency_overrides[require_auth] = lambda: None
    yield
    app.dependency_overrides.pop(require_auth, None)


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    from app.config import settings
    from app.services import tracks as tracks_mod

    upload_dir = tmp_path / 'uploads'
    tracks_dir = upload_dir / '_tracks'
    tracks_dir.mkdir(parents=True)
    monkeypatch.setattr(settings, 'upload_dir', str(upload_dir))
    monkeypatch.setattr(tracks_mod, 'TRACKS_DIR', tracks_dir)
    return upload_dir


@pytest.fixture
def client(upload_dir):
    from app.main import app

    return TestClient(app)


def _vorbis(path):
    subprocess.run(
        ['ffmpeg', '-y', '-f', 'lavfi', '-i', 'sine=frequency=440:r=44100', '-t', '2', '-c:a', 'libvorbis', str(path)],
        capture_output=True,
        check=True,
    )


@pytest.fixture
def track(client):
    from app.services import tracks as tracks_mod

    t = tracks_mod.Track(
        id='prevtrk',
        name='Preview',
        created_at=0.0,
        output_format='ogg',
        stems={'song': 'song.ogg'},
        beatmaps=[{'id': 'bm1', 'stem': 'song'}],
    )
    t.stems_dir.mkdir(parents=True)
    _vorbis(t.stems_dir / 'song.ogg')
    bm_dir = t.beatmaps_dir / 'bm1'
    bm_dir.mkdir(parents=True)
    _vorbis(bm_dir / 'song.ogg')
    (bm_dir / 'notes.chart').write_text('[Song]\n{\n}\n')
    t.save()
    return t


def _codec(tmp_path, data):
    p = tmp_path / 'resp.bin'
    p.write_bytes(data)
    return subprocess.run(
        [
            'ffprobe',
            '-v',
            'error',
            '-select_streams',
            'a:0',
            '-show_entries',
            'stream=codec_name',
            '-of',
            'default=nw=1:nk=1',
            str(p),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize(
    'url',
    [
        '/api/tracks/prevtrk/stems/song',
        '/api/tracks/prevtrk/beatmaps/bm1/download/song.ogg',
    ],
)
def test_preview_serves_opus_and_default_is_unchanged(client, track, upload_dir, tmp_path, url):
    plain = client.get(url)
    assert plain.status_code == 200
    assert _codec(tmp_path, plain.content) == 'vorbis'

    prev = client.get(url + '?preview=1')
    assert prev.status_code == 200
    assert prev.headers['content-type'].startswith('audio/ogg')
    assert _codec(tmp_path, prev.content) == 'opus'
    assert any((upload_dir / 'preview-audio').glob('*.opus'))
    # The beatmap folder (zipped/published wholesale) gains nothing.
    assert sorted(p.name for p in (track.beatmaps_dir / 'bm1').iterdir()) == ['notes.chart', 'song.ogg']


def test_preview_on_non_audio_file_serves_original(client, track):
    r = client.get('/api/tracks/prevtrk/beatmaps/bm1/download/notes.chart?preview=1')
    assert r.status_code == 200
    assert r.text.startswith('[Song]')
