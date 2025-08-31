"""Media processing for TikTok posts.

Handles image downloading, format conversion (PNG -> JPEG),
resizing for TikTok dimensions, and slideshow video generation.
"""

import os
import io
import glob
import random
import tempfile
import subprocess
import threading
import requests
from pathlib import Path
from typing import Optional

try:
    from PIL import Image
except ImportError:
    Image = None
    print("[TIKTOK] WARNING: Pillow not installed. Run: pip install Pillow")

# Use bundled ffmpeg from imageio-ffmpeg if system ffmpeg not found
FFMPEG_BIN = "ffmpeg"
try:
    import imageio_ffmpeg
    FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent
TEMP_DIR = BASE_DIR / "data" / "temp"
TEMP_DIR.mkdir(parents=True, exist_ok=True)

# TikTok recommended dimensions
TIKTOK_PORTRAIT = (1080, 1350)  # 4:5 portrait for photo posts
TIKTOK_VERTICAL = (1080, 1920)  # 9:16 vertical for video/stories
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10MB download cap


MIN_IMAGE_BYTES = 1024  # 1KB — anything smaller is likely a placeholder/GIF stub

# Lock to prevent concurrent ffmpeg calls across workers
_FFMPEG_LOCK = threading.Lock()

# Niche media directories
SOUNDS_DIR = BASE_DIR / "data" / "sounds"
BACKGROUNDS_DIR = BASE_DIR / "data" / "niche_backgrounds"

# Windows Arial Bold for text overlays
_FONT_PATH = "C:/Windows/Fonts/arialbd.ttf"


def download_image(url: str, timeout: int = 30) -> bytes:
    """Download image bytes from a URL. Rejects placeholder images (<1KB)."""
    resp = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        timeout=timeout,
        stream=True,
    )
    resp.raise_for_status()

    content_type = resp.headers.get("Content-Type", "")
    if "image" not in content_type and "octet-stream" not in content_type:
        raise ValueError(f"Not an image: Content-Type={content_type}")

    chunks = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        total += len(chunk)
        if total > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds {MAX_IMAGE_BYTES} bytes")
        chunks.append(chunk)

    data = b"".join(chunks)

    if len(data) < MIN_IMAGE_BYTES:
        raise ValueError(
            f"Image too small ({len(data)} bytes) — likely a placeholder. URL: {url[:80]}"
        )

    return data


def process_image_for_tiktok(
    image_bytes: bytes,
    target_size: tuple[int, int] = TIKTOK_PORTRAIT,
    output_format: str = "JPEG",
    quality: int = 90,
) -> bytes:
    """Convert and resize an image for TikTok posting.

    - Converts PNG/other to JPEG (TikTok rejects PNG)
    - Resizes to fit target dimensions (letterboxed with white)
    - Returns JPEG or WEBP bytes
    """
    if Image is None:
        raise RuntimeError("Pillow is required: pip install Pillow")

    img = Image.open(io.BytesIO(image_bytes))

    # Reject tiny placeholder images (1x1 transparent GIFs, etc.)
    if img.width < 50 or img.height < 50:
        raise ValueError(
            f"Image too small ({img.width}x{img.height}) — likely a placeholder"
        )

    # Convert RGBA/P/etc to RGB for JPEG
    if img.mode in ("RGBA", "P", "LA"):
        background = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        background.paste(img, mask=img.split()[-1] if "A" in img.mode else None)
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    # Resize to fit within target, maintaining aspect ratio
    tw, th = target_size
    img.thumbnail((tw, th), Image.LANCZOS)

    # Center on target-sized canvas (letterbox)
    canvas = Image.new("RGB", (tw, th), (255, 255, 255))
    x = (tw - img.width) // 2
    y = (th - img.height) // 2
    canvas.paste(img, (x, y))

    # Encode
    buf = io.BytesIO()
    canvas.save(buf, format=output_format, quality=quality, optimize=True)
    return buf.getvalue()


def download_and_process(
    url: str,
    target_size: tuple[int, int] = TIKTOK_PORTRAIT,
) -> bytes:
    """Download an image URL and process it for TikTok."""
    raw = download_image(url)
    return process_image_for_tiktok(raw, target_size=target_size)


def save_temp_image(image_bytes: bytes, prefix: str = "tiktok_") -> str:
    """Save processed image bytes to a temp file. Returns the file path."""
    fd, path = tempfile.mkstemp(suffix=".jpg", prefix=prefix, dir=str(TEMP_DIR))
    with os.fdopen(fd, "wb") as f:
        f.write(image_bytes)
    return path


