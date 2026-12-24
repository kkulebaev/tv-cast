import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import anyio
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import dlna, live, media, posters, progress
from .cast import lan_ip, manager
from .cli import twitch as twitch_cli
from .config import settings

log = logging.getLogger("tvcast")
renderers = dlna.DlnaManager(lan_ip)
STATIC = Path(__file__).parent / "static"
# The receiver may open a stream URL again (or a seek restarts it) before dropping the old
# connection; one ffmpeg per client and file keeps the GPU from encoding the same film twice.
_streams: dict[tuple[str, str], asyncio.subprocess.Process] = {}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    manager.start()
    renderers.start()
    yield
    renderers.stop()
    manager.stop()


app = FastAPI(title="tv-cast", lifespan=lifespan)
# The Cast receiver fetches WebVTT via XHR from its own origin and drops the track
# without a CORS header.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"])


@app.exception_handler(RequestValidationError)
async def _invalid_request(_request: Request, exc: RequestValidationError):
    # The default answer echoes the rejected value, and inf/nan can't be encoded as JSON,
    # which turns a plain 422 into a 500.
    errors = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


def _item(item_id: str) -> media.Item:
    item = media.get(item_id)
    if item is None:
        raise HTTPException(404, "файл не найден")
    return item


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


def _target(device: str):
    return renderers if dlna.is_dlna(device) else manager


@app.get("/api/devices")
async def devices():
    found = renderers.devices()
    # SaluteTV announces Cast too but never accepts the connection; its DLNA side works.
    hosts = {d["host"] for d in found}
    return [d for d in manager.devices() if d["connected"] or d["host"] not in hosts] + found


@app.get("/api/library")
async def library():
    items = await run_in_threadpool(media.scan)
    seen = progress.store.all()
    return {
        "root": str(settings.media_dir),
        "items": [
            {"id": i.id, "title": i.title, "rel": i.rel, "size": i.size, "mtime": i.mtime,
             "series": i.series, "show": i.show, "season": i.season, "episode": i.episode,
             "progress": seen.get(i.id, {})}
            for i in items
        ],
    }


@app.get("/api/item/{item_id}")
async def item_info(item_id: str, audio: int | None = None, transcode: bool = False,
                    device: str = ""):
    item = _item(item_id)
    try:
        probe = await run_in_threadpool(media.probe, item)
    except Exception as e:
        raise HTTPException(422, f"ffprobe не смог прочитать файл: {e}") from e
    plan = media.dlna_plan if dlna.is_dlna(device) else media.plan
    mode, reason = plan(probe, audio, transcode)
    return {"id": item.id, "title": item.title, "rel": item.rel,
            "series": item.series, "season": item.season, "episode": item.episode,
            "progress": progress.store.get(item.id),
            "probe": media.probe_dict(probe), "mode": mode, "reason": reason}


class ProgressRequest(BaseModel):
    item: str
    # Infinity would be stored and then break every library response (JSON has no inf).
    pos: float | None = Field(None, ge=0, allow_inf_nan=False)
    watched: bool | None = None
    # Positions carried over from a browser must not roll back newer server history.
    only_if_new: bool = False


@app.post("/api/progress")
async def set_progress(req: ProgressRequest):
    _item(req.item)
    if req.only_if_new and progress.store.get(req.item):
        return progress.store.get(req.item)
    if req.pos is not None:
        progress.store.update(req.item, req.pos)
    if req.watched is not None:
        progress.store.set_watched(req.item, req.watched)
    await run_in_threadpool(progress.store.flush)
    return progress.store.get(req.item)


class PlayRequest(BaseModel):
    device: str
    item: str
    audio: int | None = None
    sub: str | None = None
    start: float = 0.0
    transcode: bool = False
    # The item audio and sub were picked in, when it is not the one being played: stream
    # indexes differ between episodes, so the choice is matched by language and title.
    like: str | None = None


def _carry_tracks(like: media.Item, audio: int | None, sub: str | None, item: media.Item):
    try:
        prev, cur = media.probe(like), media.probe(item)
    except Exception:
        return None, None
    return media.match_audio(prev, audio, cur), media.match_sub(prev, sub, cur)


