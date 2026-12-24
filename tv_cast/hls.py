"""HLS written to disk by ffmpeg and served from there: what the TV plays instead of a pipe.

A TV that lost Wi-Fi for a moment asks for the segment it missed and plays on, which a pipe
can't give it."""
import logging
import os
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from . import media
from .config import settings

log = logging.getLogger("tvcast.hls")
PLAYLIST = media.HLS_PLAYLIST
MASTER = media.HLS_MASTER
READY_SEGMENTS = 3
READY_TIMEOUT = 40.0
ENDLIST = "#EXT-X-ENDLIST"
# The TV knows the playlist as of its last refresh, so it can't jump to what was just written.
SEEK_SLACK = 20.0
DISK_RESERVE = 1 << 30
MEDIA_TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t",
               ".m4s": "video/iso.segment", ".mp4": "video/mp4"}


class Relay:
    """ffmpeg writing segments into a directory of its own, for one TV."""

    def __init__(self, folder: Path):
        # Part of the URL the TV gets; a stale URL from a previous stream must not resolve.
        self.key = secrets.token_hex(8)
        self.dir = folder
        self.playlist = self.dir / PLAYLIST
        self._procs: list[subprocess.Popen] = []

    @property
    def alive(self) -> bool:
        return bool(self._procs) and all(p.poll() is None for p in self._procs)

    def failure(self) -> str:
        """Why nothing came out, in words for the player."""
        raise NotImplementedError

    def text(self, name: str) -> str | None:
        """A playlist's text. Read whole: ffmpeg replaces the file while the TV downloads it."""
        if name not in (PLAYLIST, MASTER):
            return None
        try:
            return (self.dir / name).read_text()
        except FileNotFoundError:
            return None

    def file(self, name: str) -> Path | None:
        if not media.HLS_FILE.fullmatch(name):
            return None
        path = self.dir / name
        return path if path.is_file() else None

    def ready(self) -> bool:
        text = self.text(PLAYLIST) or ""
        count = text.count("#EXTINF")
        return count >= READY_SEGMENTS or (count > 0 and ENDLIST in text)

    def wait_ready(self, cancelled: Callable[[], bool] = lambda: False,
                   timeout: float = READY_TIMEOUT, every: float = 0.2) -> bool:
        """False when cancelled; the receiver gives up on a playlist with too few segments."""
        deadline = time.monotonic() + timeout
        while True:
            if cancelled():
                return False
            # Asked before looking at the playlist: ffmpeg may finish between the two.
            alive = self.alive
            if self.ready():
                return True
            if not alive or time.monotonic() > deadline:
                raise RuntimeError(self.failure())
            time.sleep(every)

    def stop(self):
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
                p.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


class Film(Relay):
    """A film from `start` on. Segments stay until the film is stopped, so the TV can go back."""

    def __init__(self, item: media.Item, probe: media.Probe, mode: media.Mode,
                 audio_index: int | None, start: float):
        self.item = item
        cmd = media.ffmpeg_hls_cmd(item, probe, mode, audio_index, start)
        settings.cache_dir.mkdir(parents=True, exist_ok=True)
        left = 1 - start / probe.duration if probe.duration > start else 1
        if shutil.disk_usage(settings.cache_dir).free < item.size * left + DISK_RESERVE:
            raise RuntimeError(f"мало места в {settings.cache_dir}: фильм на время просмотра "
                               "пишется туда целиком")
        # The pid tells directories of a server that crashed from those still in use.
        super().__init__(Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=settings.cache_dir)))
        self.cmd = cmd
        master = media.hls_master(item, probe, mode)
        if master:
            (self.dir / MASTER).write_text(master)
        self.entry = MASTER if master else PLAYLIST
        self._reported = False

    def start(self):
        log.info("ffmpeg: %s", " ".join(self.cmd))
        with (self.dir / "ffmpeg.log").open("wb") as err:
            # Own process group: a Ctrl+C in the server's terminal is handled by the server.
            self._procs = [subprocess.Popen(self.cmd, cwd=self.dir, stderr=err,
                                            start_new_session=True)]

    def _errors(self) -> str:
        try:
            return (self.dir / "ffmpeg.log").read_text(errors="ignore").strip()[-500:]
        except FileNotFoundError:
            return ""

    def failure(self) -> str:
        log.warning("no segments of %s: %s", self.item.rel, self._errors())
        return "ffmpeg не смог подготовить фильм, подробности в журнале сервера"

    def text(self, name: str) -> str | None:
        # Asked before reading: a film finished between the two would look like a crash.
        alive = self.alive
        text = super().text(name)
        if text is None:
            return None
        if name == PLAYLIST and ENDLIST not in text and self._procs and not alive:
            # ffmpeg crashed: without an end the TV would wait for the next segment forever.
            if not self._reported:
                self._reported = True
                log.warning("ffmpeg died on %s: %s", self.item.rel, self._errors())
            text += ENDLIST + "\n"
        return text

    def covers(self, t: float) -> bool:
        """Whether the TV can jump to t (from the start of the stream) by itself."""
        text = self.text(PLAYLIST) or ""
        written = sum(float(line[8:].split(",")[0]) for line in text.splitlines()
                      if line.startswith("#EXTINF:"))
        return 0 <= t <= written - (0 if ENDLIST in text else SEEK_SLACK)


def clean_up():
    """Removes what a crashed server left behind; a film takes gigabytes."""
    if not settings.cache_dir.is_dir():
        return
    for path in settings.cache_dir.iterdir():
        pid = path.name.partition("-")[0]
        if path.is_dir() and pid.isdigit() and not Path("/proc", pid).exists():
            shutil.rmtree(path, ignore_errors=True)
