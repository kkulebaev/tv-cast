import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tv_cast import cast, hls, media, progress


def manager_with_session(url="http://pc/stream/1.mp4?start=0"):
    m = cast.CastManager()
    m.sessions["tv"] = cast.Session(
        item_id="1", title="Film", mode="remux", reason="", audio_index=None, sub_key=None,
        force_transcode=False, duration=100.0, url=url,
    )
    return m, cast._Listener(m, "tv")


def status(state, reason=None, content_id="http://pc/stream/1.mp4?start=0", current_time=None):
    return SimpleNamespace(player_state=state, idle_reason=reason, content_id=content_id,
                           current_time=current_time)


def test_finished_playback_ends_the_session_and_marks_watched():
    m, listener = manager_with_session()
    listener.new_media_status(status("IDLE", "FINISHED"))
    assert "tv" not in m.sessions
    assert progress.store.get("1")["watched"] is True
    assert progress.store.path.exists()


def test_reload_after_seek_keeps_the_session():
    m, listener = manager_with_session(url="http://pc/stream/1.mp4?start=600")
    # The URL being replaced reports INTERRUPTED, and a late FINISHED for it isn't ours either.
    listener.new_media_status(status("IDLE", "INTERRUPTED"))
    listener.new_media_status(status("IDLE", "FINISHED"))
    listener.new_media_status(status("PLAYING"))
    assert "tv" in m.sessions


def test_error_keeps_the_session_for_its_message():
    m, listener = manager_with_session()
    listener.new_media_status(status("IDLE", "ERROR"))
    assert "tv" in m.sessions


def test_cancel_from_the_tv_ends_the_session():
    m, listener = manager_with_session()
    listener.new_media_status(status("IDLE", "CANCELLED"))
    assert "tv" not in m.sessions


def test_finish_of_another_url_keeps_the_session():
    m, listener = manager_with_session()
    listener.new_media_status(status("IDLE", "FINISHED", content_id="http://pc/media/2.mp4"))
    assert "tv" in m.sessions


def test_stale_end_does_not_remove_a_newer_session():
    m, _ = manager_with_session()
    old = m.sessions["tv"]
    newer, _ = manager_with_session()
    m.sessions["tv"] = newer.sessions["tv"]
    m.end_session("tv", old)
    assert m.sessions["tv"] is newer.sessions["tv"]


def fake_cast(app_id):
    return SimpleNamespace(
        app_id=app_id, app_display_name="",
        media_controller=SimpleNamespace(status=SimpleNamespace(
            player_state="PLAYING", idle_reason=None, adjusted_current_time=5.0, duration=50.0)),
        status=SimpleNamespace(volume_level=0.5, volume_muted=False),
    )


@pytest.mark.parametrize(
    ("app_id", "age", "kept"),
    [
        ("233637DE", 60, False),  # YouTube took over the TV
        ("233637DE", 5, True),  # our receiver may still be starting
        (cast.APP_MEDIA_RECEIVER, 600, True),
        (None, 600, True),
    ],
)
def test_status_drops_session_when_another_app_runs(app_id, age, kept):
    m, _ = manager_with_session()
    m.sessions["tv"].started_at = time.time() - age
    m.sessions["tv"].offset = 100.0
    m.get = lambda uuid: fake_cast(app_id)
    st = m.status("tv")
    assert ("tv" in m.sessions) is kept
    assert (st["session"] is not None) is kept
    assert st["position"] == (105.0 if kept else 5.0)


def playing_cast(content_id, state="PLAYING", t=500.0):
    calls = []
    return SimpleNamespace(
        calls=calls,
        media_controller=SimpleNamespace(
            status=SimpleNamespace(content_id=content_id, player_state=state,
                                   adjusted_current_time=t),
            stop=lambda: calls.append("stop")),
        quit_app=lambda: calls.append("quit"),
        socket_client=SimpleNamespace(is_connected=True),
    )


@pytest.mark.parametrize(
    ("content_id", "state", "saved"),
    [
        ("http://pc/stream/1.mp4?start=0", "PLAYING", 1500.0),
        ("http://pc/stream/1.mp4?start=0", "PAUSED", 1500.0),
        ("http://pc/stream/1.mp4?start=0", "BUFFERING", None),
        # Right after a seek the receiver still reports the previous URL's clock.
        ("http://pc/stream/1.mp4?start=900", "PLAYING", None),
    ],
)
def test_record_saves_the_film_position(content_id, state, saved):
    m, _ = manager_with_session()
    m.sessions["tv"].offset = 1000.0
    m.sessions["tv"].duration = 7200.0
    m._casts["tv"] = playing_cast(content_id, state)
    m.record("tv")
    assert progress.store.get("1").get("pos") == saved