def prepare_images_for_post(
    image_urls: list[str],
    max_images: int = 10,
    target_size: tuple[int, int] = TIKTOK_PORTRAIT,
) -> list[str]:
    """Download, process, and save multiple images for a TikTok post.

    Returns list of temp file paths (JPEG).
    """
    paths = []
    for i, url in enumerate(image_urls[:max_images]):
        try:
            processed = download_and_process(url, target_size=target_size)
            path = save_temp_image(processed, prefix=f"tiktok_{i}_")
            paths.append(path)
            print(f"[TIKTOK] Processed image {i+1}/{min(len(image_urls), max_images)}: {path}")
        except Exception as e:
            print(f"[TIKTOK] Failed to process image {i+1} ({url[:60]}...): {e}")

    if not paths:
        raise ValueError("No images could be processed")

    return paths


# ── Slideshow Video Generation ───────────────────────────────────────────────

def create_slideshow_video(
    image_paths: list[str],
    output_path: Optional[str] = None,
    duration_per_image: float = 4.0,
    fps: int = 30,
    resolution: tuple[int, int] = TIKTOK_VERTICAL,
) -> str:
    """Create a slideshow video from images using ffmpeg.

    Each image is shown for `duration_per_image` seconds with a crossfade.
    Output is a 1080x1920 vertical MP4.

    Returns path to the output video file.
    """
    if not image_paths:
        raise ValueError("No images provided for slideshow")

    if output_path is None:
        fd, output_path = tempfile.mkstemp(suffix=".mp4", prefix="tiktok_video_", dir=str(TEMP_DIR))
        os.close(fd)

    # First, resize all images to the target video resolution
    resized_paths = []
    for i, img_path in enumerate(image_paths):
        if Image is None:
            raise RuntimeError("Pillow is required for slideshow generation")

        with open(img_path, "rb") as f:
            processed = process_image_for_tiktok(
                f.read(),
                target_size=resolution,
                quality=95,
            )
        resized_path = save_temp_image(processed, prefix=f"tiktok_slide_{i}_")
        resized_paths.append(resized_path)

    # Build ffmpeg command using concat demuxer
    concat_file = os.path.join(str(TEMP_DIR), "concat_list.txt")
    with open(concat_file, "w") as f:
        for path in resized_paths:
            # ffmpeg needs forward slashes or escaped backslashes
            safe_path = path.replace("\\", "/")
            f.write(f"file '{safe_path}'\n")
            f.write(f"duration {duration_per_image}\n")
        # Repeat last image for clean ending
        safe_path = resized_paths[-1].replace("\\", "/")
        f.write(f"file '{safe_path}'\n")

    cmd = [
        FFMPEG_BIN, "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", concat_file,
        "-vf", f"scale={resolution[0]}:{resolution[1]}:force_original_aspect_ratio=decrease,pad={resolution[0]}:{resolution[1]}:(ow-iw)/2:(oh-ih)/2:white,fps={fps}",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", "medium",
        "-crf", "23",
        "-movflags", "+faststart",
        output_path,
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {result.stderr[:500]}")
    except FileNotFoundError:
        raise RuntimeError(
            "ffmpeg not found. Install ffmpeg and add it to PATH for video generation."
        )

    # Clean up temp files
    for p in resized_paths:
        try:
            os.unlink(p)
        except Exception:
            pass
    try:
        os.unlink(concat_file)
    except Exception:
        pass

    video_size = os.path.getsize(output_path)
    print(f"[TIKTOK] Slideshow video created: {output_path} ({video_size / 1024 / 1024:.1f} MB)")
    return output_path


def cleanup_temp_files(file_paths: list[str]):
    """Clean up temporary files after posting."""
    for p in file_paths:
        try:
            if os.path.exists(p):
                os.unlink(p)
        except Exception:
            pass


# ── Niche Video Generation ──────────────────────────────────────────────────

def get_random_sound(niche: str) -> Optional[str]:
    """Pick a random MP3 from data/sounds/{niche}/. Returns path or None."""
    sound_dir = SOUNDS_DIR / niche
    if not sound_dir.exists():
        return None
    mp3s = glob.glob(str(sound_dir / "*.mp3"))
    if not mp3s:
        return None
    return random.choice(mp3s)


def download_background_image(url_or_local: str, niche: str) -> str:
    """Download a background image URL or resolve a local path.

    If url_or_local starts with http, downloads it.
    Otherwise, looks for a matching file in data/niche_backgrounds/{niche}/.
    Returns path to a JPEG file sized to 1080x1920.
    """
    if url_or_local.startswith("http"):
        raw = download_image(url_or_local)
    else:
        # Try local path relative to niche backgrounds dir
        local_path = BACKGROUNDS_DIR / niche / url_or_local
        if not local_path.exists():
            raise FileNotFoundError(f"Background not found: {local_path}")
        with open(local_path, "rb") as f:
            raw = f.read()

    # Process to 1080x1920 with black letterboxing
    processed = _process_background_for_niche(raw)
    path = save_temp_image(processed, prefix=f"niche_bg_{niche}_")
    return path


def _process_background_for_niche(image_bytes: bytes) -> bytes:
    """Resize background to 1080x1920 with black letterbox (not white)."""
    if Image is None:
        raise RuntimeError("Pillow is required: pip install Pillow")

    img = Image.open(io.BytesIO(image_bytes))

    # Convert to RGB
    if img.mode in ("RGBA", "P", "LA"):
        background = Image.new("RGB", img.size, (0, 0, 0))
        if img.mode == "P":
            img = img.convert("RGBA")
        background.paste(img, mask=img.split()[-1] if "A" in img.mode else None)
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    tw, th = TIKTOK_VERTICAL
    img.thumbnail((tw, th), Image.LANCZOS)

    # Black canvas for niche content
    canvas = Image.new("RGB", (tw, th), (0, 0, 0))
    x = (tw - img.width) // 2
    y = (th - img.height) // 2
    canvas.paste(img, (x, y))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=92, optimize=True)
    return buf.getvalue()


