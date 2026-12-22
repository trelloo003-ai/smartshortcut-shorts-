import argparse
import asyncio
import json
import os
import subprocess
import textwrap
from pathlib import Path

import edge_tts
from google import genai
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from PIL import Image, ImageDraw, ImageFont

WORK_DIR = Path("output")
WORK_DIR.mkdir(exist_ok=True)


def generate_script(topic: str | None = None) -> dict:
    api_key = os.environ["GEMINI_API_KEY"]
    client = genai.Client(api_key=api_key)

    prompt = (
        f"Write a punchy 30-to-40-second YouTube Short script"
        f"{' about ' + topic if topic else ' about an interesting anime recommendation or surprising fact'}.\n"
        "Return ONLY valid JSON with these exact keys:\n"
        '{"title": "Short catchy title under 60 chars #shorts", '
        '"description": "2-sentence description with 3 hashtags", '
        '"tags": ["shorts", "tag2", "tag3"], '
        '"narration": "Natural spoken script around 75-95 words, no emojis or stage directions", '
        '"on_screen_lines": ["Line 1", "Line 2", "Line 3", "Line 4"]}'
    )

    resp = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config={"response_mime_type": "application/json"},
    )
    return json.loads(resp.text)


async def generate_voice(text: str, out_path: Path, voice: str = "en-US-AndrewNeural") -> None:
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(str(out_path))


def get_audio_duration(audio_path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(audio_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(result.stdout.strip())


def create_slide(text: str, index: int, out_path: Path) -> None:
    width, height = 1080, 1920
    palettes = [
        ((18, 22, 46), (255, 196, 61)),
        ((24, 16, 38), (94, 234, 212)),
        ((16, 32, 34), (251, 146, 60)),
        ((32, 18, 28), (196, 181, 253)),
    ]
    bg, accent = palettes[index % len(palettes)]

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    # Top accent bar
    draw.rectangle([90, 220, width - 90, 236], fill=accent)

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 72)
    except OSError:
        font = ImageFont.load_default()

    wrapped = textwrap.fill(text, width=18)
    bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=22, align="center")
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (width - tw) // 2
    y = (height - th) // 2
    draw.multiline_text((x, y), wrapped, font=font, fill=(255, 255, 255), spacing=22, align="center")

    img.save(out_path)


def build_video(slides: list[Path], audio_path: Path, output_path: Path) -> None:
    duration = get_audio_duration(audio_path)
    per_slide = max(duration / len(slides), 2.0)

    concat_file = WORK_DIR / "slides.txt"
    with concat_file.open("w") as f:
        for slide in slides:
            f.write(f"file '{slide.resolve()}'\n")
            f.write(f"duration {per_slide:.2f}\n")
        f.write(f"file '{slides[-1].resolve()}'\n")

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-i",
            str(audio_path),
            "-vf",
            "fps=30,format=yuv420p",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-shortest",
            str(output_path),
        ],
        check=True,
    )


def upload_to_youtube(video_path: Path, meta: dict, privacy: str = "private") -> str:
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN")
    client_id = os.environ.get("YOUTUBE_CLIENT_ID")
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET")

    if not refresh_token:
        raise RuntimeError(
            "YOUTUBE_REFRESH_TOKEN secret is missing. Add it in repo Settings -> Secrets -> Actions to enable uploads."
        )

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    creds.refresh(Request())

    youtube = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {
            "title": meta["title"][:100],
            "description": meta["description"],
            "tags": meta.get("tags", ["shorts"]),
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(video_path), chunksize=-1, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = request.execute()
    return response["id"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--topic", default=None)
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--privacy", default="private")
    args = parser.parse_args()

    print("1. Generating script with Gemini...")
    meta = generate_script(args.topic)
    print("Title:", meta["title"])

    audio_path = WORK_DIR / "voice.mp3"
    print("2. Generating voiceover...")
    asyncio.run(generate_voice(meta["narration"], audio_path))

    lines = meta.get("on_screen_lines") or [meta["title"]]
    slides = []
    for i, line in enumerate(lines):
        p = WORK_DIR / f"slide_{i}.png"
        create_slide(line, i, p)
        slides.append(p)

    video_path = WORK_DIR / "short.mp4"
    print("3. Rendering vertical MP4...")
    build_video(slides, audio_path, video_path)
    print(f"Video saved to {video_path}")

    if args.upload:
        print("4. Uploading to YouTube...")
        video_id = upload_to_youtube(video_path, meta, args.privacy)
        print(f"Uploaded! https://youtube.com/shorts/{video_id}")


if __name__ == "__main__":
    main()