def test_finished_without_known_duration_still_marks_watched():
    m, listener = manager_with_session()
    m.sessions["tv"].duration = 0.0
    listener.new_media_status(status("IDLE", "FINISHED"))
    assert progress.store.get("1")["watched"] is True


def test_stop_saves_the_position_before_stopping():
    m, _ = manager_with_session()
    m.sessions["tv"].duration = 7200.0
    tv = playing_cast("http://pc/stream/1.mp4?start=0", t=900.0)
    m._casts["tv"] = tv
    m.get = lambda uuid: tv
    m.control("tv", "stop")
    assert tv.calls == ["stop", "quit"]
    assert progress.store.get("1")["pos"] == 900.0
    assert progress.store.path.exists()


def test_failing_save_does_not_block_stop(monkeypatch):
    m, _ = manager_with_session()
    tv = playing_cast("http://pc/stream/1.mp4?start=0")
    m._casts["tv"] = tv
    m.get = lambda uuid: tv

    def disk_full():
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(progress.store, "flush", disk_full)
    m.control("tv", "stop")
    assert tv.calls == ["stop", "quit"]
    m.save(None)  # what the tracker thread runs each round: must not raise either


@pytest.fixture
def series(monkeypatch):
    """E01 playing with a Russian dub (stream 2); in E02 the same dub is stream 3."""
    ep1 = media.Item("1", Path("/s/Dark.S01E01.mkv"), "Dark.S01E01.mkv", 1, 0, "Dark", 1, 1)
    ep2 = media.Item("2", Path("/s/Dark.S01E02.mkv"), "Dark.S01E02.mkv", 1, 0, "Dark", 1, 2)
    probes = {
        "1": media.Probe(3600, media.MP4_FORMAT, "h264", "High", "yuv420p", 1920, 1080, audio=[
            media.Track(1, "aac", "eng", default=True), media.Track(2, "aac", "rus")],
            subtitles=[media.SubTrack("e4", "eng", "eng")]),
        "2": media.Probe(3600, media.MP4_FORMAT, "h264", "High", "yuv420p", 1920, 1080, audio=[
            media.Track(1, "aac", "eng", default=True), media.Track(3, "aac", "rus")],
            subtitles=[media.SubTrack("e5", "eng", "eng")]),
    }
    monkeypatch.setattr(media, "get", {"1": ep1, "2": ep2}.get)
    monkeypatch.setattr(media, "next_episode", lambda i: ep2 if i is ep1 else None)
    monkeypatch.setattr(media, "probe", lambda i: probes[i.id])
    m, listener = manager_with_session(url="http://pc/stream/1.mp4?start=0")
    s = m.sessions["tv"]
    s.audio_index, s.sub_key, s.duration, s.last_pos = 2, "e4", 3600.0, 3595.0
    started = threading.Event()
    m.real_play = m.play
    m.play = lambda *args, **kw: (m.calls.append(args), started.set())
    m.calls, m.started = [], started
    return m, listener


def test_finished_episode_queues_the_next_with_matching_tracks(series, monkeypatch):
    m, listener = series
    monkeypatch.setattr(cast, "settings", replace(cast.settings, autoplay=True))
    queue = m.queue_next
    monkeypatch.setattr(m, "queue_next", lambda uuid, s, gen: queue(uuid, s, gen, delay=0.05))
    listener.new_media_status(status("IDLE", "FINISHED"))
    assert m.started.wait(5)
    ((uuid, item, audio_index, sub_key, start, force),) = m.calls
    assert (uuid, item.id, audio_index, sub_key, start) == ("tv", "2", 3, "e5", 0.0)
    assert progress.store.get("1")["watched"] is True
    assert m.pending == {}


def test_broken_off_stream_is_neither_watched_nor_followed(series, monkeypatch):
    m, listener = series
    monkeypatch.setattr(cast, "settings", replace(cast.settings, autoplay=True))
    m.sessions["tv"].last_pos = 1200.0
    listener.new_media_status(status("IDLE", "FINISHED"))
    assert progress.store.get("1") == {}
    assert m.pending == {}


