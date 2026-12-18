import os
import subprocess
import uuid
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

# Inisialisasi aplikasi FastAPI
app = FastAPI(title="CuteClip AI SaaS API", version="1.0.0")

# Izinkan website frontend (index.html / Netlify / Vercel) mengakses API ini
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Direktori penyimpanan sementara hasil klip video
OUTPUT_ROOT = "storage/cuteclips"
os.makedirs(OUTPUT_ROOT, exist_ok=True)

# Penyimpanan status job & jadwal upload di memori (MVP)
# Untuk produksi skala besar, ganti dengan PostgreSQL / Supabase + Redis
JOBS_DB = {}
SCHEDULED_POSTS_DB = []


# --- Model Data Request ---
class GenerateRequest(BaseModel):
    youtube_url: str
    clip_count: int = 3
    clip_duration: int = 30
    add_subtitles: bool = True
    aspect_ratio: str = "9:16"  # 9:16, 1:1, atau 16:9
    sub_color: str = "Kuning"
    sub_size: int = 18
    resolution: str = "720p"  # 720p (Free) atau 1080p (PRO)
    is_pro: bool = False


class SchedulePostRequest(BaseModel):
    job_id: str
    clip_filename: str
    caption: str
    platforms: List[str]  # ["youtube", "tiktok", "facebook", "instagram"]
    # Format waktu ISO / YYYY-MM-DDTHH:MM (contoh: "2026-12-18T09:23")
    scheduled_at_wib: str
    user_email: str


class PayPalWebhookRequest(BaseModel):
    event_type: str
    user_email: str
    subscription_id: str


# --- Fungsi Utilitas Pemrosesan Video (Tanpa Watermark) ---
def download_youtube_video(url: str, output_path: str):
    """Mengunduh video YouTube dengan strategi fallback berlapis."""
    if os.path.exists(output_path):
        os.remove(output_path)

    strategies = [
        ["yt-dlp", "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]/best", "--merge-output-format", "mp4", "-o", output_path, url],
        ["yt-dlp", "--extractor-args", "youtube:player_client=tv,web", "-f", "best[ext=mp4]/best", "--merge-output-format", "mp4", "-o", output_path, url],
        ["yt-dlp", "--extractor-args", "youtube:player_client=ios,mweb", "-f", "best[ext=mp4]/best", "--merge-output-format", "mp4", "-o", output_path, url],
        ["yt-dlp", "-f", "best", "-o", output_path, url],
    ]

    last_error = ""
    for cmd in strategies:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
            return output_path
        last_error = result.stderr.strip() or result.stdout.strip()

    raise RuntimeError(f"Gagal mengunduh video YouTube: {last_error}")


def get_video_duration(input_file: str) -> float:
    """Mendapatkan durasi total video dalam detik menggunakan ffprobe."""
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", input_file
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


def format_srt_timestamp(seconds: float) -> str:
    """Mengubah detik menjadi format waktu SRT (HH:MM:SS,mmm)."""
    millis = int((seconds - int(seconds)) * 1000)
    seconds = int(seconds)
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def process_clip_job(job_id: str, req: GenerateRequest):
    """Worker background yang memotong video tanpa watermark & memperbarui progress job."""
    job_dir = os.path.join(OUTPUT_ROOT, job_id)
    os.makedirs(job_dir, exist_ok=True)
    source_path = os.path.join(job_dir, "source_video.mp4")

    try:
        JOBS_DB[job_id]["status"] = "downloading"
        JOBS_DB[job_id]["message"] = "Mengunduh video dari YouTube..."
        download_youtube_video(req.youtube_url.strip(), source_path)

        JOBS_DB[job_id]["status"] = "processing"
        JOBS_DB[job_id]["message"] = "Memotong video & menyiapkan subtitle AI..."

        total_duration = get_video_duration(source_path)
        clip_duration = req.clip_duration
        if total_duration <= clip_duration:
            clip_duration = max(5, int(total_duration))
            step = 0.0
        else:
            max_start = total_duration - clip_duration
            step = max_start / max(1, req.clip_count - 1) if req.clip_count > 1 else 0.0

        # Resolusi: 1080p hanya untuk PRO, 720p untuk Free (SEMUA BEBAS WATERMARK)
        use_1080p = req.is_pro and req.resolution == "1080p"
        if req.aspect_ratio.startswith("1:1"):
            vf_filter = f"crop='min(iw,ih)':'min(iw,ih)',scale={'1080:1080' if use_1080p else '720:720'}"
        elif req.aspect_ratio.startswith("16:9"):
            vf_filter = f"crop='min(iw,ih*16/9)':'min(ih,iw*9/16)',scale={'1920:1080' if use_1080p else '1280:720'}"
        else:
            vf_filter = f"crop='min(iw,ih*9/16)':'ih',scale={'1080:1920' if use_1080p else '720:1280'}"

        color_map = {
            "Putih": "&H00FFFFFF",
            "Kuning": "&H0000FFFF",
            "Cyan": "&H00FFFF00",
            "Pink": "&H00B469FF",
        }
        primary_colour = color_map.get(req.sub_color, "&H00FFFFFF")

        whisper_model = None
        if req.add_subtitles:
            import whisper
            whisper_model = whisper.load_model("tiny")

        clips_info = []
        for i in range(req.clip_count):
            start_time = i * step
            filename = f"cuteclip_{i+1}.mp4"
            raw_path = os.path.join(job_dir, f"raw_{i+1}.mp4")
            out_path = os.path.join(job_dir, filename)
            srt_path = os.path.join(job_dir, f"clip_{i+1}.srt")

            cmd = [
                "ffmpeg", "-y", "-ss", str(start_time), "-i", source_path,
                "-t", str(clip_duration), "-vf", vf_filter,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "aac", "-b:a", "128k", raw_path
            ]
            subprocess.run(cmd, check=True)

            subtitle_applied = False
            if req.add_subtitles and whisper_model is not None:
                try:
                    result = whisper_model.transcribe(raw_path, fp16=False)
                    segments = result.get("segments", [])
                    if segments:
                        with open(srt_path, "w", encoding="utf-8") as f:
                            for idx, seg in enumerate(segments, start=1):
                                f.write(f"{idx}\n{format_srt_timestamp(seg['start'])} --> {format_srt_timestamp(seg['end'])}\n{seg['text'].strip()}\n\n")

                        sub_style = (
                            f"Fontsize={int(req.sub_size)},PrimaryColour={primary_colour},"
                            f"OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=40"
                        )
                        sub_cmd = [
                            "ffmpeg", "-y", "-i", raw_path,
                            "-vf", f"subtitles={srt_path}:force_style='{sub_style}'",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                            "-c:a", "copy", out_path
                        ]
                        subprocess.run(sub_cmd, check=True)
                        subtitle_applied = True
                except Exception:
                    pass

            if not subtitle_applied:
                os.replace(raw_path, out_path)
            elif os.path.exists(raw_path):
                os.remove(raw_path)

            clips_info.append({
                "id": i + 1,
                "filename": filename,
                "download_url": f"/api/files/{job_id}/{filename}",
                "watermark": False
            })
            JOBS_DB[job_id]["progress"] = int(((i + 1) / req.clip_count) * 100)

        JOBS_DB[job_id]["status"] = "completed"
        JOBS_DB[job_id]["message"] = f"Selesai! {len(clips_info)} klip bebas watermark siap digunakan."
        JOBS_DB[job_id]["clips"] = clips_info
    except Exception as err:
        JOBS_DB[job_id]["status"] = "failed"
        JOBS_DB[job_id]["message"] = str(err)


