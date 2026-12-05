from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    APP_NAME: str = "RecoverIQ API"
    APP_ENV: str = "development"
    SECRET_KEY: str = "dev-secret-change-in-prod"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/recoveriq_db"
    REDIS_URL: str = "redis://localhost:6379/0"

    # Gateway & Financial Security Controls
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""
    OTP_EXPIRY_SECONDS: int = 600
    OTP_MAX_ATTEMPTS: int = 3

    # External Intelligence & Messaging
    SARVAM_API_SUBSCRIPTION_KEY: str = ""
    GEMINI_API_KEY: str = ""
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_WHATSAPP_NUMBER: str = ""
    RESEND_API_KEY: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    def validate_production_security(self) -> None:
        if self.APP_ENV.lower() != "production":
            return
        if "change-me" in self.SECRET_KEY.lower() or len(self.SECRET_KEY) < 32:
            raise RuntimeError("FATAL: Insecure SECRET_KEY configured for APP_ENV=production.")
        if not self.RAZORPAY_WEBHOOK_SECRET.strip():
            raise RuntimeError("FATAL: RAZORPAY_WEBHOOK_SECRET must be set in production.")
        if self.DATABASE_URL.lower().startswith("sqlite"):
            raise RuntimeError("FATAL: SQLite is prohibited in APP_ENV=production; configure PostgreSQL.")


settings = Settings()