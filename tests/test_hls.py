import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tv_cast import hls, media

PROBE = media.Probe(3600, media.WEBM_FORMAT, "h264", "High", "yuv420p", 1920, 1080,
                    audio=[media.Track(1, "aac", channels=2, default=True)])
SEGMENTS = "#EXTM3U\\n" + "#EXTINF:6.0,\\nseg.ts\\n" * 5


def film(script: str) -> hls.Film:
    """ffmpeg replaced by a script that runs where ffmpeg would write."""
    f = hls.Film(media.Item("1", Path("/m/a.mkv"), "a.mkv", 1, 0.0), PROBE, "remux", None, 0.0)
    f.cmd = [sys.executable, "-c", script]
    return f


def run(f: hls.Film):
    f.start()
    for p in f._procs:
        p.wait()


def test_film_is_ready_with_segments_and_cleans_up():
    f = film(f"import time; open('index.m3u8', 'w').write('{SEGMENTS}'); time.sleep(30)")
    f.start()
    try:
        assert f.wait_ready(timeout=10, every=0.02)
        assert hls.ENDLIST not in f.text("index.m3u8")
    finally:
        f.stop()
    assert not f.dir.exists() and not f.alive


def test_a_short_film_is_ready_with_a_single_segment():
    f = film("open('index.m3u8', 'w').write('#EXTINF:2.0,\\nseg0.ts\\n#EXT-X-ENDLIST\\n')")
    run(f)
    assert f.wait_ready(timeout=1)


def test_failed_ffmpeg_is_reported_at_once(caplog):
    f = film("import sys; sys.exit('bad file')")
    run(f)
    with pytest.raises(RuntimeError, match="ffmpeg"):
        f.wait_ready(timeout=10)
    assert "bad file" in caplog.text


def test_playlist_of_a_crashed_ffmpeg_gets_an_end():
    f = film(f"open('index.m3u8', 'w').write('{SEGMENTS}'); raise SystemExit(1)")
    run(f)
    assert f.text("index.m3u8").endswith("#EXT-X-ENDLIST\n")


def test_covers_stays_behind_the_edge_until_the_end_is_known():
    f = film(f"open('index.m3u8', 'w').write('{SEGMENTS}')")
    f._procs = [SimpleNamespace(poll=lambda: None)]
    f.playlist.write_text("#EXTINF:6.0,\nseg.ts\n" * 5)
    assert f.covers(0) and f.covers(10) and not f.covers(11) and not f.covers(-1)
    with f.playlist.open("a") as p:
        p.write("#EXT-X-ENDLIST\n")
    assert f.covers(30) and not f.covers(31)


def test_film_needs_room_on_the_disk(monkeypatch):
    monkeypatch.setattr(hls.shutil, "disk_usage", lambda p: SimpleNamespace(free=1000))
    with pytest.raises(RuntimeError, match="мало места"):
        film("")
    assert list(hls.settings.cache_dir.iterdir()) == []


def test_clean_up_removes_only_what_a_dead_server_left():
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    cache = hls.settings.cache_dir
    names = [f"{dead.pid}-old", f"{os.getpid()}-mine", "notes"]
    for name in names:
        (cache / name).mkdir(parents=True)
    hls.clean_up()
    assert sorted(p.name for p in cache.iterdir()) == sorted(names[1:])
