import hmac
import hashlib
from decimal import Decimal
import razorpay
from fastapi import HTTPException, status
from app.core.config import settings

class RazorpayGateway:
    def __init__(self):
        self.key_id = settings.RAZORPAY_KEY_ID
        self.key_secret = settings.RAZORPAY_KEY_SECRET
        self.webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET
        self._client = (
            razorpay.Client(auth=(self.key_id, self.key_secret))
            if (self.key_id and self.key_secret)
            else None
        )

    def create_order(self, amount_inr: Decimal, receipt_ref: str, notes: dict) -> dict:
        """
        Creates a genuine Razorpay Order via Razorpay Orders API (amounts in paise).
        Raises 503 if gateway credentials are not configured in production/test mode.
        """
        if not self._client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Razorpay gateway credentials (RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET) are not configured."
            )
        amount_paise = int((amount_inr * Decimal("100")).to_integral_value())
        order_payload = {
            "amount": amount_paise,
            "currency": "INR",
            "receipt": receipt_ref[:40],
            "notes": notes,
        }
        return self._client.order.create(data=order_payload)

    def fetch_payment(self, razorpay_payment_id: str) -> dict:
        """Fetches authoritative server-side payment status directly from Razorpay."""
        if not self._client:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Razorpay client unavailable for server-side verification."
            )
        return self._client.payment.fetch(razorpay_payment_id)

    def verify_webhook_signature(self, raw_body: bytes, received_signature: str | None) -> bool:
        """
        Fails closed: rejects if webhook secret is unset, header is missing, or HMAC does not match.
        """
        webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET
        if not webhook_secret or not received_signature:
            return False
        expected = hmac.new(
            webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, received_signature)

razorpay_gateway = RazorpayGateway()