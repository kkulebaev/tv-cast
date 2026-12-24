import asyncio
import json
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tv_cast import app, media, posters, progress
from tv_cast.config import settings


class _Request:
    def __init__(self, disconnect_after: int | None = None):
        self.calls, self.disconnect_after = 0, disconnect_after

    async def is_disconnected(self) -> bool:
        self.calls += 1
        if self.disconnect_after is None:
            return False
        # Gives the child time to fill the pipe so the reader pauses, as with a slow TV.
        await asyncio.sleep(0.3)
        return self.calls >= self.disconnect_after


def _collect(cmd, key=("tv", "film"), request=None) -> bytes:
    async def run():
        return b"".join([c async for c in app._pipe(cmd, request or _Request(), key)])

    # A hung pipe also hangs its own cleanup (proc.wait() waits for every pipe to close),
    # so asyncio timeouts can't end the test; a daemon thread with a join timeout can.
    out: list[bytes] = []
    worker = threading.Thread(target=lambda: out.append(asyncio.run(run())), daemon=True)
    worker.start()
    worker.join(timeout=20)
    assert out, "stream hung"
    return out[0]


def test_pipe_survives_stderr_flood():
    # Far more than a pipe buffer holds: if stderr isn't drained, the child blocks forever.
    script = "import sys; sys.stderr.write('e' * 2_000_000); sys.stderr.flush(); print('done')"
    assert _collect([sys.executable, "-c", script]).strip() == b"done"
    assert app._streams == {}


def test_new_stream_for_same_client_and_file_kills_the_old_one():
    async def run():
        sleeper = "import time; print('a', flush=True); time.sleep(30)"
        slow = app._pipe([sys.executable, "-c", sleeper], _Request(), ("tv", "film"))
        first = await slow.__anext__()
        out = b"".join([c async for c in app._pipe(
            [sys.executable, "-c", "print('b')"], _Request(), ("tv", "film"))])
        rest = b"".join([c async for c in slow])
        return first, out, rest
    first, out, rest = asyncio.run(asyncio.wait_for(run(), timeout=10))
    assert (first.strip(), out.strip(), rest) == (b"a", b"b", b"")
    assert app._streams == {}


def test_disconnect_with_unread_output_does_not_hang_cleanup():
    flood = "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)"
    started = time.monotonic()
    out = _collect([sys.executable, "-c", flood], request=_Request(disconnect_after=1))
    # Without draining stdout, cleanup only ends by the 10 s safety timeout.
    assert time.monotonic() - started < 5
    assert out
    assert app._streams == {}


def test_stream_answers_422_when_probe_fails(monkeypatch):
    item = media.Item("abc", Path("/m/broken.mkv"), "broken.mkv", 1, 0.0)
    monkeypatch.setattr(media, "get", lambda item_id: item if item_id == "abc" else None)

    def broken(_item):
        raise RuntimeError("moov atom not found")

    monkeypatch.setattr(media, "probe", broken)
    client = TestClient(app.app)
    assert client.get("/stream/abc.mp4").status_code == 422
    assert client.get("/stream/zzz.mp4").status_code == 404
    assert client.get("/stream/abc.mp4?mode=bogus").status_code == 400


def test_library_and_progress_api(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "settings", replace(settings, media_dir=tmp_path))
    monkeypatch.setattr(app, "settings", replace(settings, media_dir=tmp_path))
    (tmp_path / "Dark").mkdir()
    for name in ("1.mkv", "2.mkv"):
        (tmp_path / "Dark" / name).touch()
    client = TestClient(app.app)
    _, item = client.get("/api/library").json()["items"]
    assert (item["series"], item["season"], item["episode"], item["progress"]) == ("Dark", 1, 2, {})


    def post(**body):
        return client.post("/api/progress", json={"item": item["id"], **body})

    assert post(pos=754).json()["pos"] == 754
    assert post(watched=True).json()["watched"] is True
    assert progress.store.path.exists()
    _, item = client.get("/api/library").json()["items"]
    assert item["progress"]["watched"] is True
    assert client.post("/api/progress", json={"item": "nope", "pos": 100}).status_code == 404
    # JSON clients can't send inf, but Python's parser accepts a bare Infinity token.
    raw = json.dumps({"item": item["id"]})[:-1] + ', "pos": Infinity}'
    inf = client.post("/api/progress", content=raw, headers={"Content-Type": "application/json"})
    assert inf.status_code == 422
    assert post(pos=-5).status_code == 422
    # A browser's leftover position never rolls back what the server already knows.
    assert post(pos=300, only_if_new=True).json()["watched"] is True
    # Both at once: the explicit mark wins over the position's implied "still watching".
    assert post(pos=300, watched=True).json() == {**post().json(), "watched": True}


