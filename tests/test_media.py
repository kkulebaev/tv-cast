from dataclasses import replace
from pathlib import Path

import pytest

from tv_cast import media
from tv_cast.config import settings
from tv_cast.media import Probe, SubTrack, Track


def probe(**kw) -> Probe:
    base = dict(
        duration=100.0, format_name=media.MP4_FORMAT, video_codec="h264",
        video_profile="High", pix_fmt="yuv420p", width=1920, height=1080,
        audio=[Track(index=1, codec="aac", channels=2, default=True)],
    )
    return Probe(**{**base, **kw})


@pytest.mark.parametrize(
    ("kw", "audio", "force", "mode"),
    [
        ({}, None, False, "direct"),
        ({}, None, True, "transcode"),
        ({"format_name": media.WEBM_FORMAT, "video_codec": "vp9",
          "audio": [Track(1, "opus", default=True)]}, None, False, "direct"),
        # ffprobe reports MKV as matroska,webm too; H.264 inside means it isn't a real WebM.
        ({"format_name": media.WEBM_FORMAT}, None, False, "remux"),
        ({"audio": [Track(1, "ac3", default=True)]}, None, False, "remux"),
        ({"audio": [Track(1, "aac", default=True), Track(2, "aac")]}, 2, False, "remux"),
        ({"audio": [Track(1, "aac", default=True), Track(2, "aac")]}, 1, False, "direct"),
        ({"audio": []}, None, False, "direct"),
        ({"video_profile": "High 10", "pix_fmt": "yuv420p10le"}, None, False, "transcode"),
        ({"video_codec": "hevc", "video_profile": "Main 10", "pix_fmt": "yuv420p10le"},
         None, False, "direct"),
        ({"video_codec": "mpeg4"}, None, False, "transcode"),
    ],
)
def test_plan_mode(kw, audio, force, mode):
    assert media.plan(probe(**kw), audio, force)[0] == mode


def test_plan_mentions_hdr_tonemapping():
    _, reason = media.plan(probe(color_transfer="smpte2084"), None, force_transcode=True)
    assert "HDR → SDR" in reason


@pytest.fixture
def no_vaapi(monkeypatch):
    monkeypatch.setattr(media, "settings", replace(settings, vaapi_device="/nonexistent"))


@pytest.fixture
def vaapi(monkeypatch, tmp_path):
    dev = tmp_path / "renderD128"
    dev.touch()
    monkeypatch.setattr(media, "settings", replace(settings, vaapi_device=str(dev)))
    return dev


def item(path="/m/film.mkv") -> media.Item:
    return media.Item("id", Path(path), "film.mkv", 1, 0.0)


def vf(cmd: list[str]) -> str:
    return cmd[cmd.index("-vf") + 1]


def test_remux_copies_video_and_converts_audio(no_vaapi):
    cmd = media.ffmpeg_hls_cmd(
        item(), probe(audio=[Track(3, "dts", channels=6, default=True)]), "remux", None, 12.5)
    assert cmd[cmd.index("-ss") + 1] == "12.700"
    assert cmd.index("-noaccurate_seek") < cmd.index("-i")
    assert ["-c:v", "copy"] == cmd[cmd.index("-c:v"):cmd.index("-c:v") + 2]
    assert "0:3" in cmd
    assert cmd[cmd.index("-c:a") + 1] == "aac"


def test_converted_audio_fills_gaps_with_silence(no_vaapi):
    cmd = media.ffmpeg_hls_cmd(
        item(), probe(audio=[Track(1, "mp2", default=True)]), "remux", None, 0)
    assert cmd[cmd.index("-af") + 1] == "aresample=async=1"


def test_copied_audio_has_no_filter(no_vaapi):
    cmd = media.ffmpeg_hls_cmd(item(), probe(), "remux", None, 0)
    assert cmd[cmd.index("-c:a") + 1] == "copy"
    assert "-af" not in cmd


def test_transcode_seeks_to_the_exact_time(no_vaapi):
    cmd = media.ffmpeg_hls_cmd(item(), probe(), "transcode", None, 12.5)
    assert cmd[cmd.index("-ss") + 1] == "12.500"
    assert "-noaccurate_seek" not in cmd


def test_remux_tags_hevc_as_hvc1(no_vaapi):
    cmd = media.ffmpeg_hls_cmd(item(), probe(video_codec="hevc"), "remux", None, 0)
    assert "hvc1" in cmd
    assert "-ss" not in cmd


def test_transcode_sdr_decodes_on_gpu_with_software_fallback(vaapi):
    cmd = media.ffmpeg_hls_cmd(item(), probe(), "transcode", None, 0)
    assert cmd.index("-hwaccel") < cmd.index("-i")
    assert vf(cmd) == "format=nv12|vaapi,hwupload,scale_vaapi=format=nv12"
    assert "h264_vaapi" in cmd
    assert "-color_trc" not in cmd


