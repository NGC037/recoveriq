from app.models.loan import LoanAccount, Borrower
from app.models.case import RecoveryCase

def calculate_risk_and_channel(
    loan: LoanAccount,
    borrower: Borrower,
    case: RecoveryCase,
    policy_config: dict,
    broken_ptp_count: int = 0,
    failed_contact_count: int = 0
) -> dict:
    weights = policy_config.get("weights", {
        "dpd": 0.25, "overdue_amount": 0.20, "missed_emi": 0.20,
        "repayment": 0.15, "ptp": 0.10, "contact": 0.10
    })

    # Normalize each factor to 0-100
    s_dpd = min(100.0, (loan.dpd / 120.0) * 100.0)
    s_amt = min(100.0, (float(loan.overdue_amount) / 100000.0) * 100.0)
    s_emi = min(100.0, (loan.missed_emi_count / 5.0) * 100.0)
    s_ptp = min(100.0, broken_ptp_count * 40.0)
    s_contact = min(100.0, failed_contact_count * 25.0)

    # Handle missing repayment consistency without false precision penalty
    available_weight = weights["dpd"] + weights["overdue_amount"] + weights["missed_emi"] + weights["ptp"] + weights["contact"]
    weighted_sum = (
        weights["dpd"] * s_dpd +
        weights["overdue_amount"] * s_amt +
        weights["missed_emi"] * s_emi +
        weights["ptp"] * s_ptp +
        weights["contact"] * s_contact
    )

    if loan.repayment_consistency_score is not None:
        s_repay = max(0.0, 100.0 - loan.repayment_consistency_score)
        weighted_sum += weights["repayment"] * s_repay
        available_weight += weights["repayment"]
        confidence = 100.0
    else:
        s_repay = None
        confidence = round(available_weight * 100.0, 1)

    final_score = round(weighted_sum / available_weight, 2) if available_weight > 0 else 0.0

    # Band classification
    if final_score >= 70.0 or loan.dpd >= 90:
        band = "HIGH"
    elif final_score >= 40.0:
        band = "MEDIUM"
    else:
        band = "LOW"

    # Explainable human-readable reason codes
    reasons = [
        f"DPD {loan.dpd} days (+{round(weights['dpd'] * s_dpd, 1)} pts)",
        f"Overdue ₹{loan.overdue_amount:,.0f} (+{round(weights['overdue_amount'] * s_amt, 1)} pts)",
        f"{loan.missed_emi_count} missed EMI(s) (+{round(weights['missed_emi'] * s_emi, 1)} pts)"
    ]
    if broken_ptp_count > 0:
        reasons.append(f"{broken_ptp_count} broken PTP(s) (+{round(weights['ptp'] * s_ptp, 1)} pts)")
    if s_repay is None:
        reasons.append("Repayment history unavailable (excluded from denominator; confidence adjusted)")

    # Policy Guardrails & Channel Recommendation
    consent = borrower.consent_state or {}
    has_digital_consent = any([consent.get("sms"), consent.get("whatsapp"), consent.get("email")])

    if case.state in ("DISPUTED", "HARDSHIP"):
        channel = "HUMAN_REVIEW_HOLD"
        reasons.append(f"Policy hold: case in {case.state} state")
    elif case.state == "PAYMENT_PENDING":
        channel = "RECONCILIATION_QUEUE"
    elif band == "HIGH":
        channel = "FIELD_WORK_QUEUE"
    elif band == "MEDIUM":
        channel = "DIGITAL_AND_REVIEW" if has_digital_consent else "FIELD_WORK_QUEUE"
    else:
        channel = "DIGITAL_SELF_CURE" if has_digital_consent else "FIELD_WORK_QUEUE"

    return {
        "score": final_score,
        "band": band,
        "confidence": confidence,
        "recommended_channel": channel,
        "factor_breakdown": {
            "dpd": round(s_dpd, 1),
            "overdue_amount": round(s_amt, 1),
            "missed_emi": round(s_emi, 1),
            "repayment": round(s_repay, 1) if s_repay is not None else None,
            "ptp": round(s_ptp, 1),
            "contact": round(s_contact, 1)
        },
        "reasons": reasons
    }