def test_autoplay_off_only_marks_watched(series):
    m, listener = series
    listener.new_media_status(status("IDLE", "FINISHED"))
    assert progress.store.get("1")["watched"] is True
    assert m.pending == {} and m.calls == []


def test_cancel_drops_the_queued_episode(series):
    m, _ = series
    m.queue_next("tv", m.sessions["tv"], 0, delay=0.2)
    assert m.pending["tv"].item.id == "2"
    m.get = lambda uuid: fake_cast(cast.APP_MEDIA_RECEIVER)
    up = m.status("tv")["next_up"]
    assert (up["episode"], 0 < up["in"] <= 0.2) == (2, True)
    m.control("tv", "cancel_next")
    assert not m.started.wait(0.4)
    assert m.status("tv")["next_up"] is None


def test_next_starts_right_away_during_and_without_a_countdown(series):
    m, _ = series
    tv = playing_cast("http://pc/stream/1.mp4?start=0")
    m.get = lambda uuid: tv
    m.queue_next("tv", m.sessions["tv"], 0, delay=30)
    m.control("tv", "next")
    m.control("tv", "next")  # mid-episode: the session's next one, tracks matched
    assert [(c[1].id, c[2], c[3]) for c in m.calls] == [("2", 3, "e5"), ("2", 3, "e5")]
    assert m.pending == {}


def receiver():
    loads = []
    mc = SimpleNamespace(
        status=SimpleNamespace(content_id=None, player_state="IDLE", adjusted_current_time=0,
                               duration=0, idle_reason=None),
        play_media=lambda url, *a, **k: loads.append(url),
        block_until_active=lambda timeout: None,
        stop=lambda: loads.append("stop"),
        seek=lambda t: loads.append(f"seek {t}"),
    )
    return SimpleNamespace(loads=loads, media_controller=mc, app_id=None, app_display_name="",
                           cast_info=SimpleNamespace(host="127.0.0.1"),
                           socket_client=SimpleNamespace(is_connected=True),
                           quit_app=lambda: loads.append("quit"),
                           status=SimpleNamespace(volume_level=0.5, volume_muted=False))


def test_user_action_while_probing_keeps_the_episode_out_of_the_queue(series):
    m, _ = series
    gen_at_finish = 0
    m._bump("tv")  # the user started a film while the next episode was being probed
    m.queue_next("tv", m.sessions["tv"], gen_at_finish, delay=0.05)
    assert m.pending == {}
    assert not m.started.wait(0.2)


def test_autoplay_launch_gives_up_after_a_user_action(series):
    m, _ = series
    tv = receiver()
    m.get = lambda uuid: tv
    m.play = m.real_play
    before = m.sessions["tv"]
    m._bump("tv")  # "Стоп" or "Отмена" landed while the timer's play() was probing
    ep2 = media.get("2")
    assert m.play("tv", ep2, 3, "e5", 0.0, False, gen=0) is None
    assert tv.loads == [] and m.sessions["tv"] is before


def test_playing_by_hand_cancels_the_countdown(series):
    m, _ = series
    tv = receiver()
    m.get = lambda uuid: tv
    m._casts["tv"] = tv
    m.queue_next("tv", m.sessions["tv"], 0, delay=30)
    m.play = m.real_play
    session = m.play("tv", media.get("1"))
    assert m.pending == {}
    assert session is m.sessions["tv"] and len(tv.loads) == 1


def test_stop_during_the_countdown_cancels_it(series):
    m, _ = series
    tv = receiver()
    m.get = lambda uuid: tv
    m.queue_next("tv", m.sessions["tv"], 0, delay=0.2)
    m.control("tv", "stop")
    assert m.pending == {}
    assert not m.started.wait(0.4)


def test_countdown_does_not_take_the_tv_back_from_another_app(series):
    m, _ = series
    m._casts["tv"] = SimpleNamespace(app_id="233637DE", app_display_name="YouTube")
    m.queue_next("tv", m.sessions["tv"], 0, delay=0.05)
    assert not m.started.wait(0.3)


def test_direct_seek_to_the_credits_then_finished_counts(series):
    m, listener = series
    tv = receiver()
    m.get = lambda uuid: tv
    s = m.sessions["tv"]
    s.mode, s.last_pos = "direct", 600.0
    m.control("tv", "seek", 3560)
    listener.new_media_status(status("IDLE", "FINISHED"))
    assert progress.store.get("1")["watched"] is True


