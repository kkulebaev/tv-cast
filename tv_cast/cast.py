import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import pychromecast
from pychromecast.config import APP_MEDIA_RECEIVER
from pychromecast.controllers.media import (
    METADATA_TYPE_GENERIC,
    METADATA_TYPE_MOVIE,
    STREAM_TYPE_BUFFERED,
    STREAM_TYPE_LIVE,
    MediaStatusListener,
)
from pychromecast.error import PyChromecastError

from . import live, media, progress
from .config import settings

log = logging.getLogger("tvcast.cast")
# Long enough to reach the remote and cancel, short enough not to wait through an idle screen.
AUTOPLAY_DELAY = 10.0
# A load that hasn't started playing by then is stuck: the receiver sometimes sits on BUFFERING
# for minutes with its socket buffer full, while the same URL loaded again starts at once.
STALL_LIMIT = 25.0
# The receiver may open a stream twice while loading it; a request this long after playback
# began means it lost the connection.
REOPEN_AFTER = 10.0
RECOVER_TRIES = 3
# How long a TV that dropped off Wi-Fi gets to come back.
RECONNECT_LIMIT = 60.0


@dataclass
class Session:
    item_id: str
    title: str
    mode: media.Mode
    reason: str
    audio_index: int | None
    sub_key: str | None
    force_transcode: bool
    duration: float
    url: str = ""
    # Streamed (remux/transcode) output always starts at t=0, so the receiver's clock
    # is relative to where ffmpeg was told to start.
    offset: float = 0.0
    # Film time last seen by the tracker; tells a real ending from a stream that broke off.
    last_pos: float = 0.0
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    # Set for a Twitch channel: no file behind it, so no position, no "watched", no next episode.
    channel: str | None = None
    playing_at: float | None = None
    buffering_at: float | None = None
    # One reload per load the user asked for: a file the TV can't play isn't retried forever.
    retried: bool = False
    paused: bool = False
    recovering: bool = False
    # Recoveries in a row without a minute of film between them: a spot the TV can't get past
    # must not be replayed forever.
    recoveries: int = 0


@dataclass
class NextUp:
    item: media.Item
    audio_index: int | None
    sub_key: str | None
    force_transcode: bool
    at: float
    # The device generation the episode was queued in; see CastManager._bump.
    gen: int = 0
    timer: threading.Timer | None = None


class _Listener(MediaStatusListener):
    def __init__(self, manager: "CastManager", uuid: str):
        self.manager, self.uuid = manager, uuid

    def new_media_status(self, status):
        self.manager.note_state(self.uuid, status)
        # A seek in a piped stream reloads the URL and reports the old one as IDLE/INTERRUPTED,
        # so only the end of the current URL closes the session. ERROR keeps it for its message.
        if status.player_state == "IDLE" and status.idle_reason == "ERROR":
            self.manager.on_error(self.uuid, status.content_id)
        if status.player_state != "IDLE" or status.idle_reason not in ("FINISHED", "CANCELLED"):
            return
        session = self.manager.sessions.get(self.uuid)
        if session and status.content_id == session.url:
            if status.idle_reason == "FINISHED":
                self.manager.on_finished(self.uuid, session, status.current_time)
            self.manager.end_session(self.uuid, session)

    def load_media_failed(self, queue_item_id, error_code):
        session = self.manager.sessions.get(self.uuid)
        if session:
            session.error = f"телевизор не смог открыть поток (код {error_code})"
        log.warning("load failed on %s: %s", self.uuid, error_code)


def next_for(session, gen: int = 0) -> NextUp | None:
    """The episode after the session's one, with its audio and subtitles matched to it."""
    item = media.get(session.item_id)
    nxt = media.next_episode(item) if item else None
    if nxt is None:
        return None
    prev, probe = media.probe(item), media.probe(nxt)
    return NextUp(
        item=nxt,
        audio_index=media.match_audio(prev, session.audio_index, probe),
        sub_key=media.match_sub(prev, session.sub_key, probe),
        force_transcode=session.force_transcode,
        at=time.time(),
        gen=gen,
    )


