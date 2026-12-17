"""TVs that take a stream only over DLNA (UPnP AV), such as SaluteTV.

SaluteTV also announces itself as a Google Cast device, but refuses Cast connections, so
Twitch and films reach it this way. AVTransport has no subtitle track: films go without them.
"""
import html
import logging
import re
import secrets
import socket
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin

from . import live, media, progress
from .cast import AUTOPLAY_DELAY, NextUp, episode_label, local_ip_for, next_for
from .config import settings

log = logging.getLogger("tvcast.dlna")
AVT = "urn:schemas-upnp-org:service:AVTransport:1"
RC = "urn:schemas-upnp-org:service:RenderingControl:1"
PREFIX = "dlna:"
# The renderer's own player volume, separate from the TV's: it starts low on SaluteTV.
VOLUME = 100
# A short STOPPED happens while the renderer reconnects; longer means stop on the TV remote.
STOPPED_GRACE = 15.0
RESEND_EVERY = 25.0
REDISCOVER_EVERY = 10.0
STATES = {"PLAYING": "PLAYING", "PAUSED_PLAYBACK": "PAUSED", "TRANSITIONING": "BUFFERING",
          "STOPPED": "IDLE", "NO_MEDIA_PRESENT": "IDLE"}


@dataclass
class Renderer:
    id: str
    name: str
    model: str
    host: str
    avt: str
    rc: str | None


@dataclass
class Session:
    title: str
    url: str
    meta: str
    mode: str
    reason: str
    # Twitch: the relay behind the URL.
    stream: live.Stream | None = None
    channel: str | None = None
    quality: str = ""
    # A film: what play() needs to restart it at another point, and where it is.
    item_id: str = ""
    audio_index: int | None = None
    force_transcode: bool = False
    duration: float = 0.0
    # The piped stream starts at t=0, so the renderer's clock is relative to this.
    offset: float = 0.0
    last_pos: float = 0.0
    played: bool = False
    stopped_since: float | None = None
    sent_at: float = 0.0
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    # Read by cast.next_for, which matches it in the next episode; DLNA has no subtitles.
    sub_key: str | None = None
    # In the film URL. SaluteTV fetches the URLs it was given before again after a seek, and
    # each such request would take over the TV's one ffmpeg from the current position.
    key: str = field(default_factory=lambda: secrets.token_hex(6))


def is_dlna(device: str) -> bool:
    return device.startswith(PREFIX)


def ssdp_search(ip: str, wait: float = 2.5) -> set[str]:
    # Multicast goes out of the LAN interface explicitly: by default it leaves through the
    # VPN tunnel and no TV answers.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
        s.bind((ip, 0))
        s.settimeout(0.5)
        msg = (b"M-SEARCH * HTTP/1.1\r\nHOST:239.255.255.250:1900\r\nMAN:\"ssdp:discover\"\r\n"
               b"MX:2\r\nST:urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n")
        found: set[str] = set()
        s.sendto(msg, ("239.255.255.250", 1900))
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                data, _ = s.recvfrom(4096)
            except TimeoutError:
                continue
            m = re.search(r"(?im)^location:\s*(\S+)", data.decode(errors="ignore"))
            if m:
                found.add(m.group(1))
        return found


def parse_description(location: str, desc: str) -> Renderer | None:
    def tag(name: str) -> str:
        m = re.search(rf"<{name}>([^<]*)</{name}>", desc)
        return html.unescape(m.group(1).strip()) if m else ""

    def control(service: str) -> str | None:
        m = re.search(rf"<serviceType>{re.escape(service)}</serviceType>.*?"
                      r"<controlURL>([^<]+)</controlURL>", desc, re.S)
        return urljoin(location, m.group(1).strip()) if m else None

    avt, udn = control(AVT), tag("UDN")
    if not avt or not udn:
        return None
    host = re.sub(r"^\w+://([^:/]+).*", r"\1", location)
    name = tag("friendlyName") or host
    maker = tag("manufacturer")
    return Renderer(id=PREFIX + udn.removeprefix("uuid:"), name=name,
                    model=f"{maker} DLNA" if maker else "DLNA", host=host, avt=avt, rc=control(RC))


