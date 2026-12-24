import json
import logging
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("tvcast.live")
PLAYLIST = "live.m3u8"
# What the HLS muxer below writes; anything else asked for under /live/ is refused.
FILE_RE = re.compile(r"(live\.m3u8|seg\d+\.ts)")
# Twitch logins: 4–25 letters, digits and underscores (a few legacy ones are shorter).
CHANNEL_RE = re.compile(r"[A-Za-z0-9_]{1,25}")
VIDEO_RE = re.compile(r"(?:^|/)videos/([^/]*)")
# Twitch's own share links write it as 1h2m3s; a bare number is seconds.
OFFSET_RE = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?")
READY_SEGMENTS = 3
READY_TIMEOUT = 40.0
# Once a recording is fully relayed the receiver is still about three segments behind:
# ending the session right away would cut off its last seconds.
VOD_TAIL = 30.0


def channel_name(value: str) -> str:
    """Accepts a bare login, a pasted twitch.tv link, or a recording link (videos/<id>)."""
    path = value.strip().rstrip("/").split("?")[0]
    if m := VIDEO_RE.search(path):
        if not m[1].isdigit():
            raise ValueError(f"не похоже на запись Twitch: {value!r}")
        return f"videos/{m[1]}"
    name = path.split("/")[-1].lower()
    if not CHANNEL_RE.fullmatch(name):
        raise ValueError(f"не похоже на Twitch-канал или запись: {value!r}")
    return name


def start_offset(value: str) -> int:
    """Seconds from a recording link's ?t=; 0 when there is none or it is not a recording."""
    path, _, query = value.strip().partition("?")
    if not VIDEO_RE.search(path):
        return 0
    for param in query.split("&"):
        key, _, t = param.partition("=")
        if key == "t" and t and (m := OFFSET_RE.fullmatch(t.lower())):
            h, mins, s = (int(g or 0) for g in m.groups())
            return h * 3600 + mins * 60 + s
    return 0


def clock(seconds: int) -> str:
    h, rest = divmod(seconds, 3600)
    return f"{h}:{rest // 60:02}:{rest % 60:02}" if h else f"{rest // 60}:{rest % 60:02}"


def describe(channel: str, quality: str, start: int = 0) -> str:
    return f"twitch.tv/{channel} · {quality}" + (f" · с {clock(start)}" if start else "")


def is_vod(channel: str) -> bool:
    return channel.startswith("videos/")


def ended(channel: str) -> str:
    what = "запись" if is_vod(channel) else "трансляция"
    return f"{what} twitch.tv/{channel} закончилась"


def commands(channel: str, quality: str, playlist: Path, start: int = 0) -> list[list[str]]:
    offset = ["--hls-start-offset", str(start)] if start and is_vod(channel) else []
    source = ["streamlink", "--loglevel", "warning", *offset, "-O", f"twitch.tv/{channel}",
              quality]
    # streamlink hands a recording over as fast as it downloads; unpaced, the muxer would
    # delete segments long before the TV got to them.
    pace = ["-re"] if is_vod(channel) else []
    # The receiver plays HLS of short segments from the PC rather than Twitch's own playlist:
    # Twitch may be reachable only through the PC's VPN, and the TV doesn't go through it.
    # The receiver starts three target durations behind the live edge, and Twitch hands out
    # its segments in bursts (6 s on some channels): with 2 s segments the TV caught up with
    # the edge between bursts and rebuffered every few seconds.
    hls = ["ffmpeg", "-loglevel", "error", *pace, "-i", "pipe:0", "-c", "copy", "-f", "hls",
           "-hls_time", "4", "-hls_list_size", "10",
           # A recording gets ENDLIST at its end, so the receiver plays out and goes idle.
           "-hls_flags", "delete_segments" if is_vod(channel) else "delete_segments+omit_endlist",
           "-hls_segment_filename", str(playlist.parent / "seg%d.ts"), str(playlist)]
    return [source, hls]


class Stream:
    def __init__(self, channel: str, quality: str = "best", start: int = 0):
        self.channel, self.quality, self.offset = channel, quality, start
        # Part of the URL the TV gets; a stale URL from a previous stream must not resolve.
        self.key = secrets.token_hex(8)
        self.dir = Path(tempfile.mkdtemp(prefix="tvcast-live-"))
        self.playlist = self.dir / PLAYLIST
        self._procs: list[subprocess.Popen] = []
        self._meta: subprocess.Popen | None = None
        self._done_at: float | None = None
        self._title: str | None = None

    def start(self, cmds: list[list[str]] | None = None):
        source, hls = cmds or commands(self.channel, self.quality, self.playlist, self.offset)
        for tool in (source[0], hls[0]):
            if not shutil.which(tool):
                raise RuntimeError(f"не найден {tool}")
        # Own process groups: a Ctrl+C in the server's terminal is handled by the server,
        # which then stops these in order instead of them dying mid-write.
        src = subprocess.Popen(source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        mux = subprocess.Popen(hls, stdin=src.stdout, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        assert src.stdout is not None
        src.stdout.close()
        self._procs = [src, mux]
        if is_vod(self.channel) and cmds is None:
            # Asked alongside the relay so the title costs no extra wait before casting.
            self._meta = subprocess.Popen(
                ["streamlink", "--json", f"twitch.tv/{self.channel}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)

    @property
    def alive(self) -> bool:
        if not self._procs:
            return False
        codes = [p.poll() for p in self._procs]
        if None not in codes:
            if not is_vod(self.channel) or any(codes):
                return False
            self._done_at = self._done_at or time.monotonic()
            return time.monotonic() - self._done_at < VOD_TAIL
        return all(c is None for c in codes)

    @property
    def title(self) -> str:
        if not is_vod(self.channel):
            return self.channel
        if self._title:
            return self._title
        fallback = f"Запись {self.channel.removeprefix('videos/')}"
        if self._meta is None:
            return fallback
        try:
            out, _ = self._meta.communicate(timeout=10)
            meta = json.loads(out)["metadata"]
        except (subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            self._meta.kill()
            return fallback
        finally:
            self._meta = None
        title = meta.get("title") or fallback
        named = f"{meta['author']} · {title}" if meta.get("author") else title
        self._title = named
        return named

    def segments(self) -> int:
        try:
            return self.playlist.read_text().count(".ts")
        except FileNotFoundError:
            return 0

    def wait_ready(self, cancelled: Callable[[], bool] = lambda: False,
                   timeout: float = READY_TIMEOUT, every: float = 0.5) -> bool:
        """False when cancelled; the receiver gives up on a playlist with too few segments."""
        deadline = time.monotonic() + timeout
        while self.segments() < READY_SEGMENTS:
            if cancelled():
                return False
            if not self.alive:
                why = "запись недоступна" if is_vod(self.channel) else "канал офлайн"
                raise RuntimeError(f"twitch.tv/{self.channel} не запустился: {why} "
                                   f"или нет качества {self.quality}")
            if time.monotonic() > deadline:
                raise RuntimeError(f"поток twitch.tv/{self.channel} не пошёл за {timeout:.0f} с")
            time.sleep(every)
        return True

    def stop(self):
        if self._meta and self._meta.poll() is None:
            self._meta.kill()
        for p in self._procs:
            if p.poll() is None:
                try:
                    p.send_signal(signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for p in self._procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        shutil.rmtree(self.dir, ignore_errors=True)
        log.info("stopped twitch.tv/%s", self.channel)

    def file(self, name: str) -> Path | None:
        if not FILE_RE.fullmatch(name):
            return None
        path = self.dir / name
        return path if path.is_file() else None
