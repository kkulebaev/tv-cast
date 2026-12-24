"""What every kind of TV shares: whose turn it is to start something, and autoplay."""
import logging
import threading
import time
from dataclasses import dataclass
from typing import Protocol

from . import media

log = logging.getLogger("tvcast.playback")
# Long enough to reach the remote and cancel, short enough not to wait through an idle screen.
AUTOPLAY_DELAY = 10.0


class Playable(Protocol):
    """The part of a session that picks the next episode and its tracks."""
    item_id: str
    title: str
    audio_index: int | None
    sub_key: str | None
    force_transcode: bool


@dataclass
class NextUp:
    item: media.Item
    audio_index: int | None
    sub_key: str | None
    force_transcode: bool
    at: float
    # The device generation the episode was queued in; see PlaybackManager._bump.
    gen: int = 0
    timer: threading.Timer | None = None


def next_for(session: Playable, gen: int = 0) -> NextUp | None:
    """The episode after the session's one, with its audio and subtitles matched to it."""
    item = media.get(session.item_id)
    nxt = media.next_episode(item) if item else None
    if item is None or nxt is None:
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


class PlaybackManager[S: Playable]:
    def __init__(self):
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self.sessions: dict[str, S] = {}
        self.pending: dict[str, NextUp] = {}
        # Why the last autoplay didn't start; shown in the player until the user acts.
        self.errors: dict[str, str] = {}
        # The episode that just ended, so "next" still works once its session is gone.
        self.finished: dict[str, S] = {}
        self._gen: dict[str, int] = {}
        self._play_locks: dict[str, threading.Lock] = {}

    def _launch(self, device: str, up: NextUp, gen: int):
        """Plays the episode from its start; gives up if the user acted since gen."""
        raise NotImplementedError

    def _blocked(self, device: str, up: NextUp) -> str | None:
        """Why autoplay must leave the TV alone, in words for the player."""
        return None

    def _generation(self, device: str) -> int:
        # Lock-free, so it can be called with self._lock held (it isn't reentrant).
        return self._gen.get(device, 0)

    def _bump(self, device: str) -> int:
        """Marks a user action on the device (play, stop, cancel) and drops a queued episode.

        Autoplay works from the generation it was queued in, so a countdown or a launch already
        under way gives up instead of overriding what the user just did."""
        with self._lock:
            gen = self._gen[device] = self._generation(device) + 1
            up = self.pending.pop(device, None)
            self.errors.pop(device, None)
        if up and up.timer:
            up.timer.cancel()
        return gen

    def _play_lock(self, device: str) -> threading.Lock:
        """One load at a time per TV, so an autoplay launch and a click can't interleave."""
        with self._lock:
            return self._play_locks.setdefault(device, threading.Lock())

    def _fail(self, device: str, gen: int, message: str):
        with self._lock:
            # A user action since then has made the failure irrelevant.
            if self._generation(device) == gen:
                self.errors[device] = message

    def queue_next(self, device: str, session: S, gen: int, delay: float = AUTOPLAY_DELAY):
        try:
            up = next_for(session, gen)
        except Exception:
            log.exception("could not prepare the episode after %s", session.title)
            self._fail(device, gen, "не удалось прочитать следующую серию")
            return
        if up is None:
            return
        up.at = time.time() + delay
        up.timer = threading.Timer(delay, self._start_next, (device, up))
        up.timer.daemon = True
        with self._lock:
            # Probing took a while; if the user played or stopped something meanwhile, the
            # episode that ended is no longer what the TV is about.
            if self._generation(device) != gen:
                return
            old = self.pending.pop(device, None)
            self.pending[device] = up
        if old and old.timer:
            old.timer.cancel()
        up.timer.start()

    def _start_next(self, device: str, up: NextUp):
        with self._lock:
            if self.pending.get(device) is not up:
                return
            del self.pending[device]
        if why := self._blocked(device, up):
            log.info("not starting %s: %s", up.item.rel, why)
            self._fail(device, up.gen, why)
            return
        try:
            self._launch(device, up, up.gen)
        except Exception:
            log.exception("could not start %s", up.item.rel)
            self._fail(device, up.gen, f"не удалось запустить {episode_label(up.item)}")

    def _play_next(self, device: str, session: S | None):
        """The user's "next": right after an episode ends its session is gone, but this still
        means the one after it, even while autoplay is still probing."""
        with self._lock:
            up = self.pending.get(device)
        base = session or self.finished.get(device)
        if up is None and base is not None and base.item_id:
            try:
                up = next_for(base)
            except Exception as e:
                raise RuntimeError("не удалось прочитать следующую серию") from e
        if up is None:
            return
        # A countdown or an autoplay still being prepared stands down. The generation stays
        # local: the timer thread may hold the same NextUp.
        gen = self._bump(device)
        try:
            self._launch(device, up, gen)
        except (KeyError, RuntimeError):
            raise
        except Exception as e:
            raise RuntimeError(f"не удалось запустить {episode_label(up.item)}") from e

    def _next_status(self, device: str, session: S | None) -> dict:
        up = self.pending.get(device)
        after = None if session else self.finished.get(device)
        return {
            "error": self.errors.get(device),
            # What just ended, so the player can still offer the episode after it.
            "after": after.item_id if after else None,
            "next_up": None if up is None else {
                "item_id": up.item.id,
                "series": up.item.series,
                "season": up.item.season,
                "episode": up.item.episode,
                "in": max(0.0, up.at - time.time()),
            },
        }
