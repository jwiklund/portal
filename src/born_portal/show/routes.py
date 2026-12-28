import asyncio
import os
import re
import uuid
from pathlib import Path

import aiofiles
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from born_portal.auth.guard import allow_anonymous, auth
from born_portal.core import (
    ADMIN_ROLE,
    BASE_URL,
    SHOWS_CACHE_DIR,
    SHOWS_DIR,
    form_value,
    redirect,
    render,
)
from born_portal.errors import record_error

SHOWS_DIR.mkdir(exist_ok=True)

SHOWS_CACHE_DIR.mkdir(exist_ok=True)

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".webm"}

_conversion_status: dict[str, str] = {}


_STREAM_FILE_RE = re.compile(
    r"^(.+)-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.mp4$"
)


def _list_shows() -> list[dict]:
    """Scan SHOWS_DIR for video files and match against cached streams."""
    # Build stem -> stream_id mapping from cached stream files
    stream_map: dict[str, str] = {}
    for f in SHOWS_CACHE_DIR.iterdir():
        if f.is_file():
            m = _STREAM_FILE_RE.match(f.name)
            if m:
                stream_map[m.group(1)] = m.group(2)

    files = []
    for f in sorted(SHOWS_DIR.iterdir(), key=os.path.getmtime, reverse=True):
        if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS:
            # Skip cached stream files in case they are in the same directory
            if _STREAM_FILE_RE.match(f.name):
                continue

            stream_id = stream_map.get(f.stem)
            status = _conversion_status.get(f.name, "ready" if stream_id else "")

            files.append(
                {
                    "name": f.stem,
                    "filename": f.name,
                    "size": f.stat().st_size,
                    "stream_id": stream_id,
                    "status": status,
                }
            )
    return files


def _stream_filename_pattern(name: str) -> bool:
    """Validate a stream filename matches 'stem-uuid.mp4' pattern."""
    return bool(
        re.match(
            r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", name
        )
    )


async def _check_codecs(filepath: Path) -> str:
    """Run ffprobe, return 'copy' if all video=h264 and all audio=aac, else 'reencode'."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_name,codec_type",
        "-of",
        "csv=p=0",
        str(filepath),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()

    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {stderr.decode()[:500]}")

    output = stdout.decode().strip()
    if not output:
        raise RuntimeError("ffprobe returned no stream info")

    for line in output.splitlines():
        parts = line.split(",")
        if len(parts) != 2:
            continue
        codec_type = parts[1].strip()
        codec_name = parts[0].strip()
        if codec_type == "video" and codec_name != "h264":
            return "reencode"
        if codec_type == "audio" and codec_name != "aac":
            return "reencode"

    return "copy"


async def _convert(filepath: Path, output_path: Path):
    """Run ffmpeg conversion (remux or re-encode) as background task."""
    filename = filepath.name
    try:
        _conversion_status[filename] = "converting"

        mode = await _check_codecs(filepath)

        if mode == "copy":
            cmd = [
                "ffmpeg",
                "-i",
                str(filepath),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(output_path),
                "-y",
            ]
        else:
            cmd = [
                "ffmpeg",
                "-i",
                str(filepath),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(output_path),
                "-y",
            ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            _conversion_status[filename] = "error"
            print(f"ffmpeg error for {filename}: {stderr.decode()[:500]}")
            await record_error(
                None,
                RuntimeError(f"ffmpeg failed for {filename}"),
                context={"file": filename, "stderr": stderr.decode()[:500]},
            )
        else:
            _conversion_status[filename] = "ready"

    except FileNotFoundError:
        _conversion_status[filename] = "error"
        print(f"ffmpeg/ffprobe not found while converting {filename}")
        await record_error(
            None,
            RuntimeError("ffmpeg/ffprobe not found"),
            context={"file": filename},
        )
    except Exception as e:  # noqa: BLE001
        _conversion_status[filename] = "error"
        print(f"Conversion error for {filename}: {e}")
        await record_error(None, e, context={"file": filename})


_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte range header.

    Returns ``(start, end)`` inclusive, or ``None`` for non-bytes / multipart
    ranges that should be ignored. Raises ``HTTPException`` (400 / 416) for
    malformed or unsatisfiable single byte ranges.
    """
    value = range_header.strip()
    if not value.lower().startswith("bytes=") or "," in value:
        return None
    match = _RANGE_RE.match(value)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid Range header")
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        raise HTTPException(status_code=400, detail="Invalid Range header")

    if not start_s:
        suffix = int(end_s)
        if suffix <= 0 or file_size <= 0:
            raise HTTPException(status_code=416, detail="Range not satisfiable")
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
        if start >= file_size or start > end:
            raise HTTPException(status_code=416, detail="Range not satisfiable")
        end = min(end, file_size - 1)
    return start, end


