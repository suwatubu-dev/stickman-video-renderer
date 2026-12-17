import asyncio
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

app = FastAPI(title="Stickman 9:16 Video Renderer")

RENDER_API_KEY = os.getenv("RENDER_API_KEY", "").strip()


class SceneItem(BaseModel):
    scene: int
    scene_pad: Optional[str] = None
    narration: str = ""
    image_file_id: Optional[str] = None
    image_url: str
    audio_file_id: Optional[str] = None
    audio_url: str


class RenderRequest(BaseModel):
    episode_id: str = Field(default="episode")
    width: int = Field(default=1080)
    height: int = Field(default=1920)
    fps: int = Field(default=30)
    scenes: List[SceneItem]


class ConcatRequest(BaseModel):
    episode_id: str = Field(default="episode")
    output_name: Optional[str] = None
    video_urls: List[str] = Field(min_length=2)


def find_thai_font() -> str:
    candidates = [
        "/app/tahoma.ttf",
        "/app/tahomabd.ttf",
        "/app/fonts/tahomabd.ttf",
        "/app/fonts/tahoma.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansThai-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/tlwg/Garuda-Bold.ttf",
        "/usr/share/fonts/truetype/tlwg/Loma.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path

    for root, _, files in os.walk("/app"):
        for f in files:
            if f.lower().endswith((".ttf", ".otf", ".ttc")) and "tahoma" in f.lower():
                return os.path.join(root, f)

    for root, _, files in os.walk("/usr/share/fonts"):
        for f in files:
            if f.lower().endswith((".ttf", ".otf", ".ttc")) and (
                "thai" in f.lower() or "noto" in f.lower()
            ):
                return os.path.join(root, f)

    raise RuntimeError("ไม่พบฟอนต์ภาษาไทยในระบบ")


THAI_FONT_PATH = find_thai_font()


def run_cmd(cmd: List[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\nSTDERR: {proc.stderr}")
    return proc.stdout.strip()


def get_media_duration(media_path: Path, fallback: float = 4.0) -> float:
    out = run_cmd([
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ])
    try:
        dur = float(out)
        return max(0.5, dur)
    except ValueError:
        return fallback


def _is_html_response(content: bytes) -> bool:
    head = content[:256].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


async def download_file(client: httpx.AsyncClient, url: str, dest: Path) -> None:
    resp = await client.get(url)
    resp.raise_for_status()
    content = resp.content

    if _is_html_response(content):
        html_text = content.decode("utf-8", errors="ignore")
        confirm_match = re.search(r'href="(/uc\?export=download[^"]+)"', html_text)
        if confirm_match:
            confirm_url = "https://drive.google.com" + confirm_match.group(1).replace(
                "&amp;", "&"
            )
            resp2 = await client.get(confirm_url)
            resp2.raise_for_status()
            content = resp2.content

    if _is_html_response(content):
        raise RuntimeError(
            f"ดาวน์โหลดไฟล์ไม่ได้ (กรุณาตรวจสิทธิ์ไฟล์ใน Google Drive เป็น Anyone with the link): {url}"
        )

    dest.write_bytes(content)


def build_subtitle_overlay(
    text: str, width: int, height: int, out_png: Path
) -> None:
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    clean_text = re.sub(r"\s+", " ", (text or "").strip())
    if not clean_text:
        overlay.save(out_png, "PNG")
        return

    font_size = 44 if width >= 1080 else 36
    font = ImageFont.truetype(THAI_FONT_PATH, font_size)
    draw = ImageDraw.Draw(overlay)

    wrapped_lines: List[str] = []
    max_text_width = int(width * 0.80)

    current_line = ""
    tokens = re.findall(r"\S+\s*|\s+", clean_text)
    for token in tokens:
        candidate = current_line + token
        bbox = draw.textbbox((0, 0), candidate.strip(), font=font)
        line_w = bbox[2] - bbox[0]
        if line_w <= max_text_width or not current_line.strip():
            current_line = candidate
        else:
            wrapped_lines.append(current_line.strip())
            current_line = token.lstrip()

    if current_line.strip():
        wrapped_lines.append(current_line.strip())

    final_lines: List[str] = []
    for line in wrapped_lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        if (bbox[2] - bbox[0]) <= max_text_width:
            final_lines.append(line)
        else:
            chunk = ""
            for ch in line:
                test_chunk = chunk + ch
                b = draw.textbbox((0, 0), test_chunk, font=font)
                if (b[2] - b[0]) <= max_text_width or not chunk:
                    chunk = test_chunk
                else:
                    final_lines.append(chunk)
                    chunk = ch
            if chunk:
                final_lines.append(chunk)

    line_height = int(font_size * 1.38)
    pad_x = 28
    pad_y = 18
    box_h = len(final_lines) * line_height + pad_y * 2

    max_line_w = 0
    for line in final_lines:
        b = draw.textbbox((0, 0), line, font=font)
        max_line_w = max(max_line_w, b[2] - b[0])

    box_w = min(width - 80, max_line_w + pad_x * 2)
    box_x1 = (width - box_w) // 2
    box_y2 = int(height * 0.86)
    box_y1 = box_y2 - box_h
    box_x2 = box_x1 + box_w

    draw.rounded_rectangle(
        [box_x1, box_y1, box_x2, box_y2],
        radius=20,
        fill=(0, 0, 0, 175),
    )

    y_cursor = box_y1 + pad_y
    for line in final_lines:
        b = draw.textbbox((0, 0), line, font=font)
        lw = b[2] - b[0]
        lx = (width - lw) // 2
        draw.text(
            (lx, y_cursor),
            line,
            font=font,
            fill=(255, 255, 255, 255),
            stroke_width=2,
            stroke_fill=(0, 0, 0, 220),
        )
        y_cursor += line_height

    overlay.save(out_png, "PNG")


def render_single_scene(
    idx: int,
    scene: SceneItem,
    img_path: Path,
    audio_path: Path,
    work_dir: Path,
    width: int,
    height: int,
    fps: int,
    is_last_scene: bool = False,
) -> Path:
    audio_dur = get_media_duration(audio_path, fallback=4.0)
    tail_pad = 0.85 if is_last_scene else 0.15
    duration = round(audio_dur + tail_pad, 3)

    sub_png = work_dir / f"sub_{idx:02d}.png"
    scene_mp4 = work_dir / f"scene_{idx:02d}.mp4"

    build_subtitle_overlay(scene.narration, width, height, sub_png)

    filter_complex = (
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1,"
        f"zoompan=z='min(zoom+0.0008,1.08)':d={max(1, int(duration * fps))}:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={width}x{height}:fps={fps}[bg];"
        f"[1:v]scale={width}:{height}[sub];"
        f"[bg][sub]overlay=0:0:shortest=1[vout]"
    )

    run_cmd([
        "ffmpeg",
        "-y",
        "-loop",
        "1",
        "-i",
        str(img_path),
        "-i",
        str(sub_png),
        "-i",
        str(audio_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-map",
        "2:a",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-t",
        f"{duration:.3f}",
        str(scene_mp4),
    ])

    return scene_mp4


@app.get("/health")
def health():
    return {"status": "ok", "font": THAI_FONT_PATH}


@app.post("/render")
async def render_episode(
    req: RenderRequest,
    x_api_key: Optional[str] = Header(default=None),
):
    if RENDER_API_KEY and x_api_key != RENDER_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API Key")

    if not req.scenes:
        raise HTTPException(status_code=400, detail="scenes must not be empty")

    Path("/app/tmp").mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="ep_render_", dir="/app/tmp"))
    scene_videos: List[Path] = []

    try:
        async with httpx.AsyncClient(
            timeout=60.0, follow_redirects=True
        ) as client:
            total_scenes = len(req.scenes)
            for idx, sc in enumerate(req.scenes, start=1):
                img_file = work_dir / f"img_{idx:02d}.jpg"
                aud_file = work_dir / f"aud_{idx:02d}.mp3"

                await asyncio.gather(
                    download_file(client, sc.image_url, img_file),
                    download_file(client, sc.audio_url, aud_file),
                )

                clip_path = render_single_scene(
                    idx=idx,
                    scene=sc,
                    img_path=img_file,
                    audio_path=aud_file,
                    work_dir=work_dir,
                    width=req.width,
                    height=req.height,
                    fps=req.fps,
                    is_last_scene=(idx == total_scenes),
                )
                scene_videos.append(clip_path)

        concat_txt = work_dir / "concat.txt"
        concat_lines = [f"file '{p.as_posix()}'" for p in scene_videos]
        concat_txt.write_text("\n".join(concat_lines), encoding="utf-8")

        merged_mp4 = work_dir / "merged_raw.mp4"
        run_cmd([
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_txt),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(merged_mp4),
        ])

        total_dur = get_media_duration(merged_mp4, fallback=1.0)
        fade_dur = min(0.45, max(0.1, total_dur * 0.05))
        fade_start = max(0.0, total_dur - fade_dur)

        safe_ep_id = re.sub(r"[^A-Za-z0-9_-]", "_", req.episode_id)
        final_mp4 = work_dir / f"{safe_ep_id}_9x16.mp4"

        run_cmd([
            "ffmpeg",
            "-y",
            "-i",
            str(merged_mp4),
            "-c:v",
            "copy",
            "-af",
            f"afade=t=out:st={fade_start:.3f}:d={fade_dur:.3f}",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(final_mp4),
        ])

        return FileResponse(
            path=str(final_mp4),
            media_type="video/mp4",
            filename=f"{safe_ep_id}_9x16.mp4",
            background=BackgroundTask(shutil.rmtree, work_dir, ignore_errors=True),
        )

    except Exception as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/concat")
async def concat_parts(
    req: ConcatRequest,
    x_api_key: Optional[str] = Header(default=None),
):
    if RENDER_API_KEY and x_api_key != RENDER_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API Key")

    if len(req.video_urls) < 2:
        raise HTTPException(status_code=400, detail="video_urls must have at least 2 items")

    Path("/app/tmp").mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="ep_concat_", dir="/app/tmp"))
    part_files: List[Path] = []

    try:
        async with httpx.AsyncClient(
            timeout=120.0, follow_redirects=True
        ) as client:
            for idx, url in enumerate(req.video_urls, start=1):
                part_mp4 = work_dir / f"part_{idx:02d}.mp4"
                await download_file(client, url, part_mp4)
                part_files.append(part_mp4)

        concat_txt = work_dir / "concat_parts.txt"
        concat_lines = [f"file '{p.as_posix()}'" for p in part_files]
        concat_txt.write_text("\n".join(concat_lines), encoding="utf-8")

        merged_mp4 = work_dir / "merged_parts.mp4"
        try:
            run_cmd([
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c",
                "copy",
                str(merged_mp4),
            ])
        except RuntimeError:
            run_cmd([
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                str(merged_mp4),
            ])

        total_dur = get_media_duration(merged_mp4, fallback=1.0)
        fade_dur = min(0.45, max(0.1, total_dur * 0.05))
        fade_start = max(0.0, total_dur - fade_dur)

        safe_ep_id = re.sub(r"[^A-Za-z0-9_-]", "_", req.episode_id)
        out_filename = (
            re.sub(r"[^A-Za-z0-9._-]", "_", req.output_name)
            if req.output_name
            else f"{safe_ep_id}_FULL_9x16.mp4"
        )
        if not out_filename.lower().endswith(".mp4"):
            out_filename += ".mp4"

        final_mp4 = work_dir / out_filename
        run_cmd([
            "ffmpeg",
            "-y",
            "-i",
            str(merged_mp4),
            "-c:v",
            "copy",
            "-af",
            f"afade=t=out:st={fade_start:.3f}:d={fade_dur:.3f}",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(final_mp4),
        ])

        return FileResponse(
            path=str(final_mp4),
            media_type="video/mp4",
            filename=out_filename,
            background=BackgroundTask(shutil.rmtree, work_dir, ignore_errors=True),
        )

    except Exception as e:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))
