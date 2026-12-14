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
    image_prompt: Optional[str] = ""
    image_file_id: Optional[str] = None
    image_url: Optional[str] = None
    audio_file_id: Optional[str] = None
    audio_url: str


class RenderRequest(BaseModel):
    episode_id: str = Field(default="episode")
    width: int = Field(default=1080)
    height: int = Field(default=1920)
    fps: int = Field(default=30)
    scenes: List[SceneItem]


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


def get_audio_duration(audio_path: Path) -> float:
    out = run_cmd([
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ])
    try:
        dur = float(out)
        return max(1.0, dur)
    except ValueError:
        return 4.0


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


def detect_setting(text: str) -> str:
    t = text.lower()
    if any(k in t for k in ("library", "book", "ห้องสมุด", "หนังสือ")):
        return "library"
    if any(k in t for k in ("counter", "cash", "ticket", "เคาน์เตอร์", "ตะกร้า", "ตั๋ว")):
        return "counter"
    if any(k in t for k in ("room", "door", "archive", "ห้อง", "ประตู")):
        return "room"
    return "hallway"


def draw_background(img: Image.Image, setting: str, width: int, height: int) -> None:
    draw = ImageDraw.Draw(img)
    floor_y = int(height * 0.72)

    # พื้นหลังหลักโทนมืดลึกลับแบบมินิมอล
    draw.rectangle([0, 0, width, floor_y], fill=(24, 28, 38))
    # พื้นด้านล่าง
    draw.rectangle([0, floor_y, width, height], fill=(44, 39, 36))
    draw.line([(0, floor_y), (width, floor_y)], fill=(15, 15, 18), width=6)

    if setting == "library":
        # ชั้นหนังสือด้านหลัง
        for shelf_x in [70, 395, 720]:
            draw.rectangle(
                [shelf_x, int(height * 0.22), shelf_x + 270, floor_y],
                fill=(56, 44, 36),
                outline=(16, 16, 18),
                width=5,
            )
            for row_y in range(int(height * 0.28), floor_y - 40, 120):
                draw.line(
                    [(shelf_x + 12, row_y), (shelf_x + 258, row_y)],
                    fill=(34, 26, 22),
                    width=6,
                )
    elif setting == "counter":
        # เคาน์เตอร์ไม้ด้านหน้าฉาก
        draw.rectangle(
            [140, int(height * 0.54), width - 140, floor_y],
            fill=(76, 58, 44),
            outline=(16, 16, 18),
            width=6,
        )
        draw.rectangle(
            [120, int(height * 0.52), width - 120, int(height * 0.555)],
            fill=(98, 76, 58),
            outline=(16, 16, 18),
            width=5,
        )
    elif setting == "room":
        # บานประตูและกรอบผนัง
        draw.rectangle(
            [int(width * 0.58), int(height * 0.30), int(width * 0.86), floor_y],
            fill=(42, 48, 62),
            outline=(16, 16, 18),
            width=6,
        )
    else:
        # ทางเดินมีเส้นนำสายตาและโคมไฟเพดาน
        draw.line(
            [(0, int(height * 0.18)), (width, int(height * 0.18))],
            fill=(55, 62, 78),
            width=5,
        )
        draw.line(
            [(int(width * 0.5), 0), (int(width * 0.5), int(height * 0.18))],
            fill=(70, 75, 88),
            width=4,
        )
        draw.ellipse(
            [int(width * 0.5) - 24, int(height * 0.18) - 10, int(width * 0.5) + 24, int(height * 0.18) + 14],
            fill=(250, 204, 21),
            outline=(16, 16, 18),
            width=3,
        )


def draw_mark_stickman(
    img: Image.Image, scene_idx: int, width: int, height: int
) -> None:
    draw = ImageDraw.Draw(img)

    # ปรับตำแหน่งของมาร์คเล็กน้อยตามเลขฉากให้ภาพดูมีชีวิตชีวา
    positions = [
        int(width * 0.36),
        int(width * 0.44),
        int(width * 0.32),
        int(width * 0.48),
    ]
    cx = positions[(scene_idx - 1) % len(positions)]
    cy = int(height * 0.72)

    # ลำแสงไฟฉายสีเหลืองอ่อนส่องไปทางขวา
    beam_poly = [(cx + 95, cy - 155), (width, cy - 360), (width, cy + 45)]
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.polygon(beam_poly, fill=(255, 230, 90, 58))
    img.alpha_composite(overlay)

    # ขาสติ๊กแมน (สีเทา ขอบดำหนา)
    draw.line([(cx, cy - 110), (cx - 45, cy)], fill=(18, 18, 20), width=22)
    draw.line([(cx, cy - 110), (cx - 45, cy)], fill=(150, 156, 168), width=12)

    draw.line([(cx, cy - 110), (cx + 45, cy)], fill=(18, 18, 20), width=22)
    draw.line([(cx, cy - 110), (cx + 45, cy)], fill=(150, 156, 168), width=12)

    # ลำตัว
    draw.line([(cx, cy - 230), (cx, cy - 110)], fill=(18, 18, 20), width=24)
    draw.line([(cx, cy - 230), (cx, cy - 110)], fill=(150, 156, 168), width=14)

    # แขนถือไฟฉายสีเหลือง
    draw.line([(cx, cy - 205), (cx + 85, cy - 155)], fill=(18, 18, 20), width=18)
    draw.line([(cx, cy - 205), (cx + 85, cy - 155)], fill=(150, 156, 168), width=10)
    draw.rectangle(
        [cx + 75, cy - 168, cx + 118, cy - 142],
        fill=(250, 204, 21),
        outline=(18, 18, 20),
        width=4,
    )

    # หัวกลม + ตาจุด
    head_r = 46
    hy = cy - 280
    draw.ellipse(
        [cx - head_r, hy - head_r, cx + head_r, hy + head_r],
        fill=(222, 226, 232),
        outline=(18, 18, 20),
        width=6,
    )
    draw.ellipse([cx + 8, hy - 8, cx + 18, hy + 2], fill=(18, 18, 20))
    draw.ellipse([cx + 26, hy - 8, cx + 36, hy + 2], fill=(18, 18, 20))

    # หมวกบีนนี่สีแดง
    draw.pieslice(
        [cx - head_r - 4, hy - head_r - 28, cx + head_r + 4, hy + 4],
        start=180,
        end=360,
        fill=(220, 38, 38),
        outline=(18, 18, 20),
        width=5,
    )
    draw.rectangle(
        [cx - head_r - 4, hy - 22, cx + head_r + 4, hy - 6],
        fill=(239, 68, 68),
        outline=(18, 18, 20),
        width=4,
    )


