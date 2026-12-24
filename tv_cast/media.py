import functools
import hashlib
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from .config import settings

VIDEO_EXT = {
    ".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m2ts",
    ".wmv", ".flv", ".mpg", ".mpeg",
}
SUB_EXT = {".srt", ".vtt", ".ass", ".ssa"}

# What the Default Media Receiver plays reliably on Google TV. MKV is deliberately not
# here: the receiver often loads it but silently drops the audio track.
MP4_FORMAT = "mov,mp4,m4a,3gp,3g2,mj2"
WEBM_FORMAT = "matroska,webm"
CAST_VIDEO = {"h264", "hevc", "vp8", "vp9"}
CAST_AUDIO = {"aac", "mp3", "opus", "vorbis", "flac"}
# Bitmap subtitles (PGS, VobSub) can't become WebVTT without OCR.
TEXT_SUBS = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
_TO_BT709 = "colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
_SUB_KEY = re.compile(r"[ex][0-9]+")
# The receiver wants BCP 47 codes, while ffprobe reports ISO 639-2 ones.
_LANGS = {
    "rus": "ru", "eng": "en", "ukr": "uk", "bel": "be", "ger": "de", "deu": "de",
    "fre": "fr", "fra": "fr", "spa": "es", "ita": "it", "por": "pt", "pol": "pl",
    "cze": "cs", "ces": "cs", "jpn": "ja", "kor": "ko", "chi": "zh", "zho": "zh",
    "tur": "tr", "ara": "ar", "heb": "he", "dut": "nl", "nld": "nl", "swe": "sv",
    "fin": "fi", "nor": "no", "dan": "da", "hun": "hu", "gre": "el", "ell": "el",
}

Mode = Literal["direct", "remux", "transcode"]
# Longer than a B-frame reordering delay, shorter than any sane keyframe interval.
SEEK_MARGIN = 0.2
HLS_PLAYLIST = "index.m3u8"
HLS_MASTER = "master.m3u8"
# What the muxers write; anything else asked for is refused.
HLS_FILE = re.compile(r"init\.mp4|seg[0-9]+\.(?:ts|m4s)")
HLS_TIME = 6


@dataclass
class Track:
    index: int
    codec: str
    lang: str = ""
    title: str = ""
    channels: int = 0
    default: bool = False
    supported: bool = True


@dataclass
class SubTrack:
    key: str  # "e<stream index>" for embedded, "x<n>" for a sidecar file
    label: str
    lang: str = ""
    supported: bool = True
    # What tells same-language tracks apart: the stream title ("Forced", "SDH") or the
    # sidecar's tags ("forced.en" in "Movie.forced.en.srt").
    variant: str = ""


@dataclass
class Probe:
    duration: float
    format_name: str
    video_codec: str
    video_profile: str
    pix_fmt: str
    width: int
    height: int
    level: int = 0
    color_transfer: str = ""
    # Stream index of an embedded cover image (MKV attachment or MP4 "attached pic").
    cover: int | None = None
    audio: list[Track] = field(default_factory=list)
    subtitles: list[SubTrack] = field(default_factory=list)


@dataclass
class Item:
    id: str
    path: Path
    rel: str
    size: int
    mtime: float
    series: str = ""
    season: int = 0
    episode: int = 0
    # The show's folder, hashed: what makes episodes one show (series is only its name).
    show: str = ""

    @property
    def title(self) -> str:
        return self.path.stem


# Only used to name a show kept in a season folder: "Ведьмак/Season 1".
_SEASON_DIR = re.compile(
    r"(?i)^(?:(?:season|сезон|s)[ ._-]*\d+|\d+[ ._-]*(?:сезон|season)|specials?)$")


# "S01E04", "s1 - e4", "1x04"; x264/x265 is a codec, not an episode.
_EPISODE = re.compile(r"(?<![^\W_])[sS](\d{1,2})[ ._-]*[eE](\d{1,3})(?!\d)"
                      r"|(?<![\d])(\d{1,2})[xX](?!26[45](?!\d))(\d{2,3})(?!\d)")


def _episode_code(name: str) -> tuple[int, int] | None:
    m = _EPISODE.search(name)
    if m is None:
        return None
    return int(m[1] or m[3]), int(m[2] or m[4])


def _natural(s: str) -> list:
    # "E2" before "E10", whatever else the names hold.
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s.lower())]