def test_next_reports_an_unreadable_next_episode(series, monkeypatch):
    m, _ = series
    m.get = lambda uuid: receiver()

    def broken(_item):
        raise ValueError("bad ffprobe json")

    monkeypatch.setattr(media, "probe", broken)
    with pytest.raises(RuntimeError, match="следующую серию"):
        m.control("tv", "next")


def test_failed_autoplay_is_shown_until_the_user_acts(series):
    m, _ = series

    def broken_play(*args, **kw):
        m.started.set()
        raise OSError("TV went away")

    m.play = broken_play
    m.queue_next("tv", m.sessions["tv"], 0, delay=0.05)
    assert m.started.wait(5)
    for _ in range(50):
        if "tv" in m.errors:
            break
        time.sleep(0.02)
    m.get = lambda uuid: fake_cast(cast.APP_MEDIA_RECEIVER)
    assert m.status("tv")["error"] == "не удалось запустить Dark · 2 серия"
    m.cancel_next("tv")
    assert m.status("tv")["error"] is None


def test_unreadable_next_episode_is_shown(series, monkeypatch):
    m, _ = series

    def broken(_item):
        raise ValueError("bad ffprobe json")

    monkeypatch.setattr(media, "probe", broken)
    m.queue_next("tv", m.sessions["tv"], 0)
    assert m.errors["tv"] == "не удалось прочитать следующую серию"


def test_next_right_after_the_end_uses_the_finished_episode(series):
    m, listener = series
    listener.new_media_status(status("IDLE", "FINISHED"))  # autoplay off: nothing queued
    assert "tv" not in m.sessions
    m.get = lambda uuid: fake_cast(cast.APP_MEDIA_RECEIVER)
    assert m.status("tv")["after"] == "1"
    m.control("tv", "next")
    assert [(c[1].id, c[2], c[3]) for c in m.calls] == [("2", 3, "e5")]


def test_next_while_autoplay_is_still_probing_starts_it_once(series):
    m, listener = series
    gen_at_finish = 0
    listener.new_media_status(status("IDLE", "FINISHED"))
    m.get = lambda uuid: fake_cast(cast.APP_MEDIA_RECEIVER)
    m.control("tv", "next")
    # The autoplay that was probing in the background finishes only now.
    m.queue_next("tv", m.finished["tv"], gen_at_finish, delay=0.05)
    time.sleep(0.2)
    assert len(m.calls) == 1 and m.pending == {}


def test_stop_forgets_the_finished_episode(series):
    m, listener = series
    listener.new_media_status(status("IDLE", "FINISHED"))
    m.get = lambda uuid: receiver()
    m.control("tv", "stop")
    assert m.status("tv")["after"] is None


def test_after_is_forgotten_once_something_else_plays(series):
    m, listener = series
    listener.new_media_status(status("IDLE", "FINISHED"))
    tv = receiver()
    m.get = lambda uuid: tv
    m._casts["tv"] = tv
    m.play = m.real_play
    film = m.play("tv", media.get("1"))
    # The film is stopped with the TV remote: its session just ends, no FINISHED.
    listener.new_media_status(status("IDLE", "CANCELLED", content_id=film.url))
    assert m.status("tv")["after"] is None


def test_autoplay_that_yields_to_another_app_says_so(series):
    m, _ = series
    m._casts["tv"] = SimpleNamespace(app_id="233637DE", app_display_name="YouTube")
    m.queue_next("tv", m.sessions["tv"], 0, delay=0.01)
    for _ in range(50):
        if "tv" in m.errors:
            break
        time.sleep(0.02)
    assert m.errors["tv"] == "Dark · 2 серия не запущена: на телевизоре открыто YouTube"
    assert m.calls == []


def test_unanswered_command_is_reported_not_crashed(series):
    from pychromecast.error import RequestTimeout

    m, _ = series
    tv = receiver()

    def play():
        raise RequestTimeout("play", 10.0)

    tv.media_controller.play = play
    m.get = lambda uuid: tv
    with pytest.raises(RuntimeError, match="не ответил"):
        m.control("tv", "play")


def stalled(series, buffering_for):
    m, listener = series
    m.play = lambda *args, **kw: (m.calls.append((args, kw)), m.started.set())[-1]
    s = m.sessions["tv"]
    s.last_pos = 1200.0
    listener.new_media_status(status("BUFFERING"))
    s.buffering_at = time.time() - buffering_for
    return m, listener


