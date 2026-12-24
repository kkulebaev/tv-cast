import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tv_cast import app, dlna, live, media, playback, progress

LOCATION = "http://192.168.3.35:38237/upnp/dev/93f9/desc"
DESC = """<?xml version="1.0"?><root><device>
<friendlyName>TV-N52</friendlyName><manufacturer>SaluteTV</manufacturer>
<modelName>MSI MediaRenderer</modelName><UDN>uuid:93f900c7-a708</UDN><serviceList>
<service><serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
<controlURL>/upnp/control/rc</controlURL></service>
<service><serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
<controlURL>/upnp/control/avt</controlURL></service>
</serviceList></device></root>"""


def test_description_gives_the_renderer_and_its_controls():
    r = dlna.parse_description(LOCATION, DESC)
    assert r == dlna.Renderer(
        id="dlna:93f900c7-a708", name="TV-N52", model="SaluteTV DLNA", host="192.168.3.35",
        avt="http://192.168.3.35:38237/upnp/control/avt",
        rc="http://192.168.3.35:38237/upnp/control/rc")


def test_a_device_without_av_transport_is_not_a_renderer():
    assert dlna.parse_description(LOCATION, DESC.replace("AVTransport", "ContentDirectory")) is None


class Stream:
    def __init__(self, channel, quality="best", start=0):
        self.channel, self.quality, self.key = channel, quality, "k"
        self.offset = start
        self.title = channel
        self.alive, self.stopped = True, False

    def start(self):
        pass

    def wait_ready(self, cancelled=lambda: False):
        return not cancelled()

    def stop(self):
        self.stopped, self.alive = True, False