def register_routes(app, header):
    header.register("/shows", "Shows", section="menu", admin_only=True, order=50)

    @app.get("/shows")
    @auth(roles=[ADMIN_ROLE])
    async def shows_page(request: Request):
        return await render("shows.html", request, shows=_list_shows())

    @app.post("/shows/convert")
    @auth(roles=[ADMIN_ROLE])
    async def shows_convert(request: Request):
        form = await request.form()
        filename = form_value(form, "filename") or ""

        if not filename:
            return await render(
                "shows.html",
                request,
                shows=_list_shows(),
                error="No filename provided.",
            )

        filepath = (SHOWS_DIR / filename).resolve()
        if not filepath.is_relative_to(SHOWS_DIR.resolve()) or not filepath.is_file():
            return await render(
                "shows.html",
                request,
                shows=_list_shows(),
                error=f"File not found: {filename}",
            )

        if filepath.suffix.lower() not in VIDEO_EXTENSIONS:
            return await render(
                "shows.html",
                request,
                shows=_list_shows(),
                error=f"Unsupported file type: {filepath.suffix}",
            )

        current_status = _conversion_status.get(filename, "")
        if current_status == "converting":
            return await render(
                "shows.html",
                request,
                shows=_list_shows(),
                error=f"Already converting: {filename}",
            )

        stream_id = f"{filepath.stem}-{uuid.uuid4()}"
        output_path = SHOWS_CACHE_DIR / f"{stream_id}.mp4"

        asyncio.create_task(_convert(filepath, output_path))

        return redirect("/shows")

    @app.get("/shows/video/{id}.mp4")
    @allow_anonymous()
    async def shows_video(request: Request, id: str):
        if not _stream_filename_pattern(id):
            return await render("error.html", request, message="Invalid stream ID.")
        shows = [s for s in _list_shows() if s.get("stream_id") == id]
        if len(shows) == 0:
            return await render("error.html", request, message="Stream not found.")
        stream_file = (
            SHOWS_CACHE_DIR / f"{shows[0]['name']}-{shows[0]['stream_id']}.mp4"
        )
        if not stream_file.exists() or not stream_file.is_file():
            return await render("error.html", request, message="Stream file not found.")

        file_size = stream_file.stat().st_size

        range_header = request.headers.get("range")
        byte_range = (
            _parse_byte_range(range_header, file_size) if range_header else None
        )

        if byte_range is not None:
            start, end = byte_range
            content_length = end - start + 1
            status = 206
            headers = {
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Content-Length": str(content_length),
                "Content-Disposition": "inline",
            }
        else:
            start, end = 0, file_size - 1
            content_length = file_size
            status = 200
            headers = {
                "Accept-Ranges": "bytes",
                "Content-Length": str(content_length),
                "Content-Disposition": "inline",
            }

        async def data_provider():
            async with aiofiles.open(stream_file, "rb") as f:
                await f.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = await f.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            data_provider(),
            status_code=status,
            headers=headers,
            media_type="video/mp4",
        )

    @app.get("/shows/{id}")
    @auth(roles=[ADMIN_ROLE])
    async def shows_player(request: Request, id: str):
        if not _stream_filename_pattern(id):
            return await render("error.html", request, message="Invalid stream ID.")
        shows = [s for s in _list_shows() if s.get("stream_id") == id]
        if len(shows) == 0:
            return await render("error.html", request, message="Stream not found.")
        stream_file = (
            SHOWS_CACHE_DIR / f"{shows[0]['name']}-{shows[0]['stream_id']}.mp4"
        )
        if not stream_file.exists() or not stream_file.is_file():
            return await render("error.html", request, message="Stream file not found.")

        return await render(
            "shows_player.html",
            request,
            id=id,
            title=shows[0]["name"],
            video_url=f"{BASE_URL}/shows/video/{id}.mp4",
        )