def test_play_matches_tracks_picked_in_another_episode(monkeypatch, tmp_path):
    monkeypatch.setattr(media, "settings", replace(settings, media_dir=tmp_path))
    monkeypatch.setattr(app, "settings", replace(settings, media_dir=tmp_path))
    (tmp_path / "Dark").mkdir()
    for name in ("Dark.S01E01.mkv", "Dark.S01E02.mkv"):
        (tmp_path / "Dark" / name).touch()
    client = TestClient(app.app)
    ids = {i["episode"]: i["id"] for i in client.get("/api/library").json()["items"]}
    monkeypatch.setattr(media, "probe", lambda item: item.id)
    monkeypatch.setattr(media, "match_audio", lambda prev, index, nxt: ("audio", prev, index, nxt))
    monkeypatch.setattr(media, "match_sub", lambda prev, key, nxt: ("sub", prev, key, nxt))
    calls = []

    def fake_play(*args):
        calls.append(args)
        return SimpleNamespace(mode="remux", reason="")

    monkeypatch.setattr(app.manager, "play", fake_play)
    body = {"device": "tv", "item": ids[2], "audio": 3, "sub": "s:1"}
    assert client.post("/api/play", json={**body, "like": ids[1]}).status_code == 200
    assert client.post("/api/play", json=body).status_code == 200
    assert calls[0][2:4] == (("audio", ids[1], 3, ids[2]), ("sub", ids[1], "s:1", ids[2]))
    assert calls[1][2:4] == (3, "s:1")


def test_poster_endpoint_revalidates_and_404s(monkeypatch, tmp_path):
    item = media.Item("abc", Path("/m/Film.mkv"), "Film.mkv", 1, 0.0)
    monkeypatch.setattr(media, "get", lambda item_id: item if item_id == "abc" else None)
    jpg = tmp_path / "abc-i-0123456789ab.jpg"
    jpg.write_bytes(b"jpeg")
    monkeypatch.setattr(posters, "locate", lambda i, series=False: (("frame", 1.0), jpg, None))

    def must_not_render(*a):
        raise AssertionError("a ready picture must not wait for an ffmpeg slot")

    monkeypatch.setattr(posters, "render", must_not_render)
    client = TestClient(app.app)
    first = client.get("/poster/abc.jpg")
    assert (first.status_code, first.content) == (200, b"jpeg")
    assert first.headers["etag"] == '"abc-i-0123456789ab"'
    again = client.get("/poster/abc.jpg", headers={"If-None-Match": first.headers["etag"]})
    assert (again.status_code, again.content) == (304, b"")

    def no_picture(i, series=False):
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(posters, "locate", no_picture)
    assert client.get("/poster/abc.jpg").status_code == 404
    assert client.get("/poster/zzz.jpg").status_code == 404


def test_reopened_stream_is_refused_before_ffmpeg_starts(monkeypatch):
    asked = []
    monkeypatch.setattr(app.manager, "reopened", lambda host, path: asked.append(path) or True)
    monkeypatch.setattr(app, "_item", lambda _id: None)
    r = TestClient(app.app).get("/stream/abc.mp4?mode=remux&start=12.500&audio=1")
    assert r.status_code == 503
    # Has to match the tail of the URL the TV was given, query included.
    assert asked == ["/stream/abc.mp4?mode=remux&start=12.500&audio=1"]


def test_a_superseded_play_is_not_an_error(monkeypatch):
    monkeypatch.setattr(app, "_item", lambda _id: object())
    monkeypatch.setattr(app.manager, "play", lambda *a: None)
    r = TestClient(app.app).post("/api/play", json={"device": "tv", "item": "1"})
    assert r.status_code == 200 and r.json() == {"started": False}