def soap(url: str, action: str, body: str = "", service: str = AVT, timeout: float = 5) -> str:
    env = ('<?xml version="1.0" encoding="utf-8"?><s:Envelope '
           'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
           's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
           f'<u:{action} xmlns:u="{service}"><InstanceID>0</InstanceID>{body}</u:{action}>'
           "</s:Body></s:Envelope>")
    req = urllib.request.Request(url, env.encode(), {
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{service}#{action}"'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(errors="ignore")


def _field(xml: str, name: str) -> str | None:
    m = re.search(rf"<{name}>([^<]*)</{name}>", xml)
    return m.group(1) if m else None


def _seconds(value: str | None) -> float | None:
    # A live stream reports junk such as "0-2562047788015:0-12:0-55" for its duration.
    m = re.fullmatch(r"(\d+):(\d{2}):(\d{2})(?:\.\d+)?", value or "")
    return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) if m else None


def didl(title: str, url: str, mime: str = "application/vnd.apple.mpegurl") -> str:
    return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            f'<item id="0" parentID="-1" restricted="1"><dc:title>{html.escape(title)}</dc:title>'
            "<upnp:class>object.item.videoItem</upnp:class>"
            f'<res protocolInfo="http-get:*:{mime}:*">'
            f"{html.escape(url)}</res></item></DIDL-Lite>")


