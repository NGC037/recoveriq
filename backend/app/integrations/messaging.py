import re
import uuid
import httpx
from fastapi import HTTPException
from app.core.config import settings

TEMPLATES = {
    "EMI_REMINDER": {
        "en": "Reminder: Your EMI of INR {amount} for loan {loan_ref} is overdue. Pay securely: {link}",
        "hi": "अनुस्मारक: ऋण {loan_ref} की INR {amount} की किस्त बकाया है। सुरक्षित भुगतान करें: {link}",
        "mr": "स्मरणपत्र: कर्ज {loan_ref} चा INR {amount} हप्ता थकीत आहे. सुरक्षित पेमेंट करा: {link}",
    },
    "PTP_CONFIRMATION": {
        "en": "Your Promise-to-Pay of INR {amount} for loan {loan_ref} is recorded for {due_date}.",
        "hi": "ऋण {loan_ref} के लिए INR {amount} भुगतान का वादा {due_date} के लिए दर्ज किया गया है।",
        "mr": "कर्ज {loan_ref} साठी INR {amount} भरण्याचे आश्वासन {due_date} साठी नोंदवले आहे.",
    },
}

def normalize_e164_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return f"+91{digits}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    if len(digits) >= 10:
        return f"+{digits}"
    raise HTTPException(status_code=400, detail="Invalid borrower phone number for outreach dispatch.")

def render_template(template_code: str, language: str, context: dict) -> str:
    lang_map = TEMPLATES.get(template_code, TEMPLATES["EMI_REMINDER"])
    raw = lang_map.get(language, lang_map["en"])
    return raw.format(**context)

async def dispatch_channel_message(channel: str, recipient: str, body: str) -> dict:
    """
    Production-aware communication adapter for WHATSAPP, SMS, and EMAIL.
    Never returns simulated delivery success when APP_ENV == 'production'.
    """
    ch = channel.upper()
    is_prod = settings.APP_ENV == "production"

    if ch in {"WHATSAPP", "SMS"}:
        normalized_phone = normalize_e164_phone(recipient)

        if settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN:
            url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Messages.json"
            from_addr = (
                f"whatsapp:{settings.TWILIO_WHATSAPP_NUMBER}"
                if ch == "WHATSAPP"
                else settings.TWILIO_WHATSAPP_NUMBER
            )
            to_addr = f"whatsapp:{normalized_phone}" if ch == "WHATSAPP" else normalized_phone
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    url,
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    data={"From": from_addr, "To": to_addr, "Body": body},
                )
                if resp.status_code >= 400:
                    return {"status": "FAILED", "provider_message_id": None, "error": resp.text[:200]}
                return {"status": "SENT", "provider_message_id": resp.json().get("sid")}

        if is_prod:
            raise HTTPException(
                status_code=503,
                detail=f"{ch} gateway credentials are not configured in production."
            )
        return {
            "status": "SENT",
            "provider_message_id": f"sbx_{ch.lower()}_{uuid.uuid4().hex[:12]}",
        }

    if ch == "EMAIL":
        if not recipient or "@" not in recipient:
            raise HTTPException(status_code=400, detail="Valid borrower email address is required for EMAIL outreach.")

        if settings.RESEND_API_KEY:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"},
                    json={
                        "from": "collections@recoveriq.in",
                        "to": [recipient],
                        "subject": "Loan Repayment Reminder - RecoverIQ",
                        "text": body,
                    },
                )
                if resp.status_code >= 400:
                    return {"status": "FAILED", "provider_message_id": None, "error": resp.text[:200]}
                return {"status": "SENT", "provider_message_id": resp.json().get("id")}

        if is_prod:
            raise HTTPException(status_code=503, detail="Email gateway credentials are not configured in production.")
        return {
            "status": "SENT",
            "provider_message_id": f"sbx_email_{uuid.uuid4().hex[:12]}",
        }

    raise HTTPException(status_code=400, detail=f"Unsupported communication channel: {channel}")