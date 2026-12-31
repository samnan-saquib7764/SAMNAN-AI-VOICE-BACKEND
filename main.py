from fastapi import FastAPI, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, JSONResponse
import edge_tts
import asyncio

app = FastAPI(title="SAMNAN AI Voice Studio")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
async def home():
    return {"status": "SAMNAN AI Voice Studio Backend Running"}

@app.post("/voice")
async def create_voice(
    text: str = Form(...),
    voice: str = Form("hi-IN-MadhurNeural")
):
    if not text.strip():
        return JSONResponse(
            {"error": "Please enter some text"},
            status_code=400
        )

    try:
        audio = b""

        communicate = edge_tts.Communicate(
            text.strip(),
            voice
        )

        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio += chunk["data"]

        if not audio:
            return JSONResponse(
                {"error": "No audio was generated"},
                status_code=500
            )

        return Response(
            content=audio,
            media_type="audio/mpeg",
            headers={
                "Content-Disposition": "attachment; filename=samnan-voice.mp3"
            }
        )

    except Exception as e:
        return JSONResponse(
            {"error": str(e)},
            status_code=500
        )
