from app.intelligence.sentiment import analyze_borrower_statement
from app.intelligence.stt_service import transcribe_audio_file


async def transcribe_and_analyze_note(
    raw_text: str | None,
    audio_path: str | None,
    language: str,
) -> dict:
    transcript = raw_text or ""
    if audio_path:
        result = await transcribe_audio_file(audio_path, language)
        transcript = result.get("transcript") or transcript

    sentiment = await analyze_borrower_statement(transcript)
    return {
        "transcript": transcript,
        "sentiment": sentiment["sentiment_label"],
        "reason_category": sentiment["reason_category"],
        "confidence": sentiment["confidence"],
    }