def test_transcode_hdr_uses_libplacebo_on_gpu(vaapi, monkeypatch):
    monkeypatch.setattr(media, "gpu_tonemap", lambda: True)
    cmd = media.ffmpeg_hls_cmd(item(), probe(color_transfer="smpte2084"), "transcode", None, 0)
    assert cmd.index("-hwaccel") < cmd.index("-i")
    assert vf(cmd).startswith("libplacebo=") and vf(cmd).endswith(",hwupload")
    assert cmd[cmd.index("-color_trc") + 1] == "bt709"


def test_transcode_hdr_without_vulkan_is_refused(vaapi, monkeypatch):
    monkeypatch.setattr(media, "gpu_tonemap", lambda: False)
    with pytest.raises(RuntimeError, match="Vulkan"):
        media.ffmpeg_hls_cmd(item(), probe(color_transfer="arib-std-b67"), "transcode", None, 0)
    # Copied as it is, HDR needs no tonemapping.
    assert media.ffmpeg_hls_cmd(
        item(), probe(video_codec="hevc", color_transfer="smpte2084"), "remux", None, 0)


def test_segments_are_ts_for_h264_and_mp4_for_the_rest(no_vaapi):
    def segment(codec, mode):
        cmd = media.ffmpeg_hls_cmd(item(), probe(video_codec=codec), mode, None, 0)
        return cmd[cmd.index("-hls_segment_filename") + 1]

    assert segment("h264", "remux") == "seg%d.ts"
    assert segment("hevc", "remux") == segment("vp9", "remux") == "seg%d.m4s"
    assert segment("hevc", "transcode") == "seg%d.ts"  # H.264 by then


def test_master_playlist_names_the_hevc_codec():
    uhd = probe(video_codec="hevc", video_profile="Main 10", level=153)
    film = replace(item(), size=1_000_000)
    assert ('BANDWIDTH=160000,RESOLUTION=1920x1080,CODECS="hvc1.2.4.L153.B0,mp4a.40.2"\nindex.m3u8'
            in media.hls_master(film, uhd, "remux"))
    # H.264 goes without one, the way Twitch does.
    assert media.hls_master(film, uhd, "transcode") is None
    assert media.hls_master(film, probe(), "remux") is None


def test_transcode_without_vaapi_uses_libx264(no_vaapi):
    cmd = media.ffmpeg_hls_cmd(item(), probe(), "transcode", None, 0)
    assert "libx264" in cmd
    assert "-vf" not in cmd
    assert "-init_hw_device" not in cmd


VTT = """WEBVTT

1
00:00:05.000 --> 00:00:07.000
gone

2
00:00:09.000 --> 00:00:12.500 align:start
straddles

3
01:00:10.250 --> 01:00:11.000
later
"""


def test_shift_vtt_moves_drops_and_clamps_cues():
    out = media.shift_vtt(VTT.replace("\n", "\r\n"), 10.0)
    assert "gone" not in out
    assert "00:00:00.000 --> 00:00:02.500 align:start\nstraddles" in out
    assert "01:00:00.250 --> 01:00:01.000" in out
    assert out.startswith("WEBVTT")


def test_shift_vtt_without_offset_is_identity():
    assert media.shift_vtt(VTT, 0) == VTT


@pytest.mark.parametrize("key", ["", "e", "x", "eabc", "y1", "e1;rm", "../x0", "e\u0661"])
def test_subs_cmd_rejects_malformed_keys(key):
    assert media.ffmpeg_subs_cmd(item(), key) is None


def test_sidecar_subs_and_languages(tmp_path):
    film = tmp_path / "Film.mkv"
    for name in ["Film.mkv", "Film.srt", "Film.ru.srt", "Film.forced.en.vtt", "Film.en.hi.srt",
                 "Film 2.srt", "Other.srt", "Film.nfo"]:
        (tmp_path / name).touch()
    subs = media._sidecar_subs(film)
    assert [p.name for p in subs] == [
        "Film.en.hi.srt", "Film.forced.en.vtt", "Film.ru.srt", "Film.srt"]
    assert [media._sidecar_lang(p, film) for p in subs] == ["en", "en", "ru", ""]
    cmd = media.ffmpeg_subs_cmd(media.Item("id", film, "Film.mkv", 0, 0), "x2")
    assert str(tmp_path / "Film.ru.srt") in cmd
    assert media.ffmpeg_subs_cmd(media.Item("id", film, "Film.mkv", 0, 0), "x9") is None


@pytest.mark.parametrize(("raw", "code"), [("rus", "ru"), ("ENG", "en"), ("de", "de"),
                                          ("", "und"), ("forced", "und"), ("xyz", "und")])
def test_bcp47(raw, code):
    assert media.bcp47(raw) == code


