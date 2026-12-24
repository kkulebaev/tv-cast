import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tv_cast import app, media, posters, progress
from tv_cast.config import settings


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


def test_a_superseded_play_is_not_an_error(monkeypatch):
    monkeypatch.setattr(app, "_item", lambda _id: object())
    monkeypatch.setattr(app.manager, "play", lambda *a: None)
    r = TestClient(app.app).post("/api/play", json={"device": "tv", "item": "1"})
    assert r.status_code == 200 and r.json() == {"started": False}


def test_a_film_that_cannot_start_says_why(monkeypatch):
    def play(*a):
        raise RuntimeError("мало места")

    monkeypatch.setattr(app, "_item", lambda _id: object())
    monkeypatch.setattr(app.manager, "play", play)
    r = TestClient(app.app).post("/api/play", json={"device": "tv", "item": "1"})
    assert (r.status_code, r.json()["detail"]) == (422, "мало места")


@pytest.mark.parametrize(("error", "code"), [
    (KeyError("tv"), 404), (RuntimeError("телевизор не ответил"), 422)])
def test_tv_errors_reach_the_page_as_messages(monkeypatch, error, code):
    def fail(*a):
        raise error

    for name in ("play", "play_live", "control", "status"):
        monkeypatch.setattr(app.manager, name, fail)
    monkeypatch.setattr(app, "_item", lambda _id: object())
    client = TestClient(app.app, raise_server_exceptions=False)
    answers = [client.post("/api/play", json={"device": "tv", "item": "1"}),
               client.post("/api/live", json={"device": "tv", "channel": "chan"}),
               client.post("/api/control", json={"device": "tv", "action": "pause"})]
    if code == 404:
        answers.append(client.get("/api/status/tv"))
    message = "телевизор не найден" if code == 404 else "телевизор не ответил"
    assert {(r.status_code, r.json()["detail"]) for r in answers} == {(code, message)}


def test_unknown_command_is_refused(monkeypatch):
    monkeypatch.setattr(app.manager, "get", lambda device: SimpleNamespace(media_controller=None))
    r = TestClient(app.app).post("/api/control", json={"device": "tv", "action": "explode"})
    assert r.status_code == 400 and "explode" in r.json()["detail"]


def test_play_goes_on_without_tracks_when_the_other_episode_is_unreadable(monkeypatch):
    calls = []
    monkeypatch.setattr(media, "get", lambda item_id: item_id)

    def broken(_item):
        raise ValueError("bad file")

    monkeypatch.setattr(media, "probe", broken)
    monkeypatch.setattr(app.manager, "play",
                        lambda *a: calls.append(a) or SimpleNamespace(mode="direct", reason=""))
    r = TestClient(app.app).post("/api/play", json={
        "device": "tv", "item": "2", "audio": 3, "sub": "e4", "like": "1"})
    assert r.status_code == 200 and calls[0][2:4] == (None, None)