def _folder_shows(items) -> None:
    """A show is a folder with several videos, nothing more. Episodes are numbered by the
    "S01E04" in their names when every file has one, else by their natural name order.
    The library root and a folder with a single video hold films."""
    folders: dict[Path, list[Item]] = {}
    for i in items:
        folders.setdefault(Path(i.rel).parent, []).append(i)
    for folder, files in folders.items():
        if folder == Path(".") or len(files) < 2:
            continue
        name = folder.name
        if _SEASON_DIR.match(name) and len(folder.parts) > 1:
            name = f"{folder.parent.name} · {name}"
        show = hashlib.sha1(str(folder).encode()).hexdigest()[:16]
        files = sorted(files, key=lambda i: _natural(i.path.name))
        codes = [c for i in files if (c := _episode_code(i.path.stem)) is not None]
        # A partial or clashing set of codes can't order the folder; name order always can.
        if len(set(codes)) < len(files):
            codes = [(1, n) for n in range(1, len(files) + 1)]
        for i, (season, episode) in zip(files, codes, strict=True):
            i.series, i.season, i.episode, i.show = name, season, episode, show


_library: dict[str, Item] = {}
_probe_cache: dict[tuple[str, float, float], Probe] = {}


def scan() -> list[Item]:
    root = settings.media_dir
    found: dict[str, Item] = {}
    if root.is_dir():
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                p = Path(dirpath) / name
                if p.suffix.lower() not in VIDEO_EXT:
                    continue
                rel = str(p.relative_to(root))
                st = p.stat()
                item_id = hashlib.sha1(rel.encode()).hexdigest()[:16]
                found[item_id] = Item(item_id, p, rel, st.st_size, st.st_mtime)
    _folder_shows(found.values())
    global _library
    # Swapped whole: requests served from other threads must never see a half-built dict.
    _library = found
    return sorted(found.values(), key=lambda i: i.rel.lower())


def get(item_id: str) -> Item | None:
    if item_id not in _library:
        scan()
    return _library.get(item_id)


def _sidecar_subs(path: Path) -> list[Path]:
    # Accept "Movie.srt" as well as "Movie.ru.srt" / "Movie.forced.en.srt".
    return sorted(
        p for p in path.parent.iterdir()
        if p.suffix.lower() in SUB_EXT
        and (p.stem == path.stem or p.name.startswith(path.stem + "."))
    )


def sidecar(item: Item, n: int) -> Path | None:
    subs = _sidecar_subs(item.path)
    return subs[n] if 0 <= n < len(subs) else None


def _default_audio(p: Probe) -> Track | None:
    # What the receiver plays when no track is asked for: the flagged one, else the first.
    return next((a for a in p.audio if a.default), p.audio[0] if p.audio else None)


def episode_label(item: Item) -> str:
    """"4 серия", and "2 сезон, 4 серия" once the show has more than one season."""
    seasons = {i.season for i in _library.values() if i.show == item.show}
    return (f"{item.season} сезон, " if len(seasons) > 1 else "") + f"{item.episode} серия"


def next_episode(item: Item) -> Item | None:
    if not item.series:
        return None
    if not _library:
        scan()
    later = [i for i in _library.values()
             if i.show == item.show and (i.season, i.episode) > (item.season, item.episode)]
    return min(later, key=lambda i: (i.season, i.episode), default=None)


def match_audio(prev: Probe, index: int | None, nxt: Probe) -> int | None:
    """The track in the next episode that matches the one being heard; None is its default.

    Stream indexes differ between episodes, so tracks are matched by language first, then
    by title, codec and channels."""
    old = next((a for a in prev.audio if a.index == index), _default_audio(prev))
    if old is None or not nxt.audio:
        return None
    lang = bcp47(old.lang)
    candidates = [a for a in nxt.audio if bcp47(a.lang) == lang] if lang != "und" else nxt.audio
    # Ties go to the default track, which keeps direct playback possible.
    candidates = sorted(candidates, key=lambda a: not a.default)

    def score(a: Track) -> int:
        # The title names the dub ("LostFilm", "Дубляж") and outweighs codec and channels together.
        return 3 * (a.title == old.title) + (a.codec == old.codec) + (a.channels == old.channels)

    best = max(candidates, key=score, default=None)
    return None if best is None or best is _default_audio(nxt) else best.index


