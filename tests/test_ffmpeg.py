"""Real ffmpeg on small generated files: a command can look right and still give the TV nothing."""
import re
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tv_cast import app, hls, media, posters
from tv_cast.config import settings


def ffmpeg(*args) -> str:
    return subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
                           *map(str, args)], check=True, capture_output=True, text=True).stdout


VIDEO = ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=20"]
TONE = ["-f", "lavfi", "-i", "sine=d=20"]


@pytest.fixture(scope="session")
def films(tmp_path_factory) -> dict[str, media.Item]:
    d = tmp_path_factory.mktemp("films")
    srt = d / "in.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nearly\n\n"
                   "2\n00:00:10,000 --> 00:00:12,000\nlate\n")
    # B-frames and a keyframe every 2 s, like a usual rip; AC3 first, AAC second.
    ffmpeg(*VIDEO, *TONE, "-i", srt, "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "2:s",
           "-c:v", "libx264", "-g", "50", "-bf", "2", "-pix_fmt", "yuv420p",
           "-c:a:0", "ac3", "-ac:a:0", "6", "-c:a:1", "aac", "-ac:a:1", "2", "-c:s", "srt",
           "-metadata:s:a:0", "language=rus", "-metadata:s:a:1", "language=eng",
           "-metadata:s:s:0", "language=rus", "-disposition:a:0", "default", d / "film.mkv")
    ffmpeg(*VIDEO, *TONE, "-c:v", "libx265", "-x265-params", "log-level=error:keyint=50",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", d / "hevc.ts")
    ffmpeg(*VIDEO, *TONE, "-c:v", "mpeg4", "-c:a", "ac3", d / "old.avi")
    (d / "broken.mkv").write_bytes(b"not a film" * 1000)
    return {p.stem: media.Item(p.stem, p, p.name, p.stat().st_size, p.stat().st_mtime)
            for p in d.iterdir() if p.suffix in media.VIDEO_EXT}


@pytest.fixture(autouse=True)
def library(films, monkeypatch, tmp_path):
    monkeypatch.setattr(media, "_library", films)
    # The GPU differs from machine to machine, and CI has none.
    monkeypatch.setattr(media, "settings", replace(settings, vaapi_device="/nonexistent"))
    monkeypatch.setattr(posters, "settings", replace(settings, state_dir=tmp_path / "state"))


@pytest.fixture
def cast_to(monkeypatch, tmp_path):
    """Prepares a film and downloads it the way a TV does, from the URL it is given."""
    made = []

    def run(item, mode, audio=None, start=0.0) -> Path:
        relay = hls.Film(item, media.probe(item), mode, audio, start)
        made.append(relay)
        monkeypatch.setitem(app.manager.relays, "tv", relay)
        relay.start()
        assert relay.wait_ready()
        deadline = time.monotonic() + 30
        while hls.ENDLIST not in (relay.text(hls.PLAYLIST) or ""):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        client, tv = TestClient(app.app), tmp_path / "tv"
        tv.mkdir()
        wanted = [relay.entry]
        while wanted:
            name = wanted.pop()
            r = client.get(f"/hls/{relay.key}/{name}")
            assert r.status_code == 200, name
            (tv / name).write_bytes(r.content)
            if name.endswith(".m3u8"):
                wanted += [line for line in r.text.splitlines() if line and line[0] != "#"]
                wanted += re.findall(r'URI="([^"]+)"', r.text)
        return tv / relay.entry

    yield run
    for relay in made:
        relay.stop()


def streams(path: Path) -> list[tuple[str, str]]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_type,codec_name", "-of", "csv=p=0", str(path)],
                         check=True, capture_output=True, text=True).stdout
    # HLS lists its streams twice: inside the program and by themselves.
    found = {tuple(reversed(line.strip(",").split(","))) for line in out.split() if "," in line}
    return sorted(found)  # type: ignore[arg-type]


def lengths(entry: Path) -> list[float]:
    return [float(x) for x in re.findall(r"#EXTINF:([\d.]+)",
                                         (entry.parent / hls.PLAYLIST).read_text())]


def frame(path: Path, at: float = 0.0) -> str:
    # Not "-ss 0": ffmpeg 6.1 jumps to a later keyframe of an HLS playlist on that.
    seek = ["-ss", at] if at else []
    return ffmpeg(*seek, "-i", path, "-map", "0:v:0", "-frames:v", "1", "-f", "md5", "-")


def test_remuxed_film_starts_at_the_keyframe_before(films, cast_to):
    film = films["film"]
    start = media.keyframe_before(film, 7.3)
    assert start == pytest.approx(6.0, abs=0.01)
    entry = cast_to(film, "remux", start=start)
    assert streams(entry) == [("audio", "aac"), ("video", "h264")]
    assert sum(lengths(entry)) == pytest.approx(14, abs=0.3)
    # Same picture: the TV's zero is exactly where the position and the subtitles count from.
    assert frame(entry) == frame(film.path, 6.0)


