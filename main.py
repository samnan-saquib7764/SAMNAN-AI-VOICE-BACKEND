from fastapi import FastAPI, Form, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, JSONResponse, FileResponse

import edge_tts
import imageio_ffmpeg
import asyncio
import re
import uuid
import shutil
import logging
import json

from pathlib import Path

app = FastAPI(title="SAMNAN AI Voice Studio")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("SAMNAN")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"]
)

EFFECTS = {
    "normal": None,
    "mouse": "asetrate=36000,aresample=24000,atempo=0.6667",
    "chipmunk": "asetrate=43200,aresample=24000,atempo=0.6389",
    "robot": "tremolo=f=45:d=0.9",
    "monster": "asetrate=16800,aresample=24000,atempo=1.4286",
    "comedy": "asetrate=30000,aresample=24000,atempo=0.88"
}

jobs = {}

JOB_FOLDER = Path("/tmp/samnan_jobs")
JOB_FOLDER.mkdir(exist_ok=True)

video_lock = asyncio.Lock()

FFMPEG_TIMEOUT = 600
MAX_SCENES = 20


@app.get("/")
async def home():
    return {
        "status": "SAMNAN AI Voice Studio Running",
        "version": "Low Memory Optimized"
    }


# VOICE GENERATOR

@app.post("/voice")
async def create_voice(
    text: str = Form(...),
    voice: str = Form("hi-IN-MadhurNeural"),
    cartoon: str = Form("normal"),
    speed: int = Form(0),
    pitch: int = Form(0)
):
    if not text.strip():
        return JSONResponse({"error": "Text is empty"}, status_code=400)

    if cartoon not in EFFECTS:
        return JSONResponse({"error": "Invalid effect"}, status_code=400)

    if not -50 <= speed <= 100 or not -50 <= pitch <= 50:
        return JSONResponse({"error": "Invalid speed or pitch"}, status_code=400)

    try:
        communicate = edge_tts.Communicate(
            text.strip(),
            voice,
            rate=f"{speed:+d}%",
            pitch=f"{pitch:+d}Hz"
        )

        audio = bytearray()

        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio.extend(chunk["data"])

        if not audio:
            raise Exception("No audio generated")

        if cartoon == "normal":
            return Response(bytes(audio), media_type="audio/mpeg")

        process = await asyncio.create_subprocess_exec(
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-loglevel", "error",
            "-i", "pipe:0",
            "-af", EFFECTS[cartoon],
            "-f", "mp3",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        output, error = await process.communicate(bytes(audio))

        if process.returncode != 0:
            raise Exception(error.decode(errors="replace"))

        return Response(output, media_type="audio/mpeg")

    except Exception as e:
        logger.exception("Voice generation failed")
        return JSONResponse({"error": str(e)}, status_code=500)


# AUDIO DURATION

async def get_audio_duration(ffmpeg, audio_path):
    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-i", str(audio_path),
        "-f", "null",
        "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    try:
        _, error = await asyncio.wait_for(
            process.communicate(),
            timeout=60
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        raise Exception("Audio duration check timeout")

    match = re.search(
        r"Duration:\s*(\d+):(\d+):(\d+\.\d+)",
        error.decode(errors="replace")
    )

    if not match:
        raise Exception("Audio duration nahi mili")

    h, m, s = map(float, match.groups())
    duration = h * 3600 + m * 60 + s

    if duration <= 0 or duration > 300:
        raise Exception("Audio maximum 5 minutes ka hona chahiye")

    return duration


# FFMPEG WITH LIVE PROGRESS

async def run_ffmpeg(command, job, scene_number, base, span, duration):

    command = command[:-1] + [
        "-progress", "pipe:1",
        "-nostats",
        command[-1]
    ]

    logger.info(f"FFmpeg started: Scene {scene_number}")

    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    stderr_task = asyncio.create_task(process.stderr.read())

    try:
        while True:
            line = await asyncio.wait_for(
                process.stdout.readline(),
                timeout=FFMPEG_TIMEOUT
            )

            if not line:
                break

            text = line.decode(errors="replace").strip()

            if text.startswith("out_time_ms="):
                try:
                    elapsed = int(text.split("=")[1]) / 1000000
                    fraction = min(1, elapsed / max(duration, 0.1))

                    progress = min(
                        95,
                        int(base + span * fraction)
                    )

                    job.update({
                        "progress": progress,
                        "message": f"Scene {scene_number} तैयार हो रहा है..."
                    })

                except ValueError:
                    pass

        await asyncio.wait_for(
            process.wait(),
            timeout=FFMPEG_TIMEOUT
        )

        error = await stderr_task

    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        stderr_task.cancel()
        raise Exception(f"Scene {scene_number}: FFmpeg timeout")

    if process.returncode != 0:
        error_text = error.decode(errors="replace")
        logger.error(error_text)
        raise Exception(error_text[-1200:] or "FFmpeg failed")

    logger.info(f"FFmpeg completed: Scene {scene_number}")


# VIDEO PROCESSING

async def process_scene_job(job_id, folder, count, aspect):

    job = jobs[job_id]

    try:
        async with video_lock:

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

            width, height = (
                (480, 854) if aspect == "9:16"
                else (854, 480)
            )

            segments = []

            for i in range(count):

                image_path = folder / f"image_{i}.jpg"
                audio_path = folder / f"audio_{i}.mp3"
                output_path = folder / f"segment_{i}.mp4"

                duration = await get_audio_duration(
                    ffmpeg,
                    audio_path
                )

                base = (i / count) * 90
                span = 90 / count

                job.update({
                    "progress": int(base),
                    "message": f"Scene {i+1}/{count} शुरू हो रहा है..."
                })

                command = [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel", "error",

                    "-loop", "1",
                    "-framerate", "10",
                    "-i", str(image_path),

                    "-i", str(audio_path),

                    "-vf",
                    (
                        f"scale={width}:{height}:"
                        "force_original_aspect_ratio=decrease,"
                        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
                        "setsar=1,fps=10"
                    ),

                    "-map", "0:v:0",
                    "-map", "1:a:0",

                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-threads", "1",
                    "-crf", "32",
                    "-pix_fmt", "yuv420p",

                    "-c:a", "aac",
                    "-b:a", "64k",

                    "-t", str(duration),
                    "-shortest",
                    "-movflags", "+faststart",

                    str(output_path)
                ]

                await run_ffmpeg(
                    command,
                    job,
                    i + 1,
                    base,
                    span,
                    duration
                )

                segments.append(output_path)

            job.update({
                "progress": 92,
                "message": "Final video join हो रहा है..."
            })

            concat_file = folder / "concat.txt"

            concat_file.write_text(
                "".join(
                    f"file '{segment.name}'\n"
                    for segment in segments
                )
            )

            final_video = folder / "final.mp4"

            command = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_file),
                "-c", "copy",
                "-movflags", "+faststart",
                str(final_video)
            ]

            await run_ffmpeg(
                command,
                job,
                "Final",
                92,
                7,
                1
            )

            if not final_video.exists() or final_video.stat().st_size == 0:
                raise Exception("Final video file nahi bani")

            job.update({
                "status": "completed",
                "progress": 100,
                "message": "Video ready!",
                "video_path": str(final_video)
            })

            logger.info(f"Job completed: {job_id}")

    except Exception as e:
        logger.exception(f"Video job failed: {job_id}")

        job.update({
            "status": "failed",
            "message": str(e),
            "progress": 0
        })