def render_stickman_scene_image(
    scene: SceneItem, scene_idx: int, width: int, height: int, out_png: Path
) -> None:
    img = Image.new("RGBA", (width, height), (24, 28, 38, 255))
    context_text = f"{scene.narration or ''} {scene.image_prompt or ''}"
    setting = detect_setting(context_text)
    draw_background(img, setting, width, height)
    draw_mark_stickman(img, scene_idx, width, height)
    img.convert("RGB").save(out_png, "PNG")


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


def build_motion_expression(idx: int, duration: float, fps: int, width: int, height: int) -> str:
    total_frames = max(1, int(duration * fps))
    mode = idx % 3

    if mode == 1:
        # ซูมเข้าช้าๆ กึ่งกลางภาพ
        z_expr = "min(zoom+0.0008,1.08)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif mode == 2:
        # ซูมคงที่เล็กน้อยและแพนจากซ้ายไปขวา
        z_expr = "1.06"
        x_expr = f"(iw-iw/zoom)*min(on/{total_frames},1)"
        y_expr = "ih/2-(ih/zoom/2)"
    else:
        # ซูมออกเล็กน้อยจาก 1.07 มาที่ 1.00
        z_expr = f"max(1.07-0.07*(on/{total_frames}),1.0)"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"

    return (
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1,"
        f"zoompan=z='{z_expr}':d={total_frames}:"
        f"x='{x_expr}':y='{y_expr}':s={width}x{height}:fps={fps}[bg];"
        f"[1:v]scale={width}:{height}[sub];"
        f"[bg][sub]overlay=0:0:shortest=1[vout]"
    )


def render_single_scene(
    idx: int,
    scene: SceneItem,
    img_path: Path,
    audio_path: Path,
    work_dir: Path,
    width: int,
    height: int,
    fps: int,
) -> Path:
    duration = get_audio_duration(audio_path)
    sub_png = work_dir / f"sub_{idx:02d}.png"
    scene_mp4 = work_dir / f"scene_{idx:02d}.mp4"

    build_subtitle_overlay(scene.narration, width, height, sub_png)
    filter_complex = build_motion_expression(idx, duration, fps, width, height)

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
    return {"status": "ok", "font": THAI_FONT_PATH, "renderer_mode": "procedural_stickman"}


@app.post("/render")
async def render_episode(
    req: RenderRequest,
    x_api_key: Optional[str] = Header(default=None),
):
    if RENDER_API_KEY and x_api_key != RENDER_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API Key")

    if not req.scenes:
        raise HTTPException(status_code=400, detail="scenes must not be empty")

    work_dir = Path(tempfile.mkdtemp(prefix="ep_render_", dir="/app/tmp"))
    scene_videos: List[Path] = []

    try:
        async with httpx.AsyncClient(
            timeout=60.0, follow_redirects=True
        ) as client:
            for idx, sc in enumerate(req.scenes, start=1):
                img_file = work_dir / f"img_{idx:02d}.png"
                aud_file = work_dir / f"aud_{idx:02d}.mp3"

                # ดาวน์โหลดเสียง TTS และวาดภาพสติ๊กแมนของฉากนั้น
                await download_file(client, sc.audio_url, aud_file)
                render_stickman_scene_image(
                    scene=sc,
                    scene_idx=idx,
                    width=req.width,
                    height=req.height,
                    out_png=img_file,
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
                )
                scene_videos.append(clip_path)

        concat_txt = work_dir / "concat.txt"
        concat_lines = [f"file '{p.as_posix()}'" for p in scene_videos]
        concat_txt.write_text("\n".join(concat_lines), encoding="utf-8")

        safe_ep_id = re.sub(r"[^A-Za-z0-9_-]", "_", req.episode_id)
        final_mp4 = work_dir / f"{safe_ep_id}_9x16.mp4"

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
