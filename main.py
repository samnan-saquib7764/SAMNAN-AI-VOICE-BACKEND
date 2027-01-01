from fastapi import FastAPI, Form, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, JSONResponse, FileResponse
from starlette.background import BackgroundTask

import edge_tts
import imageio_ffmpeg
import asyncio
import tempfile
import re
import uuid
import shutil
import time

from pathlib import Path


app = FastAPI(title="SAMNAN AI Voice Studio")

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

video_semaphore = asyncio.Semaphore(1)

JOB_FOLDER = Path(tempfile.gettempdir()) / "samnan_jobs"
JOB_FOLDER.mkdir(exist_ok=True)

FFMPEG_TIMEOUT = 600


@app.get("/")
async def home():
    return {
        "status": "SAMNAN AI Voice Studio Running"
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
        return JSONResponse(
            {"error": "Text is empty"},
            status_code=400
        )

    if cartoon not in EFFECTS:
        return JSONResponse(
            {"error": "Invalid effect"},
            status_code=400
        )

    if not -50 <= speed <= 100 or not -50 <= pitch <= 50:
        return JSONResponse(
            {"error": "Invalid speed or pitch"},
            status_code=400
        )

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

        audio = bytes(audio)

        if cartoon == "normal":
            return Response(
                audio,
                media_type="audio/mpeg"
            )

        process = await asyncio.create_subprocess_exec(
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-loglevel", "error",
            "-i", "pipe:0",
            "-af", EFFECTS[cartoon],
            "-f", "mp3", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        output, error = await process.communicate(audio)

        if process.returncode != 0:
            raise Exception(
                error.decode(errors="replace")
            )

        return Response(
            output,
            media_type="audio/mpeg"
        )

    except Exception as e:

        return JSONResponse(
            {"error": str(e)},
            status_code=500
        )


# AUDIO DURATION

async def get_duration(ffmpeg, audio_path):

    process = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-i", str(audio_path),
        "-f", "null", "-",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    _, error = await asyncio.wait_for(
        process.communicate(),
        timeout=30
    )

    match = re.search(
        r"Duration: (\d+):(\d+):(\d+\.\d+)",
        error.decode(errors="replace")
    )

    if not match:
        raise Exception("Audio duration nahi mili")

    h, m, s = map(float, match.groups())

    duration = h * 3600 + m * 60 + s

    if duration <= 0 or duration > 300:
        raise Exception(
            "Audio maximum 5 minute ka hona chahiye"
        )

    return duration


# FFMPEG WITH LIVE PROGRESS

async def run_ffmpeg(command, job_id, start, end, duration):

    command = command[:-1] + [
        "-progress", "pipe:1",
        "-nostats",
        command[-1]
    ]

    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )

    stderr_task = asyncio.create_task(
        process.stderr.read()
    )

    try:

        while True:

            line = await asyncio.wait_for(
                process.stdout.readline(),
                timeout=FFMPEG_TIMEOUT
            )

            if not line:
                break

            text_line = line.decode(
                errors="replace"
            ).strip()

            if text_line.startswith("out_time_ms="):

                try:

                    microseconds = int(
                        text_line.split("=")[1]
                    )

                    seconds = microseconds / 1000000

                    percent = min(
                        100,
                        seconds / duration * 100
                    )

                    progress = int(
                        start +
                        (end - start) * percent / 100
                    )

                    jobs[job_id].update({
                        "progress": progress,
                        "message": "Video ban raha hai..."
                    })

                except (ValueError, ZeroDivisionError):
                    pass

            if text_line == "progress=end":
                break

        await asyncio.wait_for(
            process.wait(),
            timeout=30
        )

        error = await stderr_task

        if process.returncode != 0:

            raise Exception(
                error.decode(errors="replace")
            )

    except asyncio.TimeoutError:

        process.kill()

        await process.wait()

        raise Exception(
            "FFmpeg timeout: Video processing 3 minute se zyada atak gayi."
        )

    except Exception:

        if process.returncode is None:
            process.kill()
            await process.wait()

        raise


# OLD VIDEO GENERATOR

@app.post("/video")
async def create_video(
    photos: list[UploadFile] = File(...),
    audio: UploadFile = File(...),
    aspect: str = Form("9:16")
):

    if not photos or len(photos) > 20:
        return JSONResponse(
            {"error": "1 se 20 photos upload karo"},
            status_code=400
        )

    if aspect not in ["9:16", "16:9"]:
        return JSONResponse(
            {"error": "Invalid video size"},
            status_code=400
        )

    folder = Path(
        tempfile.mkdtemp(prefix="samnan-old-")
    )

    try:

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

        audio_path = folder / "voice.mp3"
        output_path = folder / "video.mp4"

        audio_data = await audio.read()

        if not audio_data or len(audio_data) > 30 * 1024 * 1024:
            raise Exception("Audio 30 MB se kam honi chahiye")

        audio_path.write_bytes(audio_data)

        image_paths = []

        for i, photo in enumerate(photos):

            data = await photo.read()

            if not data or len(data) > 10 * 1024 * 1024:
                raise Exception("Photo 10 MB se kam honi chahiye")

            path = folder / f"photo{i}.jpg"

            path.write_bytes(data)

            image_paths.append(path)

        duration = await get_duration(
            ffmpeg,
            audio_path
        )

        width, height = (
            (480, 854) if aspect == "9:16"
            else (854, 480)
        )

        per_photo = duration / len(image_paths)

        command = [
            ffmpeg,
            "-y",
            "-loglevel", "error"
        ]

        for path in image_paths:

            command += [
                "-loop", "1",
                "-framerate", "20",
                "-t", str(per_photo),
                "-i", str(path)
            ]

        command += ["-i", str(audio_path)]

        filters = []

        for i in range(len(image_paths)):

            filters.append(
                f"[{i}:v]"
                f"scale={width}:{height}:"
                "force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
                "setsar=1,fps=20"
                f"[v{i}]"
            )

        streams = "".join(
            f"[v{i}]" for i in range(len(image_paths))
        )

        filters.append(
            streams +
            f"concat=n={len(image_paths)}:v=1:a=0[out]"
        )

        command += [
            "-filter_complex", ";".join(filters),
            "-map", "[out]",
            "-map", f"{len(image_paths)}:a:0",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-threads", "1",
            "-crf", "28",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "96k",
            "-t", str(duration),
            "-movflags", "+faststart",
            str(output_path)
        ]

        async with video_semaphore:

            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            _, error = await asyncio.wait_for(
                process.communicate(),
                timeout=FFMPEG_TIMEOUT
            )

        if process.returncode != 0:
            raise Exception(
                error.decode(errors="replace")
            )

        return FileResponse(
            str(output_path),
            media_type="video/mp4",
            filename="samnan-video.mp4",
            background=BackgroundTask(
                shutil.rmtree,
                folder,
                ignore_errors=True
            )
        )

    except Exception as e:

        shutil.rmtree(
            folder,
            ignore_errors=True
        )

        return JSONResponse(
            {"error": str(e)},
            status_code=500
        )


# SAVE UPLOAD DIRECTLY TO DISK

async def save_upload(upload, path, max_size):

    size = 0

    with open(path, "wb") as file:

        while True:

            chunk = await upload.read(
                1024 * 1024
            )

            if not chunk:
                break

            size += len(chunk)

            if size > max_size:
                raise Exception(
                    "Upload file size limit cross ho gayi"
                )

            file.write(chunk)

    if size == 0:
        raise Exception("Empty file uploaded")


# SCENE VIDEO PROCESSOR

async def process_scene_job(
    job_id,
    folder,
    photo_paths,
    audio_paths,
    aspect
):

    try:

        async with video_semaphore:

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

            width, height = (
                (480, 854) if aspect == "9:16"
                else (854, 480)
            )

            segments = []

            total = len(photo_paths)

            for i, (image_path, audio_path) in enumerate(
                zip(photo_paths, audio_paths)
            ):

                start = int((i / total) * 90)
                end = int(((i + 1) / total) * 90)

                jobs[job_id].update({
                    "progress": start,
                    "message": f"Scene {i+1}/{total} तैयार हो रहा है"
                })

                output_path = folder / f"segment_{i}.mp4"

                duration = await get_duration(
                    ffmpeg,
                    audio_path
                )

                command = [
                    ffmpeg,
                    "-y",
                    "-loglevel", "error",
                    "-loop", "1",
                    "-framerate", "20",
                    "-i", str(image_path),
                    "-i", str(audio_path),
                    "-vf",
                    (
                        f"scale={width}:{height}:"
                        "force_original_aspect_ratio=decrease,"
                        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
                        "setsar=1,fps=20"
                    ),
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-threads", "1",
                    "-crf", "28",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "96k",
                    "-t", str(duration),
                    "-shortest",
                    str(output_path)
                ]

                await run_ffmpeg(
                    command,
                    job_id,
                    start,
                    end,
                    duration
                )

                segments.append(output_path)

            jobs[job_id].update({
                "progress": 92,
                "message": "Final video join ho raha hai..."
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
                job_id,
                92,
                99,
                1
            )

            jobs[job_id].update({
                "progress": 100,
                "message": "Video ready!",
                "status": "completed",
                "video_path": str(final_video)
            })

    except Exception as e:

        jobs[job_id].update({
            "status": "failed",
            "message": str(e)
        })


# CREATE SCENE VIDEO

@app.post("/video-scenes")
async def create_scene_video(
    photos: list[UploadFile] = File(...),
    audios: list[UploadFile] = File(...),
    aspect: str = Form("9:16")
):

    if not photos or len(photos) > 20:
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

    job_id = str(uuid.uuid4())

    folder = JOB_FOLDER / job_id

    try:

        folder.mkdir(parents=True)

        photo_paths = []
        audio_paths = []

        for i, (photo, audio) in enumerate(
            zip(photos, audios)
        ):

            image_path = folder / f"image_{i}.jpg"
            audio_path = folder / f"audio_{i}.mp3"

            await save_upload(
                photo,
                image_path,
                10 * 1024 * 1024
            )

            await save_upload(
                audio,
                audio_path,
                30 * 1024 * 1024
            )

            photo_paths.append(image_path)
            audio_paths.append(audio_path)

            await photo.close()
            await audio.close()

        jobs[job_id] = {
            "status": "processing",
            "progress": 0,
            "message": "Video processing shuru ho rahi hai...",
            "video_path": None
        }

        asyncio.create_task(
            process_scene_job(
                job_id,
                folder,
                photo_paths,
                audio_paths,
                aspect
            )
        )

        return {
            "job_id": job_id
        }

    except Exception as e:

        shutil.rmtree(
            folder,
            ignore_errors=True
        )

        return JSONResponse(
            {"error": str(e)},
            status_code=400
        )


# VIDEO PROGRESS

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


# VIDEO DOWNLOAD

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

    video_path = job.get("video_path")

    if not video_path or not Path(video_path).exists():

        return JSONResponse(
            {"error": "Video file nahi mili"},
            status_code=404
        )

    folder = Path(video_path).parent

    return FileResponse(
        video_path,
        media_type="video/mp4",
        filename="samnan-video.mp4",
        background=BackgroundTask(
            shutil.rmtree,
            folder,
            ignore_errors=True
        )
    )