# --- Endpoint API ---
@app.get("/")
def health_check():
    return {"status": "online", "service": "CuteClip AI API", "watermark": False}


@app.post("/api/generate")
def create_generate_job(req: GenerateRequest, background_tasks: BackgroundTasks):
    """Memasukkan permintaan pembuatan klip ke antrean background."""
    if not req.youtube_url.strip():
        raise HTTPException(status_code=400, detail="Link YouTube tidak boleh kosong.")

    job_id = str(uuid.uuid4())[:8]
    JOBS_DB[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "Dalam antrean...",
        "clips": [],
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    background_tasks.add_task(process_clip_job, job_id, req)
    return JOBS_DB[job_id]


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str):
    """Mengecek progress pembuatan klip (digunakan untuk progress bar di web)."""
    job = JOBS_DB.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
    return job


@app.get("/api/files/{job_id}/{filename}")
def download_clip_file(job_id: str, filename: str):
    """Mengunduh atau memutar hasil video .mp4 bebas watermark."""
    file_path = os.path.join(OUTPUT_ROOT, job_id, filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="File video tidak ditemukan.")
    return FileResponse(file_path, media_type="video/mp4", filename=filename)


@app.post("/api/paypal/webhook")
def handle_paypal_webhook(payload: PayPalWebhookRequest):
    """
    Menerima konfirmasi pembayaran dari PayPal Subscriptions API.
    Di produksi, wajib verifikasi signature header PayPal dan update status user di Supabase.
    """
    if payload.event_type == "BILLING.SUBSCRIPTION.ACTIVATED":
        return {
            "status": "success",
            "user_email": payload.user_email,
            "plan": "PRO",
            "features_unlocked": ["1080p", "no_ads", "auto_upload", "scheduler"]
        }
    return {"status": "ignored", "event": payload.event_type}


@app.post("/api/schedule")
def schedule_multi_platform_post(req: SchedulePostRequest):
    """
    Menjadwalkan Auto-Upload klip ke YouTube, TikTok, Facebook Pro/Page, dan Instagram.
    Contoh scheduled_at_wib: "2026-12-18T09:23"
    """
    post_id = str(uuid.uuid4())[:8]
    entry = {
        "post_id": post_id,
        "job_id": req.job_id,
        "clip_filename": req.clip_filename,
        "caption": req.caption,
        "platforms": req.platforms,
        "scheduled_at_wib": req.scheduled_at_wib,
        "status": "PENDING",
        "user_email": req.user_email
    }
    SCHEDULED_POSTS_DB.append(entry)
    return {
        "message": f"Jadwal auto-upload berhasil disimpan untuk {req.scheduled_at_wib} WIB!",
        "schedule": entry
    }


@app.get("/api/schedule")
def list_scheduled_posts(user_email: Optional[str] = None):
    """Melihat daftar antrean jadwal upload otomatis pengguna."""
    if user_email:
        return [p for p in SCHEDULED_POSTS_DB if p["user_email"] == user_email]
    return SCHEDULED_POSTS_DB