def _wrap_text_for_drawtext(text: str, max_chars_per_line: int = 28) -> str:
    """Word-wrap text for ffmpeg drawtext. Returns text with literal newlines."""
    words = text.split()
    lines = []
    current_line = ""
    for word in words:
        test = f"{current_line} {word}".strip() if current_line else word
        if len(test) > max_chars_per_line and current_line:
            lines.append(current_line)
            current_line = word
        else:
            current_line = test
    if current_line:
        lines.append(current_line)
    return "\n".join(lines)


def _escape_drawtext(text: str) -> str:
    """Escape special characters for ffmpeg drawtext filter."""
    # ffmpeg drawtext needs these escaped
    text = text.replace("\\", "\\\\")
    text = text.replace("'", "\\'")
    text = text.replace(":", "\\:")
    text = text.replace("%", "%%")
    return text


def create_niche_video(
    background_path: str,
    overlay_text: str,
    audio_path: Optional[str] = None,
    duration: float = 15.0,
    output_path: Optional[str] = None,
) -> str:
    """Create a niche engagement video: background image + text overlay + audio.

    Args:
        background_path: Path to background JPEG (1080x1920)
        overlay_text: Text to overlay on the image
        audio_path: Path to MP3 audio file (optional)
        duration: Video duration in seconds
        output_path: Output path (auto-generated if None)

    Returns:
        Path to the output MP4 file.
    """
    if output_path is None:
        fd, output_path = tempfile.mkstemp(suffix=".mp4", prefix="niche_video_", dir=str(TEMP_DIR))
        os.close(fd)

    # Wrap and escape text for drawtext
    wrapped = _wrap_text_for_drawtext(overlay_text, max_chars_per_line=28)
    escaped = _escape_drawtext(wrapped)

    # Build ffmpeg filter chain
    font_path = _FONT_PATH.replace("\\", "/").replace(":", "\\:")
    vf_parts = [
        f"scale=1080:1920:force_original_aspect_ratio=decrease",
        f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black",
        f"drawtext=text='{escaped}'"
        f":fontfile='{font_path}'"
        f":fontsize=56"
        f":fontcolor=white"
        f":borderw=3"
        f":bordercolor=black"
        f":x=(w-text_w)/2"
        f":y=h/5"
        f":line_spacing=12",
        f"fps=30",
    ]
    vf = ",".join(vf_parts)

    # Build command
    cmd = [FFMPEG_BIN, "-y"]

    # Input: looped image
    cmd += ["-loop", "1", "-i", background_path]

    # Input: audio (if provided)
    if audio_path and os.path.exists(audio_path):
        cmd += ["-i", audio_path]

    # Video filter
    cmd += ["-vf", vf]

    # Encoding
    cmd += [
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", "medium",
        "-crf", "23",
        "-movflags", "+faststart",
    ]

    # Audio encoding
    if audio_path and os.path.exists(audio_path):
        cmd += ["-c:a", "aac", "-b:a", "128k", "-shortest"]
    else:
        # Generate silent audio track (TikTok may require audio)
        cmd += [
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-c:a", "aac", "-b:a", "128k",
        ]

    # Duration limit
    cmd += ["-t", str(duration)]

    cmd += [output_path]

    print(f"[TIKTOK] Creating niche video: text={overlay_text[:50]}... audio={bool(audio_path)}")

    with _FFMPEG_LOCK:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                raise RuntimeError(f"ffmpeg failed: {result.stderr[:500]}")
        except FileNotFoundError:
            raise RuntimeError("ffmpeg not found. Install ffmpeg for video generation.")

    video_size = os.path.getsize(output_path)
    print(f"[TIKTOK] Niche video created: {output_path} ({video_size / 1024 / 1024:.1f} MB)")
    return output_path
