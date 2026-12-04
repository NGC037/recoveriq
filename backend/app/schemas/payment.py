from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, Field

class PaymentIntentRequest(BaseModel):
    case_id: str
    amount: Decimal = Field(gt=Decimal("0.00"), max_digits=14, decimal_places=2)
    mode: Literal["RAZORPAY_LINK", "SPOT_CASH_OTP"] = "RAZORPAY_LINK"

class SpotCashConfirmRequest(BaseModel):
    payment_id: str
    otp: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")