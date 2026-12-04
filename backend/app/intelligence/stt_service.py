import httpx
from app.core.config import settings

async def transcribe_audio_file(file_path: str, language_code: str = "hi-IN") -> dict:
    """
    Transcribes borrower voice notes via Sarvam AI STT.
    Returns structured status so callers never block or crash on API outages.
    """
    if not settings.SARVAM_API_SUBSCRIPTION_KEY:
        return {
            "status": "NEEDS_REVIEW",
            "transcript": "[Sandbox Mode] Borrower requested 5 days extension due to medical expense.",
            "confidence": 0.55,
            "provider": "sandbox-fallback"
        }

    url = "https://api.sarvam.ai/speech-to-text"
    headers = {"api-subscription-key": settings.SARVAM_API_SUBSCRIPTION_KEY}

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            with open(file_path, "rb") as audio_file:
                files = {"file": ("note.webm", audio_file, "audio/webm")}
                data = {"language_code": language_code, "model": "saarika:v2"}
                resp = await client.post(url, headers=headers, files=files, data=data)
                resp.raise_for_status()
                body = resp.json()
                transcript = body.get("transcript", "").strip()
                return {
                    "status": "NEEDS_REVIEW" if transcript else "FAILED",
                    "transcript": transcript,
                    "confidence": 0.88 if transcript else 0.0,
                    "provider": "sarvam-ai"
                }
    except Exception as exc:
        return {
            "status": "FAILED",
            "transcript": None,
            "confidence": 0.0,
            "error": str(exc)
        }