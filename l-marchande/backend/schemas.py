from pydantic import BaseModel, Field
from typing import Optional, List, Any, Literal

# --- Auth Schemas ---
class UserRegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=120)
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=6)
    role: Optional[Literal["worker", "advertiser"]] = "worker"
    referral_code: Optional[str] = None
    ref: Optional[str] = None
    cfToken: Optional[str] = None
    fingerprint: Optional[str] = None

class UserLoginRequest(BaseModel):
    username_or_email: Optional[str] = None
    email: Optional[str] = None
    password: str
    cfToken: Optional[str] = None
    fingerprint: Optional[str] = None

class TokenResponse(BaseModel):
    ok: bool = True
    access_token: str
    token_type: str = "bearer"
    user: dict

# --- Social Account Schemas ---
class SocialAccountCreate(BaseModel):
    platform: str
    account_identifier: str
    account_url: Optional[str] = None

# --- Campaign Schemas ---
class CampaignCreateRequest(BaseModel):
    title: str = Field(..., min_length=3, max_length=120)
    description: Optional[str] = Field("", max_length=500)
    platform: str = Field(..., min_length=2, max_length=32)
    action_type: str = Field(..., min_length=2, max_length=32)
    target_url: str = Field(..., min_length=8, max_length=500)
    reward_per_action: float = Field(..., ge=0.001, le=10.0)
    target_quantity: int = Field(..., ge=1, le=100000)

# --- Task Execution & Verification Schemas ---
class TaskStartRequest(BaseModel):
    social_account_id: Optional[int] = None

class TaskProofSubmitRequest(BaseModel):
    proof_type: str = "api_check"  # 'api_check', 'screenshot', 'token', 'surf_time'
    proof_data: Optional[str] = ""

# --- Wallet & Finance Schemas ---
PaymentMethodEnum = Literal["crypto_usdt", "payeer", "mobile_money", "bank_transfer"]
CurrencyEnum = Literal["USD", "USDT", "EUR", "MGA"]

class DepositRequest(BaseModel):
    amount: float = Field(..., ge=1.0, le=5000.0)
    currency: CurrencyEnum = "USD"
    payment_method: PaymentMethodEnum = "crypto_usdt"
    idempotency_key: Optional[str] = Field(None, min_length=6, max_length=64)

class WithdrawalRequest(BaseModel):
    amount: float = Field(..., ge=0.5, le=1000.0)
    currency: CurrencyEnum = "USD"
    payment_method: PaymentMethodEnum
    account_details: str = Field(..., min_length=6, max_length=120)
    idempotency_key: Optional[str] = Field(None, min_length=6, max_length=64)

class AdminDepositApproveRequest(BaseModel):
    provider_ref: str = Field(..., min_length=6, max_length=120)
    received_amount: float = Field(..., gt=0.0)
    received_currency: CurrencyEnum = "USD"
    reconciliation_notes: str = Field(..., min_length=5, max_length=300)

class AdminWithdrawalApproveRequest(BaseModel):
    payout_reference: str = Field(..., min_length=6, max_length=120)
    provider_response: str = Field(..., min_length=3, max_length=300)