def test_copied_audio_track_reaches_the_tv(films, cast_to):
    eng = media.probe(films["film"]).audio[1]
    assert (eng.lang, eng.codec) == ("eng", "aac")
    entry = cast_to(films["film"], "remux", audio=eng.index)
    assert streams(entry) == [("audio", "aac"), ("video", "h264")]
    ffmpeg("-xerror", "-i", entry, "-f", "null", "-")


def test_hevc_with_the_aac_of_a_ts_file_plays_from_its_master_playlist(films, cast_to):
    entry = cast_to(films["hevc"], "remux")
    assert entry.name == hls.MASTER and 'CODECS="hvc1.1.6.L' in entry.read_text()
    assert streams(entry) == [("audio", "aac"), ("video", "hevc")]
    assert sum(lengths(entry)) == pytest.approx(20, abs=0.3)
    ffmpeg("-xerror", "-i", entry, "-f", "null", "-")


def test_transcoded_film_is_cut_into_even_segments(films, cast_to):
    film = films["old"]
    assert media.plan(media.probe(film), None)[0] == "transcode"
    entry = cast_to(film, "transcode")
    assert streams(entry) == [("audio", "aac"), ("video", "h264")]
    # Uneven ones mean keyframes are not forced, and the TV waits longer for the first three.
    assert lengths(entry)[:-1] == pytest.approx([6, 6, 6], abs=0.1)


def test_long_film_starts_before_it_is_fully_written(tmp_path):
    # Longer than ffmpeg's initial burst, so the rest is still being written.
    path = tmp_path / "long.mkv"
    ffmpeg("-f", "lavfi", "-i", "color=s=64x64:r=5:d=200", "-c:v", "libx264", "-g", "10", path)
    film = media.Item("long", path, path.name, path.stat().st_size, 0.0)
    relay = hls.Film(film, media.probe(film), "remux", None, 0.0)
    try:
        relay.start()
        assert relay.wait_ready()
        assert relay.alive and hls.ENDLIST not in (relay.text(hls.PLAYLIST) or "")
        # ffmpeg 8.0 skips the burst and takes 13 s for this; others are there at once.
        deadline = time.monotonic() + 25
        while not relay.covers(30):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert relay.alive and not relay.covers(190)
    finally:
        relay.stop()
    assert not relay.dir.exists()


def test_unreadable_file_is_reported(films):
    client = TestClient(app.app)
    r = client.get("/api/item/broken")
    assert r.status_code == 422 and "ffprobe" in r.json()["detail"]
    assert client.get("/poster/broken.jpg").status_code == 404


def test_item_page_describes_the_tracks(films):
    data = TestClient(app.app).get("/api/item/film").json()
    assert data["mode"] == "remux" and data["probe"]["duration"] == pytest.approx(20, abs=0.2)
    audio = data["probe"]["audio"]
    assert [(a["lang"], a["codec"], a["channels"], a["default"]) for a in audio] == [
        ("rus", "ac3", 6, True), ("eng", "aac", 2, False)]
    assert [(s["key"], s["lang"], s["supported"]) for s in data["probe"]["subtitles"]] == [
        ("e3", "rus", True)]


def cues(vtt: str) -> list[tuple[float, float, str]]:
    found = re.findall(r"(?:\d+:)?(\d+):([\d.]+) --> (?:\d+:)?(\d+):([\d.]+)\n(\w+)", vtt)
    return [(int(m1) * 60 + float(s1), int(m2) * 60 + float(s2), text)
            for m1, s1, m2, s2, text in found]


def test_subtitles_are_moved_to_where_the_film_starts(films):
    client = TestClient(app.app)
    whole = client.get("/subs/film/e3.vtt")
    assert whole.headers["content-type"].startswith("text/vtt")
    assert [text for *_, text in cues(whole.text)] == ["early", "late"]
    ((begin, end, text),) = cues(client.get("/subs/film/e3.vtt?start=6").text)
    # ffmpeg 6.1 adds the encoder delay of the generated audio, 23 ms.
    assert (begin, end) == pytest.approx((4, 6), abs=0.05) and text == "late"
    assert client.get("/subs/film/e9.vtt").status_code == 422  # no such stream
    assert client.get("/subs/film/zzz.vtt").status_code == 404


def test_poster_is_made_from_a_frame_once(films):
    client = TestClient(app.app)
    r = client.get("/poster/film.jpg")
    assert r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff"
    again = client.get("/poster/film.jpg", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


def test_file_is_served_in_ranges(films):
    r = TestClient(app.app).get("/media/film.mp4", headers={"Range": "bytes=100-199"})
    assert r.status_code == 206
    assert r.content == films["film"].path.read_bytes()[100:200]