def test_load_stuck_buffering_is_loaded_again_once(series):
    m, _ = stalled(series, cast.STALL_LIMIT + 1)
    m.check_stall("tv")
    assert m.started.wait(1)
    m.check_stall("tv")
    time.sleep(0.05)
    assert len(m.calls) == 1
    args, kw = m.calls[0]
    assert args[1].id == "1" and args[2:6] == (2, "e4", 1200.0, False)
    # Taken before the reload, so a play or stop since then supersedes it.
    assert kw == {"gen": 0}


def test_load_that_started_playing_is_left_alone(series):
    m, listener = stalled(series, cast.STALL_LIMIT + 1)
    listener.new_media_status(status("PLAYING"))
    listener.new_media_status(status("BUFFERING"))
    m.sessions["tv"].buffering_at = time.time() - cast.STALL_LIMIT - 1
    m.check_stall("tv")
    assert not m.started.wait(0.1)


def test_short_buffering_is_not_a_stall(series):
    m, _ = stalled(series, cast.STALL_LIMIT - 5)
    m.check_stall("tv")
    assert not m.started.wait(0.1)


def test_position_does_not_run_on_while_the_tv_is_away():
    m, _ = manager_with_session()
    m._casts["tv"] = playing_cast("http://pc/stream/1.mp4?start=0")
    m._casts["tv"].socket_client.is_connected = False
    m.record("tv")
    assert progress.store.get("1") == {}


@pytest.fixture
def watching(series):
    """The film has played for a while; a load made by a recovery starts playing at once."""
    m, listener = series
    s = m.sessions["tv"]
    s.last_pos, s.playing_at = 1200.0, time.time() - 600
    tv = m._casts["tv"] = receiver()

    def play(uuid, item, audio, sub, start, force, gen=None):
        m.calls.append((item.id, audio, sub, start, gen))
        new = replace(s, url=f"http://pc/stream/1.mp4?start={start}", offset=start,
                      playing_at=time.time(), recovering=False)
        m.sessions["tv"] = new
        m.started.set()
        return new

    m.play = play
    return m, listener, s, tv


def test_player_error_mid_film_resumes_it(watching):
    m, listener, _, _ = watching
    listener.new_media_status(status("IDLE", "ERROR"))
    listener.new_media_status(status("IDLE", "ERROR"))
    assert m.started.wait(2)
    time.sleep(0.05)
    assert m.calls == [("1", 2, "e4", 1200.0, 0)]


def test_resume_waits_for_the_tv_to_come_back(watching):
    m, _, _, tv = watching
    tv.socket_client.is_connected = False
    m.on_error("tv", m.sessions["tv"].url)
    assert not m.started.wait(0.3)
    tv.socket_client.is_connected = True
    assert m.started.wait(2)


def test_failed_resume_is_tried_again(watching):
    m, _, _, _ = watching
    m._stopping = SimpleNamespace(wait=lambda t: time.sleep(0.01), is_set=lambda: False)
    play, attempts = m.play, []

    def flaky(*args, **kw):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("not connected")
        return play(*args, **kw)

    m.play = flaky
    m.on_error("tv", m.sessions["tv"].url)
    assert m.started.wait(2)
    assert len(attempts) == 2


@pytest.mark.parametrize("change", [
    {"playing_at": None},  # a file the TV can't open
    {"paused": True},
    {"recoveries": cast.RECOVER_TRIES, "offset": 1190.0},  # stuck on the same spot
])
def test_error_with_nothing_to_resume_is_left_alone(watching, change):
    m, _, s, _ = watching
    for name, value in change.items():
        setattr(s, name, value)
    m.on_error("tv", s.url)
    assert not m.started.wait(0.1)


def test_error_of_a_replaced_stream_is_ignored(watching):
    m, _, _, _ = watching
    m.on_error("tv", "http://pc/stream/1.mp4?start=600")
    assert not m.started.wait(0.1)


@pytest.mark.parametrize("stopped", [True, False])
def test_resume_gives_way_to_the_user(watching, stopped):
    m, _, s, tv = watching
    tv.socket_client.is_connected = False
    m.on_error("tv", m.sessions["tv"].url)
    if stopped:
        m.end_session("tv", s)
    else:
        tv.app_id = "YouTube"
    tv.socket_client.is_connected = True
    assert not m.started.wait(0.5)


