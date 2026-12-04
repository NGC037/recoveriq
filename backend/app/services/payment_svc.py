import hmac
import hashlib
import os
import random
from datetime import datetime, timezone
import qrcode
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from app.core.config import settings

RECEIPT_DIR = "receipts"
os.makedirs(RECEIPT_DIR, exist_ok=True)

def verify_razorpay_signature(raw_body: bytes, received_signature: str) -> bool:
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        return False
    expected = hmac.new(
        settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, received_signature)

def generate_spot_cash_otp() -> tuple[str, str]:
    otp = f"{random.randint(1000, 9999)}"
    otp_hash = hashlib.sha256(otp.encode("utf-8")).hexdigest()
    return otp, otp_hash

def verify_spot_cash_otp(plain_otp: str, stored_hash: str) -> bool:
    return hmac.compare_digest(
        hashlib.sha256(plain_otp.strip().encode("utf-8")).hexdigest(),
        stored_hash
    )

def generate_qr_signed_receipt(
    payment_id: str,
    gateway_ref: str,
    loan_ref: str,
    borrower_name: str,
    amount: float,
    verified_at: datetime
) -> tuple[str, str]:
    """Generates a PDF receipt with an embedded SHA-256 verification QR code."""
    sig_payload = f"{payment_id}|{gateway_ref}|{loan_ref}|{amount:.2f}|{verified_at.isoformat()}|{settings.SECRET_KEY}"
    qr_hash = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()

    qr_path = os.path.join(RECEIPT_DIR, f"{payment_id}_qr.png")
    pdf_path = os.path.join(RECEIPT_DIR, f"{payment_id}.pdf")

    qr_img = qrcode.make(f"RECOVERIQ-VERIFY:{payment_id}:{qr_hash[:24]}")
    qr_img.save(qr_path)

    c = canvas.Canvas(pdf_path, pagesize=A4)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(50, 780, "RECOVERIQ - VERIFIED PAYMENT RECEIPT")

    c.setFont("Helvetica", 11)
    c.drawString(50, 745, f"Receipt / Payment ID: {payment_id}")
    c.drawString(50, 725, f"Gateway Reference:   {gateway_ref}")
    c.drawString(50, 705, f"Loan Account Ref:    {loan_ref}")
    c.drawString(50, 685, f"Borrower Name:       {borrower_name}")
    c.drawString(50, 665, f"Amount Paid:         INR {amount:,.2f}")
    c.drawString(50, 645, f"Verified Timestamp:  {verified_at.strftime('%Y-%m-%d %H:%M:%S UTC')}")
    c.drawString(50, 625, f"Verification Hash:   {qr_hash[:32]}...")

    c.drawImage(qr_path, 420, 640, width=110, height=110)
    c.setFont("Helvetica-Oblique", 9)
    c.drawString(50, 590, "Scan QR code to verify cryptographic settlement authenticity against the RecoverIQ ledger.")
    c.save()

    return pdf_path, qr_hash