def test_scan_finds_videos_recursively(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "settings", replace(settings, media_dir=tmp_path))
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "Film.MKV").write_bytes(b"x" * 3)
    (tmp_path / "a.mp4").touch()
    (tmp_path / "notes.txt").touch()
    items = media.scan()
    assert [i.rel for i in items] == ["a.mp4", "b/Film.MKV"]
    assert media.get(items[1].id).size == 3
    assert media.get("missing") is None
    assert (items[0].series, items[1].series) == ("", "")


def test_a_folder_of_videos_is_a_show_whatever_the_names(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "settings", replace(settings, media_dir=tmp_path))
    for rel in ["Career/2016.05.07 - Fight.mkv", "Career/2015.04.04 - Fight.mkv",
                "Anime/[Raws] Show - S1 - E10.mkv", "Anime/[Raws] Show - S1 - E2.mkv",
                "Lone/Dark.S01E01.mkv", "Dark.S01E01.mkv", "Dark.S01E02.mkv"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).touch()
    got = {i.rel: (i.series, i.season, i.episode) for i in media.scan()}
    assert got["Career/2015.04.04 - Fight.mkv"] == ("Career", 1, 1)
    assert got["Career/2016.05.07 - Fight.mkv"] == ("Career", 1, 2)
    # Numbers come from the names when every file has one.
    assert got["Anime/[Raws] Show - S1 - E2.mkv"] == ("Anime", 1, 2)
    assert got["Anime/[Raws] Show - S1 - E10.mkv"] == ("Anime", 1, 10)
    # The root and a folder with one video hold films, episode codes or not.
    assert got["Lone/Dark.S01E01.mkv"] == got["Dark.S01E01.mkv"] == ("", 0, 0)


def test_episode_numbers_fall_back_to_name_order(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "settings", replace(settings, media_dir=tmp_path))
    for rel in ["W/S01E04 — Банкеты.mkv", "W/1x05 Bottled.mkv", "W/S02E01.mkv",
                "Mixed/S01E07.mkv", "Mixed/Extra.mkv",
                "Codec/Film2.x264.mkv", "Codec/Film10.x265.mkv"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).touch()
    by_rel = {i.rel: i for i in media.scan()}
    got = {rel: (i.season, i.episode) for rel, i in by_rel.items()}
    assert got["W/S01E04 — Банкеты.mkv"] == (1, 4)
    assert got["W/1x05 Bottled.mkv"] == (1, 5)
    assert got["W/S02E01.mkv"] == (2, 1)
    assert media.next_episode(by_rel["W/1x05 Bottled.mkv"]).rel == "W/S02E01.mkv"
    # One file without a code: the whole folder goes by name order.
    assert got["Mixed/Extra.mkv"] == (1, 1) and got["Mixed/S01E07.mkv"] == (1, 2)
    assert got["Codec/Film2.x264.mkv"] == (1, 1) and got["Codec/Film10.x265.mkv"] == (1, 2)


def test_season_folders_are_separate_shows_named_with_their_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "settings", replace(settings, media_dir=tmp_path))
    for rel in ["Dark/Season 1/a.mkv", "Dark/Season 1/b.mkv",
                "Dark/Season 2/a.mkv", "Dark/Season 2/b.mkv"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).touch()
    by_rel = {i.rel: i for i in media.scan()}
    assert by_rel["Dark/Season 1/a.mkv"].series == "Dark · Season 1"
    assert by_rel["Dark/Season 1/a.mkv"].show != by_rel["Dark/Season 2/a.mkv"].show
    assert media.next_episode(by_rel["Dark/Season 1/a.mkv"]).rel == "Dark/Season 1/b.mkv"
    assert media.next_episode(by_rel["Dark/Season 1/b.mkv"]) is None


def test_same_named_folders_in_different_places_stay_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "settings", replace(settings, media_dir=tmp_path))
    for rel in ["A/Dark/1.mkv", "A/Dark/2.mkv", "B/Dark/3.mkv", "B/Dark/4.mkv"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).touch()
    by_rel = {i.rel: i for i in media.scan()}
    assert by_rel["A/Dark/1.mkv"].series == by_rel["B/Dark/3.mkv"].series == "Dark"
    assert by_rel["A/Dark/1.mkv"].show != by_rel["B/Dark/3.mkv"].show
    assert media.next_episode(by_rel["A/Dark/2.mkv"]) is None
    assert media.next_episode(by_rel["B/Dark/3.mkv"]).rel == "B/Dark/4.mkv"


def audio(*tracks):
    return probe(audio=list(tracks))


def test_match_audio_follows_language_not_stream_index():
    prev = audio(Track(1, "ac3", "eng", default=True), Track(2, "aac", "rus", "Дубляж"))
    nxt = audio(Track(1, "ac3", "eng", default=True), Track(3, "aac", "rus", "Дубляж"))
    assert media.match_audio(prev, 2, nxt) == 3


