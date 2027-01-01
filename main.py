from fastapi import FastAPI, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, JSONResponse
import edge_tts
import imageio_ffmpeg
import asyncio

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

@app.get("/")
async def home():
    return {"status": "SAMNAN AI Voice Studio Running"}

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

        audio = b""

        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio += chunk["data"]

        if not audio:
            raise Exception("No audio generated")

        if cartoon == "normal":
            return Response(audio, media_type="audio/mpeg")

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
            raise Exception(error.decode(errors="replace"))

        return Response(output, media_type="audio/mpeg")

    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
from fastapi import UploadFile, File
from pathlib import Path
import tempfile
import re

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

    try:
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            audio_path = folder / "voice.mp3"
            output_path = folder / "video.mp4"

            audio_data = await audio.read()

            if not audio_data or len(audio_data) > 30 * 1024 * 1024:
                raise Exception("Audio 30 MB se kam hona chahiye")

            audio_path.write_bytes(audio_data)

            image_paths = []

            for i, photo in enumerate(photos):
                data = await photo.read()

                if not data or len(data) > 10 * 1024 * 1024:
                    raise Exception("Har photo 10 MB se kam honi chahiye")

                path = folder / f"photo{i}.jpg"
                path.write_bytes(data)
                image_paths.append(path)

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

            # Voice ki total duration pata karna
            process = await asyncio.create_subprocess_exec(
                ffmpeg, "-i", str(audio_path),
                "-f", "null", "-",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            _, error = await process.communicate()
            info = error.decode(errors="replace")

            match = re.search(
                r"Duration: (\d+):(\d+):(\d+\.\d+)",
                info
            )

            if not match:
                raise Exception("Audio duration nahi mili")

            hours, minutes, seconds = map(float, match.groups())
            duration = hours * 3600 + minutes * 60 + seconds

            if duration > 300:
                raise Exception("Maximum video 5 minute ka bana sakte ho")

            width, height = (
                (720, 1280) if aspect == "9:16"
                else (1280, 720)
            )

            per_photo = duration / len(image_paths)

            command = [ffmpeg, "-y", "-loglevel", "error"]

            for path in image_paths:
                command += [
                    "-loop", "1",
                    "-framerate", "25",
                    "-t", str(per_photo),
                    "-i", str(path)
                ]

            command += ["-i", str(audio_path)]

            filters = []

            for i in range(len(image_paths)):
                filters.append(
                    f"[{i}:v]"
                    f"scale={width}:{height}:"
                    f"force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
                    f"setsar=1,fps=25[v{i}]"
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
                "-preset", "veryfast",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac",
                "-t", str(duration),
                "-movflags", "+faststart",
                str(output_path)
            ]

            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            _, error = await process.communicate()

            if process.returncode != 0:
                raise Exception(error.decode(errors="replace"))

            return Response(
                output_path.read_bytes(),
                media_type="video/mp4"
            )

    except Exception as e:
        return JSONResponse(
            {"error": str(e)},
            status_code=500
        )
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
            {"error": "Har scene ke liye ek photo aur ek audio zaroori hai"},
            status_code=400
        )

    if aspect not in ["9:16", "16:9"]:
        return JSONResponse(
            {"error": "Invalid video size"},
            status_code=400
        )

    try:
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

            width, height = (
                (720, 1280) if aspect == "9:16"
                else (1280, 720)
            )

            segments = []

            for i, (photo, audio) in enumerate(zip(photos, audios)):

                image_data = await photo.read()
                audio_data = await audio.read()

                if not image_data or len(image_data) > 10 * 1024 * 1024:
                    raise Exception(f"Scene {i+1}: Photo 10 MB se kam honi chahiye")

                if not audio_data or len(audio_data) > 30 * 1024 * 1024:
                    raise Exception(f"Scene {i+1}: Audio 30 MB se kam honi chahiye")

                image_path = folder / f"image_{i}.jpg"
                audio_path = folder / f"audio_{i}.mp3"
                output_path = folder / f"segment_{i}.mp4"

                image_path.write_bytes(image_data)
                audio_path.write_bytes(audio_data)

                # Audio duration
                process = await asyncio.create_subprocess_exec(
                    ffmpeg,
                    "-i", str(audio_path),
                    "-f", "null", "-",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )

                _, error = await process.communicate()

                match = re.search(
                    r"Duration: (\d+):(\d+):(\d+\.\d+)",
                    error.decode(errors="replace")
                )

                if not match:
                    raise Exception(f"Scene {i+1}: Audio duration nahi mili")

                h, m, s = map(float, match.groups())
                duration = h * 3600 + m * 60 + s

                if duration <= 0:
                    raise Exception(f"Scene {i+1}: Invalid audio duration")

                if duration > 300:
                    raise Exception("Ek scene 5 minute se lamba nahi ho sakta")

                # Photo ko uski audio ke saath video banana
                command = [
                    ffmpeg,
                    "-y",
                    "-loglevel", "error",
                    "-loop", "1",
                    "-framerate", "25",
                    "-i", str(image_path),
                    "-i", str(audio_path),
                    "-vf",
                    (
                        f"scale={width}:{height}:"
                        "force_original_aspect_ratio=decrease,"
                        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,"
                        "setsar=1,fps=25"
                    ),
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "128k",
                    "-t", str(duration),
                    "-shortest",
                    "-movflags", "+faststart",
                    str(output_path)
                ]

                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )

                _, error = await process.communicate()

                if process.returncode != 0:
                    raise Exception(
                        f"Scene {i+1} video error: "
                        + error.decode(errors="replace")
                    )

                segments.append(output_path)

            # Total video duration check
            concat_file = folder / "concat.txt"

            concat_file.write_text(
                "".join(
                    f"file '{segment.name}'\n"
                    for segment in segments
                )
            )

            final_video = folder / "final_video.mp4"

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

            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            _, error = await process.communicate()

            if process.returncode != 0:
                raise Exception(error.decode(errors="replace"))

            return Response(
                final_video.read_bytes(),
                media_type="video/mp4",
                headers={
                    "Content-Disposition":
                    "attachment; filename=samnan-scene-video.mp4"
                }
            )

    except Exception as e:
        return JSONResponse(
            {"error": str(e)},
            status_code=500
        )