@pytest.fixture
def film(series, monkeypatch, tmp_path):
    """The first episode playing from HLS that starts at 600 s and has 300 s written."""
    m, _ = series
    made = []

    class Film(hls.Film):
        def __init__(self, item, probe, mode, audio_index, start):
            folder = tmp_path / f"film{len(made)}"
            folder.mkdir()
            hls.Relay.__init__(self, folder)
            self.item, self.entry, self.at = item, "index.m3u8", start
            self.stopped = False
            made.append(self)

        def start(self):
            self.playlist.write_text("#EXTM3U\n" + "#EXTINF:6.0,\nseg.ts\n" * 50)

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(hls, "Film", Film)
    monkeypatch.setattr(media, "keyframe_before", lambda item, t: t)
    tv = receiver()
    options = []
    load = tv.media_controller.play_media
    tv.media_controller.play_media = lambda url, *a, **k: (load(url), options.append((a, k)))
    m.get = lambda uuid: tv
    m.play = m.real_play
    m.play("tv", media.get("1"), 2, None, 600.0)
    tv.media_controller.status.player_state = "PLAYING"
    return m, tv, made, options


def test_film_is_cast_as_hls_from_its_first_segment(film):
    m, tv, (relay,), (((ctype,), kw),) = film
    s = m.sessions["tv"]
    assert tv.loads == [s.url] and s.url.endswith(f"/hls/{relay.key}/index.m3u8")
    assert (ctype, kw["current_time"], s.offset) == (cast.HLS_TYPE, 0.0, 600.0)
    assert m.relay(relay.key) is relay


@pytest.mark.parametrize(("target", "native"), [(700, True), (600, True), (599, False),
                                                (890, False), (2000, False)])
def test_seek_restarts_ffmpeg_only_outside_of_what_is_written(film, target, native):
    m, tv, made, _ = film
    m.control("tv", "seek", target)
    if native:
        assert tv.loads[1:] == [f"seek {target - 600.0}"] and len(made) == 1
        assert m.sessions["tv"].last_pos == target
    else:
        old, new = made
        assert old.stopped and new.at == target and m.relays["tv"] is new


def test_seek_after_the_player_failed_loads_the_film_again(film):
    m, tv, made, _ = film
    tv.media_controller.status.player_state = "IDLE"
    m.control("tv", "seek", 700)
    assert len(made) == 2 and tv.loads[1].startswith("http")


def test_film_that_fails_to_start_leaves_the_tv_alone(film, monkeypatch):
    m, tv, made, _ = film
    before = m.sessions["tv"]

    def broken(self, cancelled=None):
        raise RuntimeError("ffmpeg")

    monkeypatch.setattr(hls.Film, "wait_ready", broken)
    with pytest.raises(RuntimeError):
        m.control("tv", "seek", 3000)
    assert m.sessions["tv"] is before and m.relays["tv"] is made[0]
    assert not made[0].stopped and made[1].stopped and len(tv.loads) == 1


def test_ending_and_leaving_for_another_app_stop_ffmpeg(film):
    m, tv, (relay,), _ = film
    m._casts["tv"] = tv
    tv.app_id = "233637DE"
    m.check_taken("tv")
    assert not relay.stopped  # our receiver may still be starting
    m.sessions["tv"].started_at -= 60
    m.check_taken("tv")
    assert relay.stopped and m.relays == {} and m.sessions == {}


def one_round(m):
    """Runs the tracker thread's loop once, without its 10 s wait."""
    rounds = iter([False, True])
    m._stopping = SimpleNamespace(wait=lambda t: next(rounds), is_set=lambda: False)
    m._track()


def test_tracker_saves_positions_with_no_page_open():
    m, _ = manager_with_session()
    m.sessions["tv"].duration = 7200.0
    m._casts["tv"] = playing_cast("http://pc/stream/1.mp4?start=0", t=900.0)
    m._casts["tv"].app_id = cast.APP_MEDIA_RECEIVER
    one_round(m)
    assert progress.Progress(progress.store.path).get("1")["pos"] == 900.0


def test_tracker_keeps_a_film_whose_ffmpeg_is_done(film):
    m, tv, (relay,), _ = film
    m._casts["tv"] = tv
    assert not relay.alive  # everything is written; the TV still has it to watch
    one_round(m)
    assert m.relays["tv"] is relay and not relay.stopped


