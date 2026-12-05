import pytest

from app.core.config import Settings
from app.main import app, lifespan


def _production_settings(**overrides: str) -> Settings:
    values = {
        "APP_ENV": "production",
        "SECRET_KEY": "secure-production-secret-key-at-least-32-chars",
        "DATABASE_URL": "postgresql+asyncpg://user:pass@localhost/db",
        "RAZORPAY_WEBHOOK_SECRET": "webhook-secret",
    }
    values.update(overrides)
    return Settings(**values)


def test_non_production_settings_skip_production_validation() -> None:
    Settings(APP_ENV="development", SECRET_KEY="short").validate_production_security()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"SECRET_KEY": "change-me-production-secret-key-at-least-32"},
            "Insecure SECRET_KEY",
        ),
        ({"SECRET_KEY": "short"}, "Insecure SECRET_KEY"),
        ({"RAZORPAY_WEBHOOK_SECRET": ""}, "RAZORPAY_WEBHOOK_SECRET"),
        (
            {"DATABASE_URL": "sqlite+aiosqlite:///./recoveriq.db"},
            "SQLite is prohibited",
        ),
    ],
)
def test_production_settings_reject_insecure_configuration(
    overrides: dict[str, str], message: str
) -> None:
    with pytest.raises(RuntimeError, match=message):
        _production_settings(**overrides).validate_production_security()


@pytest.mark.asyncio
async def test_fastapi_lifespan_runs_production_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def record_validation(_: Settings) -> None:
        calls.append(True)

    monkeypatch.setattr(Settings, "validate_production_security", record_validation)
    async with lifespan(app):
        assert calls == [True]