@pytest.fixture
def tv(monkeypatch):
    """A renderer that answers with `state` and records the actions sent to it."""
    sent, state, bodies = [], {"now": "STOPPED", "rel": "00:00:00"}, {}

    def soap(url, action, body="", service=dlna.AVT, timeout=5):
        sent.append(action)
        bodies[action] = body
        if action == "GetTransportInfo":
            return f"<CurrentTransportState>{state['now']}</CurrentTransportState>"
        if action == "GetPositionInfo":
            return f"<RelTime>{state['rel']}</RelTime>"
        return ""

    clock = {"t": 1000.0}
    monkeypatch.setattr(dlna, "soap", soap)
    monkeypatch.setattr(dlna.time, "sleep", lambda s: None)
    monkeypatch.setattr(dlna.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(dlna, "local_ip_for", lambda host: "192.168.3.116")
    monkeypatch.setattr(live, "Stream", Stream)
    m = dlna.DlnaManager(lambda: "192.168.3.116")
    monkeypatch.setattr(m, "discover", lambda: None)
    r = dlna.parse_description(LOCATION, DESC)
    m.renderers[r.id] = r
    return SimpleNamespace(m=m, id=r.id, sent=sent, state=state, clock=clock, bodies=bodies)


def test_play_live_hands_the_playlist_to_the_renderer(tv):
    s = tv.m.play_live(tv.id, "chan")
    assert s.url == "http://192.168.3.116:8765/live/k/live.m3u8"
    assert tv.sent == ["GetTransportInfo", "Stop", "SetAVTransportURI", "Play", "SetMute",
                       "SetVolume"]
    assert tv.m.status(tv.id)["session"]["channel"] == "chan"


def test_ignored_first_command_is_sent_again(tv):
    tv.m.play_live(tv.id, "chan")
    tv.sent.clear()
    tv.clock["t"] += 10
    tv.m.check(tv.id)
    assert "SetAVTransportURI" not in tv.sent
    tv.clock["t"] += dlna.RESEND_EVERY
    tv.m.check(tv.id)
    assert "SetAVTransportURI" in tv.sent


def test_stop_on_the_tv_remote_ends_the_relay_after_a_grace(tv):
    s = tv.m.play_live(tv.id, "chan")
    tv.state["now"] = "PLAYING"
    tv.m.check(tv.id)
    tv.state["now"] = "STOPPED"
    tv.m.check(tv.id)
    tv.clock["t"] += 5
    tv.m.check(tv.id)
    assert tv.id in tv.m.sessions  # a reconnect blip
    tv.clock["t"] += dlna.STOPPED_GRACE
    tv.m.check(tv.id)
    assert tv.id not in tv.m.sessions and s.stream.stopped


def test_ended_broadcast_stops_the_tv_and_says_why(tv):
    s = tv.m.play_live(tv.id, "chan")
    s.stream.alive = False
    tv.sent.clear()
    tv.m.check(tv.id)
    assert tv.sent == ["Stop"]
    assert "закончилась" in tv.m.status(tv.id)["error"]


def test_stop_from_the_page(tv):
    s = tv.m.play_live(tv.id, "chan")
    tv.m.control(tv.id, "stop")
    assert s.stream.stopped and tv.m.sessions == {}


def test_salute_cast_twin_is_hidden_behind_its_dlna_side(monkeypatch):
    monkeypatch.setattr(app.manager, "devices", lambda: [
        {"id": "c1", "name": "TV-N52", "model": "TV-N52", "host": "192.168.3.35",
         "connected": False},
        {"id": "c2", "name": "Mi", "model": "MiTV", "host": "192.168.3.4", "connected": True},
    ])
    monkeypatch.setattr(app.renderers, "devices", lambda: [
        {"id": "dlna:x", "name": "TV-N52", "model": "SaluteTV DLNA", "host": "192.168.3.35"}])
    ids = [d["id"] for d in TestClient(app.app).get("/api/devices").json()]
    assert ids == ["c2", "dlna:x"]


FILM = media.Item("abc", Path("/m/Film.mkv"), "Film.mkv", 1, 0.0)


@pytest.fixture
def film(monkeypatch):
    monkeypatch.setattr(media, "probe", lambda item: SimpleNamespace(duration=1500.0))
    monkeypatch.setattr(media, "dlna_plan", lambda p, audio, force: ("remux", "why"))
    monkeypatch.setattr(media, "keyframe_before", lambda item, t: t)
    monkeypatch.setattr(media, "get", lambda item_id: FILM if item_id == FILM.id else None)
    return FILM


def playing(tv, rel):
    tv.state.update(now="PLAYING", rel=rel)
    tv.m.check(tv.id)


def test_film_goes_to_the_renderer_as_piped_mpeg_ts(tv, film):
    s = tv.m.play(tv.id, film, audio_index=2, start=600.0)
    assert s.url == ("http://192.168.3.116:8765/stream/abc.ts"
                     f"?mode=remux&start=600.000&key={s.key}&audio=2")
    assert "video/mpeg" in tv.bodies["SetAVTransportURI"]
    st = tv.m.status(tv.id)
    assert st["session"]["item_id"] == "abc" and st["session"]["channel"] is None


def test_switching_streams_skips_the_stop_that_breaks_salute(tv, film):
    tv.m.play(tv.id, film)
    tv.state["now"] = "PLAYING"
    tv.sent.clear()
    tv.m.control(tv.id, "seek", 900.0)
    assert "Stop" not in tv.sent and "SetAVTransportURI" in tv.sent


def test_film_position_counts_from_where_the_stream_started(tv, film):
    tv.m.play(tv.id, film, start=600.0)
    playing(tv, "00:01:40")
    assert tv.m.status(tv.id)["position"] == 700.0
    assert progress.store.get("abc")["pos"] == 700.0


def test_seek_restarts_the_stream_there(tv, film):
    tv.m.play(tv.id, film, audio_index=2)
    playing(tv, "00:02:00")
    tv.m.control(tv.id, "seek", 900.0)
    s = tv.m.sessions[tv.id]
    assert s.offset == 900.0 and "start=900.000" in s.url and "audio=2" in s.url
    assert progress.store.get("abc")["pos"] == 120.0


def test_stop_near_the_end_marks_the_film_watched(tv, film):
    tv.m.play(tv.id, film)
    playing(tv, "00:24:50")
    tv.state["now"] = "STOPPED"
    tv.m.check(tv.id)
    assert tv.id not in tv.m.sessions
    assert progress.store.get("abc")["watched"] is True
    assert tv.m.status(tv.id)["after"] == "abc"


def test_stop_on_the_remote_mid_film_keeps_the_position(tv, film):
    tv.m.play(tv.id, film)
    playing(tv, "00:05:00")
    tv.state["now"] = "STOPPED"
    tv.m.check(tv.id)
    tv.clock["t"] += dlna.STOPPED_GRACE
    tv.m.check(tv.id)
    assert tv.id not in tv.m.sessions
    saved = progress.store.get("abc")
    assert saved["pos"] == 300.0 and not saved["watched"]


def test_play_on_a_dlna_tv_drops_the_subtitles(monkeypatch):
    calls = []
    monkeypatch.setattr(media, "get", lambda item_id: FILM)
    monkeypatch.setattr(app.renderers, "play", lambda *a: calls.append(a) or SimpleNamespace(
        mode="remux", reason="why"))
    r = TestClient(app.app).post("/api/play", json={"device": "dlna:x", "item": "abc",
                                                    "audio": 2, "sub": "e4", "start": 5})
    assert r.status_code == 200
    assert calls == [("dlna:x", FILM, 2, 5.0, False)]


def test_a_replaced_film_stream_is_refused(monkeypatch, film):
    monkeypatch.setattr(app.renderers, "is_current", lambda key: key == "now")
    client = TestClient(app.app)
    assert client.get("/stream/abc.ts?key=old").status_code == 404
    assert client.head("/stream/abc.ts?key=now").headers["content-type"] == "video/mpeg"


def _queued(monkeypatch, delay):
    m, calls, started = dlna.DlnaManager(lambda: None), [], threading.Event()
    monkeypatch.setattr(playback, "next_for", lambda s, gen=0: playback.NextUp(
        item=FILM, audio_index=3, sub_key="e4", force_transcode=True, at=0.0, gen=gen))
    monkeypatch.setattr(m, "play", lambda *a, **kw: (calls.append((a, kw)), started.set()))
    m.queue_next("dlna:tv", SimpleNamespace(title="E01", item_id="1"), 0, delay=delay)
    return m, calls, started


def test_autoplay_starts_the_next_episode_without_subtitles(monkeypatch):
    m, calls, started = _queued(monkeypatch, 0.01)
    assert started.wait(2)
    assert calls == [(("dlna:tv", FILM, 3, 0.0, True), {"gen": 0})]
    assert m.pending == {}


def test_a_user_action_cancels_the_queued_episode(monkeypatch):
    m, calls, started = _queued(monkeypatch, 0.1)
    m._bump("dlna:tv")
    assert not started.wait(0.3)
    assert calls == [] and m.pending == {}