def match_sub(prev: Probe, key: str | None, nxt: Probe) -> str | None:
    old = next((s for s in prev.subtitles if s.key == key), None) if key else None
    if old is None:
        return None
    # Sidecar files say "ru" and embedded tracks "rus"; both mean the same language.
    lang = bcp47(old.lang)
    candidates = [s for s in nxt.subtitles if s.supported and bcp47(s.lang) == lang]
    forced = "forced" in old.variant.lower()

    def score(s: SubTrack) -> int:
        # Forced subtitles only cover foreign lines: swapping them for full ones (or back) is
        # worse than a different file kind.
        return (2 * (s.key[0] == old.key[0]) + 2 * (s.variant == old.variant)
                - 3 * (("forced" in s.variant.lower()) != forced))

    best = max(candidates, key=score, default=None)
    # Without a language tag only a track of the same kind and variant is a safe guess.
    if best is None or (lang == "und" and score(best) < 4):
        return None
    return best.key


def bcp47(lang: str) -> str:
    lang = lang.lower()
    if lang in _LANGS:
        return _LANGS[lang]
    return lang if len(lang) == 2 and lang.isalpha() else "und"


def _sidecar_lang(sub: Path, video: Path) -> str:
    # "Movie.forced.en.srt" -> "en": the language is the last tag that looks like one.
    # "hi" and "cc" in subtitle names mean hearing-impaired / closed captions, not Hindi.
    tags = sub.name[len(video.stem) + 1 : -len(sub.suffix)].split(".")
    return next(
        (t for t in reversed(tags) if t.lower() not in {"hi", "cc"} and bcp47(t) != "und"), "")


