from decimal import Decimal


def _escape_pdf_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_payment_receipt_pdf(
    *,
    receipt_id: str,
    institution_name: str,
    case_id: str,
    loan_ref: str,
    borrower_name: str,
    amount_inr: Decimal,
    mode: str,
    gateway_ref: str,
    gateway_payment_id: str | None,
    settled_at_iso: str,
    verification_sha256: str,
) -> bytes:
    """
    Generates a deterministic, verifiable PDF 1.4 receipt containing payment details,
    QR verification payload URI, and SHA-256 tamper-evidence signature.
    """
    qr_verify_uri = f"https://verify.recoveriq.in/receipt/{receipt_id}?sha256={verification_sha256[:24]}"
    lines = [
        "RECOVERIQ VERIFIED PAYMENT RECEIPT",
        "------------------------------------------------------------",
        f"Institution       : {institution_name}",
        f"Receipt ID        : {receipt_id}",
        f"Recovery Case ID  : {case_id}",
        f"Loan Account Ref  : {loan_ref}",
        f"Borrower Name     : {borrower_name}",
        f"Amount Settled    : INR {Decimal(str(amount_inr)).quantize(Decimal('0.01'))}",
        f"Payment Mode      : {mode}",
        f"Gateway Order Ref : {gateway_ref}",
        f"Gateway Pay ID    : {gateway_payment_id or 'SPOT_CASH_OTP_VERIFIED'}",
        f"Settled Timestamp : {settled_at_iso}",
        "------------------------------------------------------------",
        f"QR Verify Payload : {qr_verify_uri}",
        f"SHA-256 Signature : {verification_sha256}",
        "Status            : SERVER_VERIFIED_IMMUTABLE_RECEIPT",
    ]

    content_ops = ["BT", "/F1 10 Tf", "45 770 Td", "15 TL"]
    for idx, line in enumerate(lines):
        escaped = _escape_pdf_text(line)
        if idx == 0:
            content_ops.append(f"({escaped}) Tj")
        else:
            content_ops.append(f"T* ({escaped}) Tj")
    content_ops.append("ET")
    stream_bytes = "\n".join(content_ops).encode("latin-1", errors="replace")

    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 820] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        ),
    ]

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)

    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    pdf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode("latin-1"))

    pdf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("latin-1")
    )
    return bytes(pdf)