# CREATE SCENE VIDEO

@app.post("/video-scenes")
async def create_scene_video(
    photos: list[UploadFile] = File(...),
    audios: list[UploadFile] = File(...),
    aspect: str = Form("9:16")
):

    if not photos or len(photos) > MAX_SCENES:
        return JSONResponse(
            {"error": "1 se 20 scenes upload karo"},
            status_code=400
        )

    if len(photos) != len(audios):
        return JSONResponse(
            {"error": "Photo aur audio ki sankhya barabar honi chahiye"},
            status_code=400
        )

    if aspect not in ["9:16", "16:9"]:
        return JSONResponse(
            {"error": "Invalid video size"},
            status_code=400
        )

    if video_lock.locked():
        return JSONResponse(
            {"error": "Ek video pehle se process ho raha hai"},
            status_code=429
        )

    job_id = str(uuid.uuid4())
    folder = JOB_FOLDER / job_id
    folder.mkdir(parents=True, exist_ok=True)

    try:
        for i, (photo, audio) in enumerate(zip(photos, audios)):

            photo_path = folder / f"image_{i}.jpg"
            audio_path = folder / f"audio_{i}.mp3"

            photo_size = 0

            with photo_path.open("wb") as f:
                while True:
                    chunk = await photo.read(1024 * 1024)
                    if not chunk:
                        break

                    photo_size += len(chunk)

                    if photo_size > 10 * 1024 * 1024:
                        raise Exception("Photo 10 MB se kam honi chahiye")

                    f.write(chunk)

            audio_size = 0

            with audio_path.open("wb") as f:
                while True:
                    chunk = await audio.read(1024 * 1024)
                    if not chunk:
                        break

                    audio_size += len(chunk)

                    if audio_size > 30 * 1024 * 1024:
                        raise Exception("Audio 30 MB se kam honi chahiye")

                    f.write(chunk)

            if photo_size == 0 or audio_size == 0:
                raise Exception("Photo ya audio empty hai")

        jobs[job_id] = {
            "status": "processing",
            "progress": 0,
            "message": "Video processing shuru ho rahi hai..."
        }

        asyncio.create_task(
            process_scene_job(
                job_id,
                folder,
                len(photos),
                aspect
            )
        )

        return {"job_id": job_id}

    except Exception as e:
        shutil.rmtree(folder, ignore_errors=True)
        logger.exception("Upload failed")

        return JSONResponse(
            {"error": str(e)},
            status_code=400
        )

    finally:
        for photo in photos:
            await photo.close()

        for audio in audios:
            await audio.close()


# PROGRESS

@app.get("/video-progress/{job_id}")
async def video_progress(job_id: str):

    job = jobs.get(job_id)

    if not job:
        return JSONResponse(
            {"error": "Job not found"},
            status_code=404
        )

    return {
        "status": job["status"],
        "progress": job["progress"],
        "message": job["message"]
    }


# RESULT

@app.get("/video-result/{job_id}")
async def video_result(job_id: str):

    job = jobs.get(job_id)

    if not job:
        return JSONResponse(
            {"error": "Job not found"},
            status_code=404
        )

    if job["status"] != "completed":
        return JSONResponse(
            {"error": "Video abhi ready nahi hai"},
            status_code=400
        )

    video_path = Path(job["video_path"])

    if not video_path.exists():
        return JSONResponse(
            {"error": "Video file nahi mili"},
            status_code=404
        )

    return FileResponse(
        str(video_path),
        media_type="video/mp4",
        filename="samnan-video.mp4"
    )
