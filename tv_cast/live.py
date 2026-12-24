import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import hls

log = logging.getLogger("tvcast.live")
# Twitch logins: 4–25 letters, digits and underscores (a few legacy ones are shorter).
CHANNEL_RE = re.compile(r"[A-Za-z0-9_]{1,25}")
VIDEO_RE = re.compile(r"(?:^|/)videos(?:/|$)")


def channel_name(value: str) -> str:
    """Accepts a bare login or a pasted twitch.tv link."""
    path = value.strip().split("?")[0].rstrip("/")
    # Its last part would pass for a login made of digits.
    if VIDEO_RE.search(path):
        raise ValueError("записи Twitch не поддерживаются, только прямые эфиры")
    name = path.split("/")[-1].lower()
    if not CHANNEL_RE.fullmatch(name):
        raise ValueError(f"не похоже на Twitch-канал: {value!r}")
    return name


def describe(channel: str, quality: str) -> str:
    return f"twitch.tv/{channel} · {quality}"


def ended(channel: str) -> str:
    return f"трансляция twitch.tv/{channel} закончилась"


def commands(channel: str, quality: str, playlist: Path) -> list[list[str]]:
    source = ["streamlink", "--loglevel", "warning", "-O", f"twitch.tv/{channel}", quality]
    # The receiver plays HLS of short segments from the PC rather than Twitch's own playlist:
    # Twitch may be reachable only through the PC's VPN, and the TV doesn't go through it.
    # The receiver starts three target durations behind the live edge, and Twitch hands out
    # its segments in bursts (6 s on some channels): with 2 s segments the TV caught up with
    # the edge between bursts and rebuffered every few seconds.
    mux = ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-c", "copy", "-f", "hls",
           "-hls_time", "4", "-hls_list_size", "10",
           "-hls_flags", "delete_segments+omit_endlist",
           "-hls_segment_filename", str(playlist.parent / "seg%d.ts"), str(playlist)]
    return [source, mux]


class Stream(hls.Relay):
    def __init__(self, channel: str, quality: str = "best"):
        super().__init__(Path(tempfile.mkdtemp(prefix="tvcast-live-")))
        self.channel, self.quality = channel, quality

    def start(self, cmds: list[list[str]] | None = None):
        source, mux_cmd = cmds or commands(self.channel, self.quality, self.playlist)
        for tool in (source[0], mux_cmd[0]):
            if not shutil.which(tool):
                raise RuntimeError(f"не найден {tool}")
        # Own process groups: a Ctrl+C in the server's terminal is handled by the server,
        # which then stops these in order instead of them dying mid-write.
        src = subprocess.Popen(source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        mux = subprocess.Popen(mux_cmd, stdin=src.stdout, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        assert src.stdout is not None
        src.stdout.close()
        self._procs = [src, mux]

    def failure(self) -> str:
        if self.alive:
            return f"поток twitch.tv/{self.channel} не пошёл за {hls.READY_TIMEOUT:.0f} с"
        return (f"twitch.tv/{self.channel} не запустился: канал офлайн "
                f"или нет качества {self.quality}")

    def stop(self):
        super().stop()
        log.info("stopped twitch.tv/%s", self.channel)