@app.post("/api/play")
async def play(req: PlayRequest):
    item = _item(req.item)
    audio, sub = req.audio, req.sub
    if req.like and req.like != req.item and (like := media.get(req.like)):
        audio, sub = await run_in_threadpool(_carry_tracks, like, audio, sub, item)
    try:
        if dlna.is_dlna(req.device):
            # DLNA carries no subtitle track, so the choice is dropped here.
            s = await run_in_threadpool(renderers.play, req.device, item, audio, req.start,
                                        req.transcode)
        else:
            s = await run_in_threadpool(manager.play, req.device, item, audio, sub, req.start,
                                        req.transcode)
    except KeyError as e:
        raise HTTPException(404, "телевизор не найден") from e
    if s is None:  # another play or a stop came in while this one was being prepared
        return {"started": False}
    return {"started": True, "mode": s.mode, "reason": s.reason}


class LiveRequest(BaseModel):
    device: str
    channel: str
    quality: str = "best"


@app.post("/api/live")
async def play_live(req: LiveRequest):
    try:
        channel = live.channel_name(req.channel)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    try:
        s = await run_in_threadpool(_target(req.device).play_live, req.device, channel,
                                    req.quality, live.start_offset(req.channel))
    except KeyError as e:
        raise HTTPException(404, "телевизор не найден") from e
    except RuntimeError as e:
        raise HTTPException(422, str(e)) from e
    return {"channel": channel, "started": s is not None}


@app.get("/live/{key}/{name}")
async def live_file(key: str, name: str):
    path = manager.live_file(key, name) or renderers.live_file(key, name)
    if path is None:
        raise HTTPException(404, "нет такого потока")
    media_type = "application/vnd.apple.mpegurl" if name == live.PLAYLIST else "video/mp2t"
    # The playlist is rewritten every 2 s; a cached copy freezes the picture on the TV.
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-cache"})


class ControlRequest(BaseModel):
    device: str
    action: str
    value: float | None = None


@app.post("/api/control")
async def control(req: ControlRequest):
    try:
        await run_in_threadpool(_target(req.device).control, req.device, req.action, req.value)
    except KeyError as e:
        raise HTTPException(404, "телевизор не найден") from e
    except ValueError as e:
        raise HTTPException(400, f"неизвестная команда {req.action}") from e
    except RuntimeError as e:
        raise HTTPException(422, str(e)) from e
    return {"ok": True}


@app.get("/api/status/{device}")
async def status(device: str):
    try:
        return await run_in_threadpool(_target(device).status, device)
    except KeyError as e:
        raise HTTPException(404, "телевизор не найден") from e


# Opening the library asks for every visible poster at once; a few ffmpeg runs at a time
# keep the first visit from stalling streams that are already playing.
_poster_slots = asyncio.Semaphore(2)


@app.get("/poster/{item_id}.jpg")
async def poster(request: Request, item_id: str, series: bool = False):
    item = _item(item_id)
    try:
        src, path, probe = await run_in_threadpool(posters.locate, item, series)
        if not path.exists():
            # Only making a picture waits for a slot; ready ones are served right away.
            async with _poster_slots:
                path = await run_in_threadpool(posters.render, item, probe, src, path)
    except Exception as e:
        log.info("no poster for %s: %s", item.rel, e)
        raise HTTPException(404, "нет картинки") from e
    # Revalidated on every view: replacing poster.jpg changes the picture without changing any
    # URL the page knows. The cache file is named by a hash of its source, which makes the
    # name a ready ETag; Starlette's FileResponse doesn't answer If-None-Match by itself.
    headers = {"Cache-Control": "no-cache", "ETag": f'"{path.stem}"'}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type="image/jpeg", headers=headers)


@app.get("/media/{item_id}.{ext}")
async def direct(item_id: str, ext: str):
    item = _item(item_id)
    # Starlette's FileResponse answers Range requests, which the TV needs for seeking.
    return FileResponse(item.path, media_type="video/webm" if ext == "webm" else "video/mp4")


async def _tail(stream: asyncio.StreamReader, keep: int = 4096) -> bytes:
    # Left unread, a full stderr pipe blocks ffmpeg mid-stream on files with broken frames.
    tail = b""
    while chunk := await stream.read(4096):
        tail = (tail + chunk)[-keep:]
    return tail