def episode_label(item: media.Item) -> str:
    if item.series:
        return f"{item.series} · {media.episode_label(item)}"
    return item.title


def local_ip_for(host: str) -> str:
    # The default route goes through the VPN tunnel; asking the kernel for the route to
    # the TV itself yields the LAN address the TV can actually reach.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 8009))
        return s.getsockname()[0]


def lan_ip() -> str | None:
    # Routing toward a known TV rather than the internet keeps the VPN tunnel address
    # out of the answer: only the LAN address is reachable from the phone and the TV.
    for host in [*settings.known_hosts, "192.168.0.1"]:
        try:
            return local_ip_for(host)
        except OSError:
            continue
    return None


class CastManager:
    def __init__(self):
        self._casts: dict[str, pychromecast.Chromecast] = {}
        self._lock = threading.Lock()
        self._browser = None
        self._stopping = threading.Event()
        self.sessions: dict[str, Session] = {}
        self.pending: dict[str, NextUp] = {}
        self._gen: dict[str, int] = {}
        self._play_locks: dict[str, threading.Lock] = {}
        # Why the last autoplay didn't start; shown in the player until the user acts.
        self.errors: dict[str, str] = {}
        # The episode that just ended, so "next" still works once its session is gone.
        self.finished: dict[str, Session] = {}
        self.lives: dict[str, live.Stream] = {}

    def start(self):
        self._browser = pychromecast.get_chromecasts(
            blocking=False, callback=self._on_cast, known_hosts=settings.known_hosts
        )
        # Positions are saved here rather than from the web page, so they survive a closed
        # browser or a phone that went to sleep.
        threading.Thread(target=self._track, name="tvcast-progress", daemon=True).start()

    def _track(self):
        while not self._stopping.wait(10):
            for uuid in list(self.sessions):
                self.save(uuid, flush=False)
                self.check_stall(uuid)
            self.save(None)
            for uuid, stream in list(self.lives.items()):
                if not stream.alive:
                    self._live_ended(uuid, stream)

    def note_state(self, uuid: str, status):
        session = self.sessions.get(uuid)
        if session is None or status.content_id != session.url:
            return
        now = time.time()
        state = status.player_state
        if state == "BUFFERING":
            if session.buffering_at is None:
                session.buffering_at = now
            return
        if state in ("PLAYING", "PAUSED"):
            session.paused = state == "PAUSED"
        if state == "PLAYING":
            if session.playing_at is None:
                session.playing_at = now
                log.info("%s started on %s after %.1f s", session.title, uuid,
                         now - session.started_at)
            elif session.buffering_at is not None and now - session.buffering_at >= 2:
                log.info("%s rebuffered on %s for %.1f s", session.title, uuid,
                         now - session.buffering_at)
        session.buffering_at = None

    def check_stall(self, uuid: str):
        session = self.sessions.get(uuid)
        if (session is None or session.channel or session.playing_at or session.retried
                or session.buffering_at is None
                or time.time() - session.buffering_at < STALL_LIMIT):
            return
        item = media.get(session.item_id)
        if item is None:
            return
        session.retried = True
        with self._lock:
            gen = self._gen.get(uuid, 0)
        log.warning("%s stuck buffering on %s for %.0f s; loading it again", session.title, uuid,
                    time.time() - session.buffering_at)
        # Off the tracker thread: a load blocks for up to 20 s while positions wait to be saved.
        threading.Thread(target=self._reload, args=(uuid, session, item, gen),
                         daemon=True).start()

    def _reload(self, uuid: str, session: Session, item: media.Item, gen: int):
        try:
            # gen makes a play or stop since then win over this reload.
            new = self.play(uuid, item, session.audio_index, session.sub_key, session.last_pos,
                            session.force_transcode, gen=gen)
        except Exception:
            log.exception("could not reload %s on %s", session.title, uuid)
            return
        if new is not None:
            new.retried = True

    def on_error(self, uuid: str, url: str):
        session = self.sessions.get(uuid)
        if session is not None and session.url == url:
            self._recover(uuid, session)

    def reopened(self, host: str, path: str) -> bool:
        """Whether this request is a TV asking again for a stream it was already playing.

        After losing the connection the receiver opens the URL anew and expects the bytes that
        come next, but a piped stream can only start over, and the decoder fails on that. So the
        request is to be refused: the film gets loaded again from where it stopped."""
        with self._lock:
            found = next(((u, s) for u, s in self.sessions.items()
                          if s.url.endswith(path) and u in self._casts
                          and self._casts[u].cast_info.host == host), None)
        if found is None:
            return False
        uuid, session = found
        if session.recovering:
            return True
        if session.playing_at is None or time.time() - session.playing_at < REOPEN_AFTER:
            return False
        return self._recover(uuid, session)

    def _recover(self, uuid: str, session: Session) -> bool:
        item = media.get(session.item_id)
        with self._lock:
            if session.recovering:
                return True
            # A paused film must not start playing by itself.
            if (item is None or session.channel or session.playing_at is None or session.paused
                    or self.sessions.get(uuid) is not session):
                return False
            streak = session.recoveries if session.last_pos - session.offset < 60 else 0
            if streak >= RECOVER_TRIES:
                return False
            session.recovering = True
            gen = self._gen.get(uuid, 0)
        log.warning("%s lost its stream on %s at %.0f s; resuming", session.title, uuid,
                    session.last_pos)
        # Called from the socket thread and from a web request; a load would block either.
        threading.Thread(target=self._resume, args=(uuid, session, item, gen, streak + 1),
                         daemon=True).start()
        return True

    def _resume(self, uuid: str, lost: Session, item: media.Item, gen: int, recoveries: int):
        current, pos = lost, lost.last_pos
        for _ in range(RECOVER_TRIES):
            if not self._wait(lambda: self._connected(uuid), RECONNECT_LIMIT):
                break
            # Stopped from the TV's own remote, which leaves the generation as it was.
            if self.sessions.get(uuid) is not current or self._other_app(uuid):
                return
            try:
                new = self.play(uuid, item, lost.audio_index, lost.sub_key, pos,
                                lost.force_transcode, gen=gen)
            except Exception:
                log.exception("could not resume %s on %s", lost.title, uuid)
                current = self.sessions.get(uuid)
                if current is None:
                    return
                self._stopping.wait(2)
                continue
            if new is None:
                return
            new.retried, new.recoveries, current = True, recoveries, new
            # A command sent into a connection that is dying gets lost without an error.
            if self._wait(lambda s=new: s.playing_at or self.sessions.get(uuid) is not s,
                          STALL_LIMIT):
                return
        if self._stopping.is_set():
            return
        log.warning("gave up resuming %s on %s", lost.title, uuid)
        current.recovering = False
        current.error = "связь с телевизором прервалась, продолжить не удалось"

    def _other_app(self, uuid: str) -> bool:
        with self._lock:
            cast = self._casts.get(uuid)
        return cast is not None and cast.app_id not in (None, APP_MEDIA_RECEIVER)

    def _connected(self, uuid: str) -> bool:
        with self._lock:
            cast = self._casts.get(uuid)
        return cast is not None and cast.socket_client.is_connected

    def _wait(self, ready, limit: float) -> bool:
        deadline = time.monotonic() + limit
        while not ready():
            if time.monotonic() >= deadline or self._stopping.wait(0.2):
                return False
        return True

    def _drop_live(self, uuid: str):
        with self._lock:
            stream = self.lives.pop(uuid, None)
        if stream:
            stream.stop()

    def _live_ended(self, uuid: str, stream: live.Stream):
        with self._lock:
            if self.lives.get(uuid) is not stream:
                return
            del self.lives[uuid]
            session = self.sessions.get(uuid)
            on_tv = session is not None and session.url.endswith(f"/{stream.key}/{live.PLAYLIST}")
            if on_tv:
                del self.sessions[uuid]
                self.errors[uuid] = live.ended(stream.channel)
            cast = self._casts.get(uuid)
        stream.stop()
        log.info("twitch.tv/%s ended on %s", stream.channel, uuid)
        if cast is not None and on_tv:
            # The receiver would otherwise sit on the last frame, buffering forever.
            try:
                cast.media_controller.stop()
                cast.quit_app()
            except Exception:
                log.exception("could not stop %s after the stream ended", uuid)

    def live_file(self, key: str, name: str):
        with self._lock:
            stream = next((s for s in self.lives.values() if s.key == key), None)
        return stream.file(name) if stream else None

    def save(self, uuid: str | None, flush: bool = True):
        # Saving is a side effect: a full disk or a flaky TV must not break playback control
        # or kill the tracker thread for the rest of the run.
        try:
            if uuid is not None:
                self.record(uuid)
            if flush:
                progress.store.flush()
        except Exception:
            log.exception("could not save watch progress")

    def finish(self, session: Session):
        try:
            if session.duration > 0:
                progress.store.update(session.item_id, session.duration, session.duration)
            else:
                progress.store.set_watched(session.item_id, True)
            progress.store.flush()
        except Exception:
            log.exception("could not mark %s watched", session.item_id)

    def _bump(self, uuid: str) -> int:
        """Marks a user action on the device (play, stop, cancel) and drops a queued episode.

        Autoplay works from the generation it was queued in, so a countdown or a launch already
        under way gives up instead of overriding what the user just did."""
        with self._lock:
            gen = self._gen[uuid] = self._gen.get(uuid, 0) + 1
            up = self.pending.pop(uuid, None)
            self.errors.pop(uuid, None)
        if up and up.timer:
            up.timer.cancel()
        return gen

    def _play_lock(self, uuid: str) -> threading.Lock:
        with self._lock:
            return self._play_locks.setdefault(uuid, threading.Lock())

    def on_finished(self, uuid: str, session: Session, current_time: float | None = None):
        if session.channel:
            return
        # Kept even for a stream that broke off: "next" is still a fair request then.
        self.finished[uuid] = session
        pos = max(session.last_pos, session.offset + (current_time or 0))
        # A stream whose ffmpeg died mid-film also ends as FINISHED on the receiver.
        if session.duration > 0 and not progress.is_finished(pos, session.duration):
            log.warning("%s ended at %.0f of %.0f s; not marking it watched",
                        session.title, pos, session.duration)
            return
        self.finish(session)
        if settings.autoplay:
            with self._lock:
                gen = self._gen.get(uuid, 0)
            # Runs on pychromecast's socket thread, and queueing probes the next file.
            threading.Thread(target=self.queue_next, args=(uuid, session, gen),
                             daemon=True).start()

    def next_for(self, session: Session, gen: int = 0) -> NextUp | None:
        return next_for(session, gen)

    def queue_next(self, uuid: str, session: Session, gen: int, delay: float = AUTOPLAY_DELAY):
        try:
            up = self.next_for(session, gen)
        except Exception:
            log.exception("could not prepare the episode after %s", session.title)
            self._fail(uuid, gen, "не удалось прочитать следующую серию")
            return
        if up is None:
            return
        up.at = time.time() + delay
        up.timer = threading.Timer(delay, self._start_next, (uuid, up))
        up.timer.daemon = True
        with self._lock:
            # Probing took a while; if the user played or stopped something meanwhile, the
            # episode that ended is no longer what the TV is about.
            if self._gen.get(uuid, 0) != gen:
                return
            old = self.pending.pop(uuid, None)
            self.pending[uuid] = up
        if old and old.timer:
            old.timer.cancel()
        up.timer.start()

    def _start_next(self, uuid: str, up: NextUp):
        with self._lock:
            if self.pending.get(uuid) is not up:
                return
            del self.pending[uuid]
            gen = up.gen
            cast = self._casts.get(uuid)
        if cast is not None and cast.app_id not in (None, APP_MEDIA_RECEIVER):
            log.info("not starting %s: %s is open on the TV", up.item.rel, cast.app_display_name)
            self._fail(uuid, gen, f"{episode_label(up.item)} не запущена: на телевизоре "
                                  f"открыто {cast.app_display_name or 'другое приложение'}")
            return
        try:
            self.play(uuid, up.item, up.audio_index, up.sub_key, 0.0, up.force_transcode,
                      gen=gen)
        except Exception:
            log.exception("could not start %s", up.item.rel)
            self._fail(uuid, gen, f"не удалось запустить {episode_label(up.item)}")

    def _fail(self, uuid: str, gen: int, message: str):
        with self._lock:
            # A user action since then has made the failure irrelevant.
            if self._gen.get(uuid, 0) == gen:
                self.errors[uuid] = message

    def cancel_next(self, uuid: str):
        self._bump(uuid)

    def record(self, uuid: str):
        session = self.sessions.get(uuid)
        with self._lock:
            cast = self._casts.get(uuid)
        if session is None or cast is None or session.channel:
            return
        # The clock is extrapolated from the last status, so it would run on without the TV.
        if not cast.socket_client.is_connected:
            return
        ms = cast.media_controller.status
        # Between a seek and the new load the receiver still reports the old URL's clock.
        if ms.content_id != session.url or ms.player_state not in ("PLAYING", "PAUSED"):
            return
        session.last_pos = session.offset + (ms.adjusted_current_time or 0)
        progress.store.update(session.item_id, session.last_pos, session.duration)

    def stop(self):
        self._stopping.set()
        for uuid in list(self.pending):
            self.cancel_next(uuid)
        for uuid in list(self.sessions):
            self.save(uuid, flush=False)
        self.save(None)
        for uuid in list(self.lives):
            self._drop_live(uuid)
        if self._browser:
            self._browser.stop_discovery()
        for cast in self._casts.values():
            cast.disconnect(timeout=2)

    def _on_cast(self, cast: pychromecast.Chromecast):
        uuid = str(cast.uuid)
        with self._lock:
            if uuid in self._casts:
                return
            self._casts[uuid] = cast
        cast.media_controller.register_status_listener(_Listener(self, uuid))
        cast.start()
        log.info("found %s (%s) at %s", cast.cast_info.friendly_name,
                 cast.cast_info.model_name, cast.cast_info.host)

    def devices(self) -> list[dict]:
        with self._lock:
            casts = list(self._casts.items())
        return [
            {
                "id": uuid,
                "name": c.cast_info.friendly_name,
                "model": c.cast_info.model_name,
                "host": c.cast_info.host,
                "connected": c.socket_client.is_connected,
            }
            for uuid, c in casts
        ]

    def end_session(self, uuid: str, session: Session):
        # Listener callbacks run on pychromecast's thread; a play() that just stored a new
        # session must not lose it to a stale check.
        with self._lock:
            ended = self.sessions.get(uuid) is session
            if ended:
                del self.sessions[uuid]
        if ended and session.channel:
            self._drop_live(uuid)

    def get(self, uuid: str) -> pychromecast.Chromecast:
        with self._lock:
            cast = self._casts.get(uuid)
        if cast is None:
            raise KeyError(uuid)
        cast.wait(timeout=10)
        return cast

    def play(
        self,
        uuid: str,
        item: media.Item,
        audio_index: int | None = None,
        sub_key: str | None = None,
        start: float = 0.0,
        force_transcode: bool = False,
        gen: int | None = None,
    ) -> Session | None:
        """Without gen this is the user's choice and supersedes any queued autoplay. Autoplay
        passes the generation it was queued in and gives up (None) if the user acted since."""
        if gen is None:
            gen = self._bump(uuid)
        # One load at a time per TV, so an autoplay launch and a click can't interleave.
        with self._play_lock(uuid):
            return self._play(uuid, item, audio_index, sub_key, start, force_transcode, gen)

    def _play(self, uuid: str, item: media.Item, audio_index: int | None, sub_key: str | None,
              start: float, force_transcode: bool, gen: int) -> Session | None:
        cast = self.get(uuid)
        # The new load replaces the session; the episode being left keeps its last seconds.
        if uuid in self.sessions:
            self.save(uuid)
        probe = media.probe(item)
        mode, reason = media.plan(probe, audio_index, force_transcode)
        base = f"http://{local_ip_for(cast.cast_info.host)}:{settings.port}"

        if mode == "direct":
            url = f"{base}/media/{item.id}{item.path.suffix.lower()}"
            content_type = "video/webm" if item.path.suffix.lower() == ".webm" else "video/mp4"
            offset, current_time = 0.0, start
        else:
            if mode == "remux":
                start = media.keyframe_before(item, start)
            q = f"mode={mode}&start={start:.3f}"
            if audio_index is not None:
                q += f"&audio={audio_index}"
            url = f"{base}/stream/{item.id}.mp4?{q}"
            content_type = "video/mp4"
            offset, current_time = start, 0.0

        subtitles = None
        sub_lang = "und"
        if sub_key:
            subtitles = f"{base}/subs/{item.id}/{quote(sub_key)}.vtt?start={offset:.3f}"
            track = next((s for s in probe.subtitles if s.key == sub_key), None)
            sub_lang = media.bcp47(track.lang if track else "")

        session = Session(
            item_id=item.id, title=item.title, mode=mode, reason=reason,
            audio_index=audio_index, sub_key=sub_key, force_transcode=force_transcode,
            duration=probe.duration, url=url, offset=offset, last_pos=offset + current_time,
        )
        with self._lock:
            if self._gen.get(uuid, 0) != gen:
                log.info("not starting %s: superseded on %s", item.rel, uuid)
                return None
            self.sessions[uuid] = session
            # Whatever ended before is no longer what "next" or the player's notes are about.
            self.finished.pop(uuid, None)
            self.errors.pop(uuid, None)
        self._drop_live(uuid)
        log.info("play %s on %s: %s (%s) %s", item.rel, uuid, mode, reason, url)

        mc = cast.media_controller
        mc.play_media(
            url, content_type,
            title=item.title,
            current_time=current_time or None,
            stream_type=STREAM_TYPE_BUFFERED,
            metadata={"metadataType": METADATA_TYPE_MOVIE, "title": item.title},
            subtitles=subtitles,
            subtitles_lang=sub_lang,
        )
        mc.block_until_active(timeout=20)
        return session

    def play_live(self, uuid: str, channel: str, quality: str = "best",
                  start: int = 0) -> Session | None:
        """Waits for the first segments before casting, so it can take tens of seconds; a play
        or stop meanwhile cancels it (None)."""
        gen = self._bump(uuid)
        with self._play_lock(uuid):
            cast = self.get(uuid)
            if uuid in self.sessions:
                self.save(uuid)
            stream = live.Stream(channel, quality, start)
            try:
                stream.start()
                ready = stream.wait_ready(lambda: self._gen.get(uuid, 0) != gen)
            except Exception:
                stream.stop()
                raise
            base = f"http://{local_ip_for(cast.cast_info.host)}:{settings.port}"
            url = f"{base}/live/{stream.key}/{live.PLAYLIST}"
            title = stream.title
            session = Session(
                item_id="", title=title, mode="live",
                reason=live.describe(channel, quality, start), audio_index=None, sub_key=None,
                force_transcode=False, duration=0.0, url=url,
                channel=channel,
            )
            with self._lock:
                old = None
                if ready and self._gen.get(uuid, 0) == gen:
                    old = self.lives.pop(uuid, None)
                    self.lives[uuid] = stream
                    self.sessions[uuid] = session
                    self.finished.pop(uuid, None)
                    self.errors.pop(uuid, None)
                else:
                    ready = False
            if not ready:
                log.info("not starting twitch.tv/%s: superseded on %s", channel, uuid)
                stream.stop()
                return None
            if old:
                old.stop()
            log.info("live twitch.tv/%s (%s) on %s: %s", channel, quality, uuid, url)
            mc = cast.media_controller
            mc.play_media(
                url, "application/x-mpegURL",
                title=title,
                stream_type=STREAM_TYPE_LIVE,
                metadata={"metadataType": METADATA_TYPE_GENERIC, "title": title,
                          "subtitle": "Twitch"},
            )
            mc.block_until_active(timeout=20)
            return session

    def control(self, uuid: str, action: str, value: float | None = None):
        try:
            return self._control(uuid, action, value)
        except PyChromecastError as e:
            # A receiver busy buffering a stream can leave a command unanswered for good.
            raise RuntimeError("телевизор не ответил на команду, попробуйте ещё раз") from e

    def _control(self, uuid: str, action: str, value: float | None = None):
        cast = self.get(uuid)
        mc = cast.media_controller
        session = self.sessions.get(uuid)
        match action:
            case "play":
                mc.play()
            case "pause":
                mc.pause()
            case "stop":
                self._bump(uuid)
                self.finished.pop(uuid, None)
                # Waits out a launch already past its last check, so it can't restart the TV.
                with self._play_lock(uuid):
                    self.save(uuid)
                    mc.stop()
                    # Otherwise the receiver lingers on its idle cast screen for minutes.
                    cast.quit_app()
                    self.sessions.pop(uuid, None)
                self._drop_live(uuid)
            case "seek":
                target = max(0.0, float(value or 0))
                if session and session.channel:
                    return
                if session and session.mode != "direct":
                    # A piped stream has no byte ranges to seek in: restart ffmpeg there.
                    item = media.get(session.item_id)
                    if item:
                        self.play(uuid, item, session.audio_index, session.sub_key,
                                  target, session.force_transcode)
                else:
                    if session:
                        # Lets a FINISHED right after a jump to the credits count as watched.
                        session.last_pos = target
                    mc.seek(target)
            case "next":
                with self._lock:
                    up = self.pending.get(uuid)
                # Right after an episode ends its session is gone, but "next" still means
                # the one after it, even while autoplay is still probing.
                base = session or self.finished.get(uuid)
                if up is None and base is not None:
                    try:
                        up = self.next_for(base)
                    except Exception as e:
                        raise RuntimeError("не удалось прочитать следующую серию") from e
                if up is not None:
                    # A user action: a countdown or an autoplay still being prepared stands down.
                    # The generation stays local: the timer thread may hold the same NextUp.
                    gen = self._bump(uuid)
                    try:
                        self.play(uuid, up.item, up.audio_index, up.sub_key, 0.0,
                                  up.force_transcode, gen=gen)
                    except (KeyError, RuntimeError):
                        raise
                    except Exception as e:
                        raise RuntimeError(
                            f"не удалось запустить {episode_label(up.item)}") from e
            case "cancel_next":
                self.cancel_next(uuid)
            case "volume":
                cast.set_volume(max(0.0, min(1.0, float(value or 0))))
            case "mute":
                cast.set_volume_muted(not cast.status.volume_muted)
            case _:
                raise ValueError(action)

    def status(self, uuid: str) -> dict:
        cast = self.get(uuid)
        ms = cast.media_controller.status
        session = self.sessions.get(uuid)
        # Another app opened on the TV; the grace period covers our own receiver still launching.
        if (session and cast.app_id not in (None, APP_MEDIA_RECEIVER)
                and time.time() - session.started_at > 30):
            self.end_session(uuid, session)
            session = None
        offset = session.offset if session else 0.0
        duration = session.duration if session else (ms.duration or 0)
        up = self.pending.get(uuid)
        after = None if session else self.finished.get(uuid)
        return {
            "error": self.errors.get(uuid),
            # What just ended, so the player can still offer the episode after it.
            "after": after.item_id if after else None,
            "next_up": None if up is None else {
                "item_id": up.item.id,
                "series": up.item.series,
                "season": up.item.season,
                "episode": up.item.episode,
                "in": max(0.0, up.at - time.time()),
            },
            "app": cast.app_display_name,
            "state": ms.player_state,
            "idle_reason": ms.idle_reason,
            "position": offset + (ms.adjusted_current_time or 0),
            "duration": duration,
            "volume": cast.status.volume_level if cast.status else None,
            "muted": cast.status.volume_muted if cast.status else None,
            "session": None if session is None else {
                "item_id": session.item_id,
                "title": session.title,
                "mode": session.mode,
                "reason": session.reason,
                "audio_index": session.audio_index,
                "sub_key": session.sub_key,
                "transcode": session.force_transcode,
                "error": session.error,
                "channel": session.channel,
            },
        }


manager = CastManager()