def test_refused_load_is_shown_in_the_player():
    m, listener = manager_with_session()
    listener.load_media_failed(1, 104)
    m.get = lambda uuid: fake_cast(cast.APP_MEDIA_RECEIVER)
    assert "код 104" in m.status("tv")["session"]["error"]


def test_giving_up_on_a_lost_tv_is_shown_and_can_be_retried(watching, monkeypatch):
    m, _, s, tv = watching
    monkeypatch.setattr(cast, "RECONNECT_LIMIT", 0)
    tv.socket_client.is_connected = False
    m.on_error("tv", s.url)
    for _ in range(100):
        if s.error:
            break
        time.sleep(0.02)
    assert "продолжить не удалось" in s.error and not s.recovering
    assert m.calls == []


def test_direct_file_is_cast_with_position_and_subtitles(series):
    m, _ = series
    tv = receiver()
    options = []
    tv.media_controller.play_media = lambda url, ctype, **kw: options.append((url, ctype, kw))
    m.get = lambda uuid: tv
    m.play = m.real_play
    s = m.play("tv", media.get("1"), None, "e4", 600.0)
    ((url, ctype, kw),) = options
    assert url.endswith("/media/1.mkv") and ctype == "video/mp4"
    assert (kw["current_time"], s.offset, s.last_pos) == (600.0, 0.0, 600.0)
    # The TV's clock is the film's own, so the subtitles stay where they are.
    assert kw["subtitles"].endswith("/subs/1/e4.vtt?start=0.000")
    assert kw["subtitles_lang"] == "en" and m.relays == {}


def test_subtitles_of_a_stream_are_counted_from_its_start(film):
    m, _, _, options = film
    m.play("tv", media.get("1"), 2, "e4", 1200.0)
    assert options[-1][1]["subtitles"].endswith("/subs/1/e4.vtt?start=1200.000")


def test_a_stop_while_the_film_is_prepared_wins(film, monkeypatch):
    m, tv, made, _ = film
    before = m.sessions["tv"]

    def stopped_meanwhile(self, cancelled):
        m._bump("tv")
        return not cancelled()

    monkeypatch.setattr(hls.Film, "wait_ready", stopped_meanwhile)
    assert m.play("tv", media.get("1"), 2, None, 1200.0) is None
    assert made[1].stopped and m.sessions["tv"] is before and len(tv.loads) == 1


@pytest.mark.parametrize(("asked", "sent"), [(0.4, 0.4), (7, 1.0), (-1, 0.0)])
def test_volume_is_kept_in_range(asked, sent):
    m = cast.CastManager()
    got = []
    m.get = lambda uuid: SimpleNamespace(media_controller=None, set_volume=got.append)
    m.control("tv", "volume", asked)
    assert got == [sent]


def test_mute_toggles():
    m = cast.CastManager()
    got = []
    tv = SimpleNamespace(media_controller=None, set_volume_muted=got.append,
                         status=SimpleNamespace(volume_muted=True))
    m.get = lambda uuid: tv
    m.control("tv", "mute")
    tv.status.volume_muted = False
    m.control("tv", "mute")
    assert got == [False, True]


def test_server_shutdown_saves_and_cleans_up(film):
    m, tv, (relay,), _ = film
    m._casts["tv"] = tv
    tv.disconnect = lambda timeout: tv.loads.append("disconnect")
    tv.media_controller.status.content_id = m.sessions["tv"].url
    tv.media_controller.status.adjusted_current_time = 120.0
    m.queue_next("tv", m.sessions["tv"], m._generation("tv"), delay=30)
    timer = m.pending["tv"].timer
    m.stop()
    assert progress.Progress(progress.store.path).get("1")["pos"] == 720.0
    assert relay.stopped and tv.loads[-1] == "disconnect"
    timer.join(1)
    assert m.pending == {} and not timer.is_alive()


def test_lan_address_skips_a_tv_with_no_route(monkeypatch):
    monkeypatch.setattr(cast, "settings", replace(cast.settings, known_hosts=["10.0.0.9"]))

    def route(host):
        if host == "10.0.0.9":
            raise OSError("unreachable")
        return "192.168.0.5"

    monkeypatch.setattr(cast, "local_ip_for", route)
    assert cast.lan_ip() == "192.168.0.5"