def probe(item: Item) -> Probe:
    # The directory mtime changes when sidecar subtitles are added or renamed.
    key = (str(item.path), item.mtime, item.path.parent.stat().st_mtime)
    if key in _probe_cache:
        return _probe_cache[key]
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         str(item.path)],
        capture_output=True, check=True, text=True,
    ).stdout
    data = json.loads(out)
    streams = data.get("streams", [])
    video = next(
        (s for s in streams
         if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")),
        {},
    )
    audio, subs = [], []
    for s in streams:
        tags = s.get("tags", {})
        lang, title = tags.get("language", ""), tags.get("title", "")
        if s["codec_type"] == "audio":
            audio.append(Track(
                index=s["index"], codec=s.get("codec_name", "?"), lang=lang, title=title,
                channels=s.get("channels", 0),
                default=bool(s.get("disposition", {}).get("default")),
                supported=True,  # anything can be re-encoded to AAC
            ))
        elif s["codec_type"] == "subtitle":
            codec = s.get("codec_name", "?")
            subs.append(SubTrack(
                key=f"e{s['index']}",
                label=" · ".join(x for x in (lang, title, codec) if x), variant=title,
                lang=lang, supported=codec in TEXT_SUBS,
            ))
    for n, p in enumerate(_sidecar_subs(item.path)):
        subs.append(SubTrack(key=f"x{n}", label=f"файл: {p.name}",
                             lang=_sidecar_lang(p, item.path),
                             variant=p.name[len(item.path.stem) + 1 : -len(p.suffix)]))

    result = Probe(
        duration=float(data.get("format", {}).get("duration") or 0),
        format_name=data.get("format", {}).get("format_name", ""),
        video_codec=video.get("codec_name", ""),
        video_profile=video.get("profile", ""),
        pix_fmt=video.get("pix_fmt", ""),
        width=video.get("width", 0),
        height=video.get("height", 0),
        level=video.get("level", 0),
        color_transfer=video.get("color_transfer", ""),
        cover=next((s["index"] for s in streams if s["codec_type"] == "video"
                    and s.get("disposition", {}).get("attached_pic")), None),
        audio=audio,
        subtitles=subs,
    )
    _probe_cache[key] = result
    return result


def video_ok(p: Probe) -> bool:
    if p.video_codec not in CAST_VIDEO:
        return False
    # The TV's H.264 decoder has no High 10 profile; HEVC Main 10 is fine.
    return not (p.video_codec == "h264" and ("10" in p.video_profile or "10" in p.pix_fmt))


def plan(p: Probe, audio_index: int | None, force_transcode: bool = False) -> tuple[Mode, str]:
    if force_transcode or not video_ok(p):
        why = ("принудительно" if force_transcode
               else f"видео {p.video_codec} {p.video_profile}".strip())
        hdr = ", HDR → SDR" if p.color_transfer in HDR_TRANSFERS else ""
        return "transcode", f"{why} → H.264 через VAAPI{hdr}"
    default_audio = _default_audio(p)
    chosen = next((a for a in p.audio if a.index == audio_index), default_audio)
    # ffprobe reports .mkv and .webm identically; only VP8/VP9 means a real WebM.
    direct_container = p.format_name == MP4_FORMAT or (
        p.format_name == WEBM_FORMAT and p.video_codec in {"vp8", "vp9"}
    )
    # The receiver always plays the file's default audio track, so another one needs a remux.
    if direct_container and (
        chosen is None or (chosen.codec in CAST_AUDIO and chosen is default_audio)
    ):
        return "direct", "файл подходит как есть"
    reasons = []
    if not direct_container:
        reasons.append(f"контейнер {p.format_name.split(',')[0]}")
    if chosen and chosen.codec not in CAST_AUDIO:
        reasons.append(f"звук {chosen.codec}")
    elif chosen and chosen is not default_audio:
        reasons.append("не основная аудиодорожка")
    return "remux", ", ".join(reasons) + " → видео без перекодирования, звук в AAC"


@functools.cache
def gpu_tonemap() -> bool:
    """libplacebo needs a working Vulkan driver, and only a trial run can tell."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=s=64x64:d=0.04",
             "-vf", f"libplacebo={_TO_BT709}", "-f", "null", "-"],
            capture_output=True, check=False, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def tonemap_filter() -> str:
    """HDR to 8-bit BT.709 NV12: on the GPU when Vulkan works, else on the CPU."""
    if gpu_tonemap():
        return f"libplacebo=tonemapping=auto:{_TO_BT709}:format=nv12"
    return ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=nv12")


def _transcode_video(p: Probe, vaapi: bool) -> list[str]:
    hdr = p.color_transfer in HDR_TRANSFERS
    filters = []
    if hdr:
        # An 8-bit H.264 stream still tagged PQ/HLG shows washed-out colors on the TV.
        filters.append(tonemap_filter())
    if vaapi:
        # Codecs the GPU can't decode (H.264 High 10, MPEG-4 ASP) fall back to software
        # frames, so the graph has to accept both kinds; hwupload passes VAAPI frames through.
        if hdr:
            filters.append("hwupload")
        else:
            filters += ["format=nv12|vaapi", "hwupload", "scale_vaapi=format=nv12"]
        out = ["-vf", ",".join(filters), "-c:v", "h264_vaapi", "-qp", "21"]
    else:
        out = (["-vf", ",".join(filters)] if filters else []) + [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p"]
    if hdr:
        out += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    return out


def _fmp4(p: Probe, mode: Mode) -> bool:
    # TS is the safest for H.264, but HLS carries HEVC and VP9 only in fragmented MP4.
    return mode == "remux" and p.video_codec != "h264"


def ffmpeg_hls_cmd(item: Item, p: Probe, mode: Mode, audio_index: int | None,
                   start: float) -> list[str]:
    """Writes into the current directory, so that no path ends up in a playlist."""
    if mode == "transcode" and p.color_transfer in HDR_TRANSFERS and not gpu_tonemap():
        # On the CPU a 4K film falls behind playback and stutters all the way through.
        raise RuntimeError("для перекодирования HDR нужен рабочий Vulkan-драйвер: "
                           "процессор не успевает за воспроизведением")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    vaapi = mode == "transcode" and Path(settings.vaapi_device).exists()
    if vaapi:
        cmd += ["-init_hw_device", f"vaapi=va:{settings.vaapi_device}", "-filter_hw_device", "va"]
        cmd += ["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"]
    # Ahead of the TV, so it can seek and sit out a slow spot, but not at full speed: a film
    # given up after a minute shouldn't cost the disk all of its gigabytes.
    cmd += ["-readrate", "4", "-readrate_initial_burst", "120"]
    if start > 0:
        if mode == "remux":
            # Seeking goes by DTS, which B-frames put before the keyframe's PTS: asked for the
            # keyframe itself, ffmpeg copies video from the one before it but trims the audio
            # to the exact time. The receiver loses the sound over that gap and ends the film
            # once the video it queued meanwhile fills its memory.
            cmd += ["-noaccurate_seek"]
            start += SEEK_MARGIN
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(item.path), "-map", "0:V:0"]

    chosen = next((a for a in p.audio if a.index == audio_index), None)
    if chosen is None and p.audio:
        chosen = next((a for a in p.audio if a.default), p.audio[0])
    if chosen:
        cmd += ["-map", f"0:{chosen.index}"]

    if mode == "transcode":
        cmd += _transcode_video(p, vaapi)
        # Segments can only be cut at keyframes.
        cmd += ["-force_key_frames", f"expr:gte(t,n_forced*{HLS_TIME})"]
    else:
        cmd += ["-c:v", "copy"]
        if p.video_codec == "hevc":
            # Without the hvc1 tag Chromium-based receivers refuse HEVC in MP4.
            cmd += ["-tag:v", "hvc1"]

    if chosen:
        if chosen.codec == "aac" and chosen.channels <= 2:
            cmd += ["-c:a", "copy"]
            if _fmp4(p, mode):
                # MP4 refuses the AAC of a .ts file as it is; any other AAC passes unchanged.
                cmd += ["-bsf:a", "aac_adtstoasc"]
        else:
            # Some rips drop stretches of audio while the timestamps keep going. The player puts
            # AAC frames back to back, so every gap would pull the sound off the picture for the
            # rest of the film; async fills the gaps with silence instead.
            cmd += ["-af", "aresample=async=1", "-c:a", "aac", "-ac", "2", "-b:a", "192k"]

    cmd += ["-sn", "-dn"]
    segments = (["-hls_segment_type", "fmp4", "-hls_segment_filename", "seg%d.m4s"]
                if _fmp4(p, mode) else ["-hls_segment_filename", "seg%d.ts"])
    return cmd + ["-f", "hls", "-hls_time", str(HLS_TIME), "-hls_list_size", "0",
                  "-hls_playlist_type", "event", "-hls_flags", "temp_file", *segments,
                  HLS_PLAYLIST]


def hls_master(item: Item, p: Probe, mode: Mode) -> str | None:
    """HEVC needs a master playlist to name the codec: a player that has to guess takes it for
    H.264. ffmpeg's own one has no CODECS for HEVC, and no stream at all for copied audio."""
    if mode != "remux" or p.video_codec != "hevc" or p.level <= 0:
        return None
    codecs = [f"hvc1.{'2.4' if '10' in p.video_profile else '1.6'}.L{p.level}.B0"]
    if p.audio:
        codecs.append("mp4a.40.2")
    # The peak is unknown; twice the average is typical for films.
    bandwidth = int(2 * 8 * item.size / p.duration) if p.duration > 0 else 40_000_000
    return ("#EXTM3U\n#EXT-X-VERSION:7\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={p.width}x{p.height},"
            f'CODECS="{",".join(codecs)}"\n{HLS_PLAYLIST}\n')


def keyframe_before(item: Item, t: float) -> float:
    """Stream copy can only start on a keyframe, and ffmpeg silently backs up to the
    previous one. Starting exactly there keeps the TV clock and subtitles in sync."""
    if t <= 0:
        return 0.0
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "V:0", "-skip_frame", "nokey",
         "-read_intervals", f"{max(0.0, t - 20):.3f}%{t + 0.05:.3f}",
         "-show_entries", "frame=pts_time,best_effort_timestamp_time", "-of", "csv=p=0",
         str(item.path)],
        check=False, capture_output=True, text=True,
    ).stdout
    times = []
    for line in out.split():
        for v in line.split(","):
            try:
                times.append(float(v))
                break
            except ValueError:
                continue
    before = [x for x in times if x <= t + 0.05]
    return max(before) if before else t