def test_match_audio_prefers_the_same_dub_among_one_language():
    prev = audio(Track(1, "aac", "rus", "MVO", default=True), Track(2, "aac", "rus", "Дубляж"))
    nxt = audio(Track(1, "aac", "rus", "MVO", default=True), Track(2, "aac", "rus", "Дубляж"))
    assert media.match_audio(prev, 2, nxt) == 2
    assert media.match_audio(prev, 1, nxt) is None  # the default needs no explicit track


def test_match_audio_keeps_the_language_when_the_default_changes():
    # Heard the default (Russian) before; the next file defaults to English.
    prev = audio(Track(1, "aac", "rus", default=True), Track(2, "aac", "eng"))
    nxt = audio(Track(1, "aac", "eng", default=True), Track(2, "aac", "rus"))
    assert media.match_audio(prev, None, nxt) == 2


def test_match_audio_title_outweighs_codec_and_channels():
    prev = audio(Track(1, "ac3", "rus", "LostFilm", 6, default=True), Track(2, "aac", "eng"))
    nxt = audio(Track(1, "ac3", "rus", "Дубляж", 6, default=True),
                Track(2, "aac", "rus", "LostFilm", 2))
    assert media.match_audio(prev, 1, nxt) == 2


def test_match_audio_falls_back_to_default_without_that_language():
    prev = audio(Track(1, "aac", "eng", default=True), Track(2, "aac", "ukr"))
    nxt = audio(Track(1, "aac", "eng", default=True))
    assert media.match_audio(prev, 2, nxt) is None


def subs(*tracks):
    return probe(subtitles=list(tracks))


def test_match_sub_by_language_and_variant():
    forced = SubTrack("e4", "eng · Forced", "eng", variant="Forced")
    prev = subs(SubTrack("e3", "rus", "rus"), forced, SubTrack("e5", "eng", "eng"))
    nxt = subs(SubTrack("e2", "rus", "rus"), SubTrack("e6", "eng", "eng"),
               SubTrack("e7", "eng · Forced", "eng", variant="Forced"))
    assert media.match_sub(prev, "e5", nxt) == "e6"
    assert media.match_sub(prev, "e4", nxt) == "e7"
    assert media.match_sub(prev, None, nxt) is None


def test_match_sub_treats_ru_and_rus_as_one_language():
    prev = subs(SubTrack("x0", "файл: S01E01.ru.srt", "ru", variant="ru"))
    assert media.match_sub(prev, "x0", subs(SubTrack("e3", "rus", "rus"))) == "e3"


def test_match_sub_does_not_swap_full_for_forced():
    prev = subs(SubTrack("e3", "eng", "eng"))
    nxt = subs(SubTrack("e4", "eng · Forced", "eng", variant="Forced"),
               SubTrack("e5", "eng · SDH", "eng", variant="SDH"))
    assert media.match_sub(prev, "e3", nxt) == "e5"


def test_match_sub_keeps_sidecar_files_and_skips_unsupported():
    prev = subs(SubTrack("x0", "файл: S01E01.ru.srt", "ru", variant="ru"))
    nxt = subs(SubTrack("e2", "rus · pgs", "rus", supported=False),
               SubTrack("x0", "файл: S01E02.en.srt", "en", variant="en"),
               SubTrack("x1", "файл: S01E02.ru.srt", "ru", variant="ru"))
    assert media.match_sub(prev, "x0", nxt) == "x1"
    bitmap_only = subs(SubTrack("e2", "rus · pgs", "ru", supported=False))
    assert media.match_sub(prev, "x0", bitmap_only) is None


def test_match_sub_without_language_needs_the_same_kind_of_track():
    prev = subs(SubTrack("x0", "файл: S01E01.srt"))
    assert media.match_sub(prev, "x0", subs(SubTrack("e3", "subrip"))) is None
    assert media.match_sub(prev, "x0", subs(SubTrack("x0", "файл: S01E02.srt"))) == "x0"


def test_sidecar_and_embedded_variants_are_probed(tmp_path, monkeypatch):
    film = tmp_path / "S01E01.mkv"
    film.touch()
    (tmp_path / "S01E01.forced.en.srt").touch()
    out = '{"streams": [{"index": 2, "codec_type": "subtitle", "codec_name": "subrip",' \
          ' "tags": {"language": "rus", "title": "Forced"}}], "format": {}}'
    monkeypatch.setattr(media.subprocess, "run", lambda *a, **k: media.subprocess.CompletedProcess(
        a, 0, stdout=out))
    p = media.probe(media.Item("v", film, "S01E01.mkv", 0, 1.0))
    assert [(s.key, s.lang, s.variant) for s in p.subtitles] == [
        ("e2", "rus", "Forced"), ("x0", "en", "forced.en")]
