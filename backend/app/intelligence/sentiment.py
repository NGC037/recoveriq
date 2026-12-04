from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from app.core.config import settings

class SentimentClassification(BaseModel):
    sentiment_label: str = Field(description="One of: COOPERATIVE, DISTRESSED, HOSTILE, UNCERTAIN")
    reason_category: str = Field(description="One of: MEDICAL_EMERGENCY, JOB_LOSS, CASHFLOW_DELAY, DISPUTE_BALANCE, WILLING_TO_PAY, REFUSAL, UNSPECIFIED")
    confidence: float = Field(ge=0.0, le=1.0)
    has_coercion_or_abuse: bool = Field(description="True if transcript indicates verbal abuse or threats")

async def analyze_borrower_statement(text: str) -> dict:
    if not text or len(text.strip()) < 8:
        return {
            "sentiment_label": "UNCERTAIN",
            "reason_category": "UNSPECIFIED",
            "confidence": 0.0,
            "has_coercion_or_abuse": False
        }

    if not settings.GEMINI_API_KEY:
        lower = text.lower()
        if any(w in lower for w in ["hospital", "medical", "sick", "bimari"]):
            return {"sentiment_label": "DISTRESSED", "reason_category": "MEDICAL_EMERGENCY", "confidence": 0.78, "has_coercion_or_abuse": False}
        if any(w in lower for w in ["pay", "friday", "salary", "kal", "de dunga"]):
            return {"sentiment_label": "COOPERATIVE", "reason_category": "WILLING_TO_PAY", "confidence": 0.82, "has_coercion_or_abuse": False}
        return {"sentiment_label": "UNCERTAIN", "reason_category": "UNSPECIFIED", "confidence": 0.45, "has_coercion_or_abuse": False}

    try:
        client = genai.Client(api_key=settings.GEMINI_API_KEY)
        prompt = (
            "Analyze this debt collection field note (may be English, Hindi, Marathi, or Hinglish). "
            "Classify borrower sentiment and reason strictly into the schema. "
            "If ambiguous or sarcastic, set sentiment_label to UNCERTAIN.\n\n"
            f"Note: {text}"
        )
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=SentimentClassification,
                temperature=0.1,
            ),
        )
        parsed = SentimentClassification.model_validate_json(response.text)
        return parsed.model_dump()
    except Exception:
        return {
            "sentiment_label": "UNCERTAIN",
            "reason_category": "UNSPECIFIED",
            "confidence": 0.0,
            "has_coercion_or_abuse": False
        }