async def _pipe(cmd: list[str], request: Request, key: tuple[str, str],
                chunk: int = 256 * 1024):
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    assert proc.stdout is not None and proc.stderr is not None
    err_task = asyncio.create_task(_tail(proc.stderr))
    prev = _streams.get(key)
    if prev is not None and prev.returncode is None:
        prev.kill()
    _streams[key] = proc
    try:
        while True:
            data = await proc.stdout.read(chunk)
            if not data:
                break
            yield data
            if await request.is_disconnected():
                break
    finally:
        if _streams.get(key) is proc:
            del _streams[key]
        # Shielded: a client disconnect cancels this generator, and an abandoned cleanup
        # would leak the process and its pipes.
        tail = b""
        with anyio.CancelScope(shield=True), anyio.move_on_after(10):
            if proc.returncode is None:
                proc.kill()
            # proc.wait() returns only after every pipe closes, and stdout paused by a slow
            # client never reaches EOF unless it is read out.
            while await proc.stdout.read(chunk):
                pass
            await proc.wait()
            tail = await err_task
        err = tail.decode(errors="ignore").strip()
        if err and proc.returncode not in (0, -9):
            log.warning("ffmpeg (%s): %s", proc.returncode, err[-500:])


# MPEG-TS is for DLNA TVs; SaluteTV lists video/mpeg among its formats, not video/mp2t.
STREAM_FORMATS = {"mp4": ("mp4", "video/mp4"), "ts": ("mpegts", "video/mpeg")}


@app.api_route("/stream/{item_id}.{ext}", methods=["GET", "HEAD"])
async def stream(request: Request, item_id: str, ext: str, mode: str = "remux",
                 audio: int | None = None, start: float = 0.0, key: str | None = None):
    if mode not in ("remux", "transcode"):
        raise HTTPException(400, "mode")
    if ext not in STREAM_FORMATS:
        raise HTTPException(404, "нет такого формата")
    container, media_type = STREAM_FORMATS[ext]
    if key is not None and not renderers.is_current(key):
        raise HTTPException(404, "поток уже заменён")
    item = _item(item_id)
    if request.method == "HEAD":
        # The DLNA player asks for the type before playing; an ffmpeg for that would only
        # compete with the real request's one.
        return Response(media_type=media_type)
    client = request.client.host if request.client else ""
    if await run_in_threadpool(manager.reopened, client, f"{request.url.path}?{request.url.query}"):
        raise HTTPException(503, "фильм запускается заново с места обрыва")
    try:
        probe = await run_in_threadpool(media.probe, item)
    except Exception as e:
        raise HTTPException(422, f"ffprobe не смог прочитать файл: {e}") from e
    # May run a trial ffmpeg once (media.gpu_tonemap), which must not stall the event loop.
    cmd = await run_in_threadpool(media.ffmpeg_stream_cmd, item, probe, mode, audio, start,
                                  container)
    log.info("ffmpeg: %s", " ".join(cmd))
    return StreamingResponse(_pipe(cmd, request, (client, item.id)), media_type=media_type)


@app.get("/subs/{item_id}/{key}.vtt")
async def subs(request: Request, item_id: str, key: str, start: float = 0.0):
    item = _item(item_id)
    cmd = media.ffmpeg_subs_cmd(item, key)
    if cmd is None:
        raise HTTPException(404, "субтитры не найдены")
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise HTTPException(422, f"ffmpeg: {err.decode(errors='ignore')[-300:]}")
    vtt = media.shift_vtt(out.decode("utf-8", errors="replace"), start)
    return Response(vtt, media_type="text/vtt; charset=utf-8")


def _banner(lan_ip: str | None) -> str:
    # Escape codes in a redirected log or under systemd turn into garbage; NO_COLOR is
    # the common convention for turning colors off (https://no-color.org).
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def paint(text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if color else text

    try:
        ver = version("tv-cast")
    except PackageNotFoundError:
        ver = "dev"

    def url(host: str) -> str:
        return paint(f"http://{host}:", "36") + paint(str(settings.port), "1;36") + paint("/", "36")

    rows = [
        ("Local", url("localhost")),
        ("Network", url(lan_ip) if lan_ip else paint("не найден", "33")),
        ("Library", str(settings.media_dir)),
        ("TVs", " + ".join(["mDNS", *settings.known_hosts])),
        ("Autoplay", "on" if settings.autoplay else "off"),
    ]
    width = max(len(label) for label, _ in rows) + 1
    lines = ["", f"  {paint('▶ tv-cast', '1;35')} {paint('v' + ver, '2')}", ""]
    lines += [
        f"  {paint('➜', '32')}  {paint((label + ':').ljust(width), '1')}  {value}"
        for label, value in rows
    ]
    return "\n".join([*lines, ""])


def main():
    if sys.argv[1:2] == ["twitch"]:
        return twitch_cli(sys.argv[2:])
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    print(_banner(lan_ip()), flush=True)
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level="warning")


if __name__ == "__main__":
    main()