_VTT_TS = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})")


def _vtt_seconds(m: re.Match) -> float:
    h, mnt, s, ms = m.groups()
    return int(h or 0) * 3600 + int(mnt) * 60 + int(s) + int(ms) / 1000


def _vtt_format(t: float) -> str:
    ms = round(t * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def shift_vtt(vtt: str, offset: float) -> str:
    """ffmpeg's -ss doesn't shift text subtitles reliably, so cues are moved here."""
    if offset <= 0:
        return vtt
    blocks, out = vtt.replace("\r\n", "\n").split("\n\n"), []
    for block in blocks:
        lines = block.split("\n")
        idx = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if idx is None:
            out.append(block)
            continue
        a, _, rest = lines[idx].partition("-->")
        ma, mb = _VTT_TS.search(a), _VTT_TS.search(rest)
        if not (ma and mb):
            continue
        start, end = _vtt_seconds(ma) - offset, _vtt_seconds(mb) - offset
        if end <= 0:
            continue
        settings_tail = rest[mb.end():]
        lines[idx] = f"{_vtt_format(max(0.0, start))} --> {_vtt_format(end)}{settings_tail}"
        out.append("\n".join(lines))
    return "\n\n".join(out)


def ffmpeg_subs_cmd(item: Item, key: str) -> list[str] | None:
    if not _SUB_KEY.fullmatch(key):
        return None
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if key.startswith("e"):
        cmd += ["-i", str(item.path), "-map", f"0:{int(key[1:])}"]
    else:
        src = sidecar(item, int(key[1:]))
        if src is None:
            return None
        cmd += ["-i", str(src), "-map", "0:s:0"]
    return cmd + ["-f", "webvtt", "pipe:1"]


def probe_dict(p: Probe) -> dict:
    return asdict(p)