class DlnaManager:
    def __init__(self, lan_ip: Callable[[], str | None]):
        self._lan_ip = lan_ip
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self.renderers: dict[str, Renderer] = {}
        self.sessions: dict[str, Session] = {}
        self.errors: dict[str, str] = {}
        self.pending: dict[str, NextUp] = {}
        # The episode that just ended, so "next" still works once its session is gone.
        self.finished: dict[str, Session] = {}
        self._gen: dict[str, int] = {}
        self._play_locks: dict[str, threading.Lock] = {}
        self._searched_at = -REDISCOVER_EVERY

    def start(self):
        threading.Thread(target=self._discover_loop, name="tvcast-dlna", daemon=True).start()
        threading.Thread(target=self._watch_loop, name="tvcast-dlna-watch", daemon=True).start()

    def stop(self):
        self._stopping.set()
        for device in list(self.pending):
            self._bump(device)
        for device in list(self.sessions):
            self._end(device, send_stop=True)

    def _discover_loop(self):
        # Frequent at first, since a TV that was just switched on answers late.
        delay = 5.0
        while not self._stopping.is_set():
            try:
                self.discover()
            except Exception:
                log.exception("DLNA discovery failed")
            if self._stopping.wait(delay):
                return
            delay = min(delay * 2, 60.0)

    def discover(self):
        ip = self._lan_ip()
        if not ip:
            return
        for location in ssdp_search(ip):
            try:
                with urllib.request.urlopen(location, timeout=5) as r:
                    desc = r.read().decode(errors="ignore")
            except OSError:
                continue
            renderer = parse_description(location, desc)
            if renderer is None:
                continue
            with self._lock:
                known = renderer.id in self.renderers
                self.renderers[renderer.id] = renderer
            if not known:
                log.info("found %s (%s) at %s", renderer.name, renderer.model, renderer.host)

    def devices(self) -> list[dict]:
        with self._lock:
            return [{"id": r.id, "name": r.name, "model": r.model, "host": r.host}
                    for r in self.renderers.values()]

    def get(self, device: str) -> Renderer:
        with self._lock:
            renderer = self.renderers.get(device)
        if renderer is None:
            raise KeyError(device)
        return renderer

    def live_file(self, key: str, name: str):
        with self._lock:
            stream = next((s.stream for s in self.sessions.values()
                           if s.stream and s.stream.key == key), None)
        return stream.file(name) if stream else None

    def is_current(self, key: str) -> bool:
        with self._lock:
            return any(s.key == key for s in self.sessions.values())

    def _bump(self, device: str) -> int:
        """Marks a user action; a queued episode or a launch under way for an older generation
        gives up instead of overriding it."""
        with self._lock:
            gen = self._gen[device] = self._gen.get(device, 0) + 1
            self.errors.pop(device, None)
            up = self.pending.pop(device, None)
        if up and up.timer:
            up.timer.cancel()
        return gen

    def _play_lock(self, device: str) -> threading.Lock:
        with self._lock:
            return self._play_locks.setdefault(device, threading.Lock())

    def _replace(self, device: str, session: Session, gen: int) -> bool:
        """Stores the session unless the user acted since gen; what it replaces is saved and
        released."""
        with self._lock:
            if self._gen.get(device, 0) != gen:
                return False
            old = self.sessions.get(device)
            self.sessions[device] = session
            self.finished.pop(device, None)
            self.errors.pop(device, None)
        if old:
            self._save(old)
            if old.stream:
                old.stream.stop()
        return True

    def play(self, device: str, item: media.Item, audio_index: int | None = None,
             start: float = 0.0, force_transcode: bool = False,
             gen: int | None = None) -> Session | None:
        """Without gen this is the user's choice; autoplay passes the generation it was queued
        in and gets None if the user acted since."""
        renderer = self.get(device)
        if gen is None:
            gen = self._bump(device)
        with self._play_lock(device):
            probe = media.probe(item)
            mode, reason = media.dlna_plan(probe, audio_index, force_transcode)
            if mode == "remux":
                start = media.keyframe_before(item, start)
            session = Session(
                title=item.title, url="", meta="", mode=mode, reason=reason, item_id=item.id,
                audio_index=audio_index, force_transcode=force_transcode,
                duration=probe.duration, offset=start, last_pos=start,
            )
            q = f"mode={mode}&start={start:.3f}&key={session.key}"
            if audio_index is not None:
                q += f"&audio={audio_index}"
            session.url = (f"http://{local_ip_for(renderer.host)}:{settings.port}"
                           f"/stream/{item.id}.ts?{q}")
            session.meta = didl(item.title, session.url, "video/mpeg")
            if not self._replace(device, session, gen):
                log.info("not starting %s: superseded on %s", item.rel, renderer.name)
                return None
            log.info("play %s on %s: %s (%s) %s", item.rel, renderer.name, mode, reason,
                     session.url)
            self._send(renderer, session)
            return session

    def play_live(self, device: str, channel: str, quality: str = "best",
                  start: int = 0) -> Session | None:
        renderer = self.get(device)
        gen = self._bump(device)
        with self._play_lock(device):
            stream = live.Stream(channel, quality, start)
            try:
                stream.start()
                ready = stream.wait_ready(lambda: self._gen.get(device, 0) != gen)
            except Exception:
                stream.stop()
                raise
            url = (f"http://{local_ip_for(renderer.host)}:{settings.port}"
                   f"/live/{stream.key}/{live.PLAYLIST}")
            title = stream.title
            session = Session(title=title, url=url, meta=didl(title, url), mode="live",
                              reason=live.describe(channel, quality, start), stream=stream,
                              channel=channel, quality=quality)
            if not ready or not self._replace(device, session, gen):
                stream.stop()
                return None
            log.info("live twitch.tv/%s (%s) on %s: %s", channel, quality, renderer.name, url)
            self._send(renderer, session)
            return session

    def _send(self, renderer: Renderer, s: Session):
        s.sent_at = time.monotonic()
        # Stop right before a new URI leaves SaluteTV stopped or restarts its renderer (on a
        # new port); a URI set over the one playing switches cleanly.
        if self._transport_state(renderer) not in ("PLAYING", "PAUSED_PLAYBACK",
                                                    "TRANSITIONING"):
            try:
                soap(renderer.avt, "Stop")
            except OSError:
                pass  # nothing was playing
        try:
            soap(renderer.avt, "SetAVTransportURI",
                 f"<CurrentURI>{html.escape(s.url)}</CurrentURI>"
                 f"<CurrentURIMetaData>{html.escape(s.meta)}</CurrentURIMetaData>")
            time.sleep(1.5)
            soap(renderer.avt, "Play", "<Speed>1</Speed>")
            if renderer.rc:
                soap(renderer.rc, "SetMute",
                     "<Channel>Master</Channel><DesiredMute>0</DesiredMute>", RC)
                soap(renderer.rc, "SetVolume",
                     f"<Channel>Master</Channel><DesiredVolume>{VOLUME}</DesiredVolume>", RC)
        except OSError as e:
            log.warning("%s did not take the stream: %s", renderer.name, e)
            self._rediscover()

    def _rediscover(self):
        """A renderer that restarted listens on another port; the resend in check() reaches
        it once discovery has the new address."""
        now = time.monotonic()
        if now - self._searched_at < REDISCOVER_EVERY:
            return
        self._searched_at = now
        threading.Thread(target=self.discover, name="tvcast-dlna-find", daemon=True).start()

    def _save(self, s: Session, flush: bool = True):
        # A full disk must not break playback control or kill the watch thread.
        if not s.item_id or not s.played:
            return
        try:
            progress.store.update(s.item_id, s.last_pos, s.duration)
            if flush:
                progress.store.flush()
        except Exception:
            log.exception("could not save watch progress")

    def _end(self, device: str, send_stop: bool, error: str | None = None):
        with self._lock:
            s = self.sessions.pop(device, None)
            renderer = self.renderers.get(device)
            if s and error:
                self.errors[device] = error
        if s is None:
            return
        if renderer and s.item_id:
            self._position(renderer, s)
        self._save(s)
        if send_stop and renderer:
            try:
                soap(renderer.avt, "Stop")
            except OSError:
                pass
        if s.stream:
            s.stream.stop()

    def _watch_loop(self):
        while not self._stopping.wait(5):
            for device in list(self.sessions):
                try:
                    self.check(device)
                except Exception:
                    log.exception("DLNA watch failed for %s", device)
            try:
                progress.store.flush()
            except Exception:
                log.exception("could not save watch progress")

    def check(self, device: str):
        s, renderer = self.sessions.get(device), self.renderers.get(device)
        if s is None or renderer is None:
            return
        if s.stream and not s.stream.alive:
            self._end(device, send_stop=True,
                      error=live.ended(s.channel))
            return
        state = self._transport_state(renderer)
        now = time.monotonic()
        if state is None:
            self._rediscover()
        if state == "PLAYING":
            s.played, s.stopped_since = True, None
            if s.item_id and self._position(renderer, s) is not None:
                self._save(s, flush=False)
        elif not s.played:
            # The renderer sometimes ignores the first command, e.g. right after it restarts.
            if state != "TRANSITIONING" and now - s.sent_at >= RESEND_EVERY:
                self._send(renderer, s)
        elif state in ("STOPPED", "NO_MEDIA_PRESENT"):
            # The end of the piped film shows up only as STOPPED; the position seen last tells
            # it from the stop button on the TV remote.
            if s.item_id and progress.is_finished(s.last_pos, s.duration):
                self._finished(device, s)
                return
            s.stopped_since = s.stopped_since or now
            if now - s.stopped_since >= STOPPED_GRACE:
                log.info("stopped from the TV: %s", renderer.name)
                self._end(device, send_stop=False)
        else:
            s.stopped_since = None

    def _position(self, renderer: Renderer, s: Session) -> float | None:
        try:
            rel = _seconds(_field(soap(renderer.avt, "GetPositionInfo", timeout=3), "RelTime"))
        except OSError:
            return None
        # Before the new URL loads the renderer still reports the previous stream's clock.
        if rel is None or not s.played:
            return None
        s.last_pos = s.offset + rel
        return s.last_pos

    def _finished(self, device: str, s: Session):
        with self._lock:
            if self.sessions.get(device) is not s:
                return
            del self.sessions[device]
            self.finished[device] = s
            gen = self._gen.get(device, 0)
        try:
            progress.store.update(s.item_id, s.duration, s.duration)
            progress.store.flush()
        except Exception:
            log.exception("could not mark %s watched", s.item_id)
        if settings.autoplay:
            # Probing the next file takes a while; the watch loop has other TVs to look at.
            threading.Thread(target=self.queue_next, args=(device, s, gen), daemon=True).start()

    def queue_next(self, device: str, s: Session, gen: int, delay: float = AUTOPLAY_DELAY):
        try:
            up = next_for(s, gen)
        except Exception:
            log.exception("could not prepare the episode after %s", s.title)
            self._fail(device, gen, "не удалось прочитать следующую серию")
            return
        if up is None:
            return
        up.at = time.time() + delay
        up.timer = threading.Timer(delay, self._start_next, (device, up))
        up.timer.daemon = True
        with self._lock:
            if self._gen.get(device, 0) != gen:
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
        try:
            self.play(device, up.item, up.audio_index, 0.0, up.force_transcode, gen=up.gen)
        except Exception:
            log.exception("could not start %s", up.item.rel)
            self._fail(device, up.gen, f"не удалось запустить {episode_label(up.item)}")

    def _fail(self, device: str, gen: int, message: str):
        with self._lock:
            if self._gen.get(device, 0) == gen:
                self.errors[device] = message

    def _transport_state(self, renderer: Renderer) -> str | None:
        try:
            return _field(soap(renderer.avt, "GetTransportInfo", timeout=3),
                          "CurrentTransportState")
        except OSError:
            return None

    def control(self, device: str, action: str, value: float | None = None):
        renderer = self.get(device)
        s = self.sessions.get(device)
        match action:
            case "stop":
                self._bump(device)
                self.finished.pop(device, None)
                # Waits out a launch already past its last check, so it can't restart the TV.
                with self._play_lock(device):
                    self._end(device, send_stop=True)
            case "play":
                soap(renderer.avt, "Play", "<Speed>1</Speed>")
            case "pause":
                soap(renderer.avt, "Pause")
            case "seek" if s and s.item_id:
                # A piped stream has no byte ranges to seek in: restart ffmpeg there.
                item = media.get(s.item_id)
                if item:
                    self.play(device, item, s.audio_index, max(0.0, float(value or 0)),
                              s.force_transcode)
            case "next":
                with self._lock:
                    up = self.pending.get(device)
                base = s or self.finished.get(device)
                if up is None and base is not None and base.item_id:
                    try:
                        up = next_for(base)
                    except Exception as e:
                        raise RuntimeError("не удалось прочитать следующую серию") from e
                if up is not None:
                    gen = self._bump(device)
                    try:
                        self.play(device, up.item, up.audio_index, 0.0, up.force_transcode,
                                  gen=gen)
                    except (KeyError, RuntimeError):
                        raise
                    except Exception as e:
                        raise RuntimeError(
                            f"не удалось запустить {episode_label(up.item)}") from e
            case "cancel_next":
                self._bump(device)
            case "volume" if renderer.rc:
                level = round(max(0.0, min(1.0, float(value or 0))) * 100)
                soap(renderer.rc, "SetVolume",
                     f"<Channel>Master</Channel><DesiredVolume>{level}</DesiredVolume>", RC)
            case "mute" if renderer.rc:
                muted = self._muted(renderer)
                soap(renderer.rc, "SetMute",
                     f"<Channel>Master</Channel><DesiredMute>{0 if muted else 1}</DesiredMute>",
                     RC)
            case "seek" | "volume" | "mute":
                pass  # a live stream, or a renderer without volume control
            case _:
                raise ValueError(action)

    def _muted(self, renderer: Renderer) -> bool | None:
        try:
            v = _field(soap(renderer.rc, "GetMute", "<Channel>Master</Channel>", RC, 3),
                       "CurrentMute")
        except OSError:
            return None
        return None if v is None else v in ("1", "true")

    def _volume(self, renderer: Renderer) -> float | None:
        try:
            v = _field(soap(renderer.rc, "GetVolume", "<Channel>Master</Channel>", RC, 3),
                       "CurrentVolume")
        except OSError:
            return None
        return int(v) / 100 if v and v.isdigit() else None

    def status(self, device: str) -> dict:
        renderer = self.get(device)
        s = self.sessions.get(device)
        state = self._transport_state(renderer)
        if s and s.item_id and state in ("PLAYING", "PAUSED_PLAYBACK"):
            self._position(renderer, s)
        up = self.pending.get(device)
        after = None if s else self.finished.get(device)
        return {
            "error": self.errors.get(device),
            "after": after.item_id if after else None,
            "next_up": None if up is None else {
                "item_id": up.item.id,
                "series": up.item.series,
                "season": up.item.season,
                "episode": up.item.episode,
                "in": max(0.0, up.at - time.time()),
            },
            "app": None,
            "state": STATES.get(state or "", "UNKNOWN"),
            "idle_reason": None,
            "position": s.last_pos if s else 0.0,
            "duration": s.duration if s else 0,
            "volume": self._volume(renderer) if renderer.rc else None,
            "muted": self._muted(renderer) if renderer.rc else None,
            "session": None if s is None else {
                "item_id": s.item_id, "title": s.title, "mode": s.mode, "reason": s.reason,
                "audio_index": s.audio_index, "sub_key": None,
                "transcode": s.force_transcode, "error": s.error, "channel": s.channel,
            },
        }
