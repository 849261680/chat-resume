"""用于覆盖 test_config_security.py 对应的回归测试。"""

from __future__ import annotations

import pytest

from app.infra.config import DEFAULT_SECRET_KEY, Settings, validate_secret_key


def test_production_rejects_default_secret_key():
    """用于验证productionrejectsdefaultsecretkey。"""
    settings = Settings.model_validate(
        {
            "APP_ENV": "production",
            "SECRET_KEY": DEFAULT_SECRET_KEY,
        }
    )

    with pytest.raises(ValueError, match="SECRET_KEY"):
        validate_secret_key(settings)


def test_production_accepts_explicit_secret_key():
    """用于验证productionacceptsexplicitsecretkey。"""
    settings = Settings.model_validate(
        {
            "APP_ENV": "production",
            "SECRET_KEY": "prod-secret-key-with-at-least-32-characters",
        }
    )

    validate_secret_key(settings)


def test_development_allows_default_secret_key():
    """用于验证developmentallowsdefaultsecretkey。"""
    settings = Settings.model_validate(
        {
            "APP_ENV": "development",
            "SECRET_KEY": DEFAULT_SECRET_KEY,
        }
    )

    validate_secret_key(settings)


def test_hardened_production_settings():
    """即便部署变量配置错误，正式环境也不能关闭安全 Cookie 或打开正文日志。"""
    config = Settings(APP_ENV="production", AUTH_COOKIE_SECURE=False, AGENT_TRACE_LOG_ENABLED=True,
                      AGENT_TRACE_CHUNK_LOG_ENABLED=True, ACCESS_TOKEN_EXPIRE_MINUTES=11520)
    assert config.AUTH_COOKIE_SECURE
    assert not config.AGENT_TRACE_LOG_ENABLED and not config.AGENT_TRACE_CHUNK_LOG_ENABLED
    assert config.ACCESS_TOKEN_EXPIRE_MINUTES <= 30


def test_no_reset_link_in_unconfigured_mailer(caplog):
    """无邮件服务时不把任何找回凭证交给日志。"""
    from app.services.auth.password_reset_mailer import SettingsPasswordResetMailer

    mailer = SettingsPasswordResetMailer(Settings(PASSWORD_RESET_SMTP_HOST=""))
    with caplog.at_level("INFO"), pytest.raises(RuntimeError):
        mailer.send_password_reset(email="qa@example.invalid", reset_link="https://example.invalid/?token=private-marker")
    assert "private-marker" not in caplog.text and "qa@example.invalid" not in caplog.text
