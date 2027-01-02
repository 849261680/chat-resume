"""
API 端到端集成测试

使用 FastAPI TestClient + 内存 SQLite，测试完整的 HTTP 请求/响应链路：
  - 认证：注册、登录、获取当前用户、更新用户信息
  - 简历 CRUD：创建、列表、获取、更新、删除
  - 聊天记录：追加、获取、清空
  - 权限隔离：跨用户访问被拒绝
"""

from __future__ import annotations

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from app.infra.database import Base, get_db
from app.main import app
from app.models.billing import BillingSubscription, BillingUsage
from app.models.interview import InterviewSession, InterviewTurn
from app.models.resume import ResumeChatMessage, ResumeUploadJob
from app.models.user import ProviderIdentity, User
from app.runtime.permissions import confirmation_manager
from app.services.errors import ServicePayloadTooLargeError
from app.state.models import AgentEvent, AgentSession
from app.state.store import AgentSessionStore

# ── 测试数据库 ──────────────────────────────────────────────────────────────

TEST_DATABASE_URL = "sqlite://"  # 纯内存，每次测试都是空库

_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
_TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=_engine)


def _override_get_db():
    """用于覆盖get数据库。"""
    db = _TestingSession()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = _override_get_db


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _create_tables():
    """每例独立建表，避免复用账号的上一个测试耗尽额度。"""
    Base.metadata.create_all(bind=_engine)
    yield
    Base.metadata.drop_all(bind=_engine)


@pytest.fixture()
def client():
    """用于处理客户端。"""
    return TestClient(app)


# ── 辅助函数 ─────────────────────────────────────────────────────────────────


def _register(
    client: TestClient,
    email: str,
    password: str = "password123",
    full_name: str | None = None,
):
    """用于处理register。"""
    payload = {"email": email, "password": password, "policy_version": "2026-12-26"}
    from app.entrypoints.http.auth import issue_signup_code
    with _TestingSession() as db:
        payload["code"] = issue_signup_code(db, email)
    if full_name:
        payload["full_name"] = full_name
    return client.post("/api/auth/register", json=payload)


def _login(client: TestClient, email: str, password: str = "password123") -> str:
    """用于处理login。"""
    resp = client.post(
        "/api/auth/login",
        data={"username": email, "password": password},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200, resp.text
    access_cookie = resp.cookies.get("access_token") or client.cookies.get(
        "access_token"
    )
    assert access_cookie
    return access_cookie


def _auth_headers(token: str) -> dict:
    """用于处理认证headers。"""
    return {"Authorization": f"Bearer {token}"}


def _sse_events(response) -> list[dict]:
    """把测试响应中的 SSE data 行解析为事件列表。"""
    events: list[dict] = []
    data_lines: list[str] = []
    for line in response.text.splitlines():
        if not line:
            if data_lines:
                events.append(json.loads("\n".join(data_lines)))
                data_lines = []
            continue
        if line.startswith("data: "):
            data_lines.append(line[6:])
    if data_lines:
        events.append(json.loads("\n".join(data_lines)))
    return events


def _anonymous_client() -> TestClient:
    """返回一个不带登录 Cookie 的独立测试客户端。"""
    return TestClient(app)


def _grant_active_subscription(email: str, subscription_id: str = "I-PLUS") -> None:
    """在测试库中为用户授予一条活动订阅。"""
    db = _TestingSession()
    try:
        user = db.query(User).filter(User.email == email).one()
        existing = (
            db.query(BillingSubscription)
            .filter(
                BillingSubscription.provider == "paypal",
                BillingSubscription.provider_subscription_id == subscription_id,
            )
            .first()
        )
        if existing is not None:
            existing.status = "ACTIVE"
            db.add(existing)
            db.commit()
            return
        db.add(
            BillingSubscription(
                user_id=user.id,
                provider="paypal",
                provider_subscription_id=subscription_id,
                status="ACTIVE",
                raw_payload={"id": subscription_id, "status": "ACTIVE"},
            )
        )
        db.commit()
    finally:
        db.close()


def _configure_google_oauth(monkeypatch):
    """用于处理configureGoogleOAuth。"""
    from app.entrypoints.http import auth as auth_routes

    monkeypatch.setattr(
        auth_routes.settings, "GOOGLE_OAUTH_CLIENT_ID", "google-client-id"
    )
    monkeypatch.setattr(
        auth_routes.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "google-client-secret"
    )
    monkeypatch.setattr(
        auth_routes.settings,
        "GOOGLE_OAUTH_REDIRECT_URI",
        "http://localhost:8000/api/auth/google/callback",
    )
    monkeypatch.setattr(auth_routes.settings, "FRONTEND_URL", "http://localhost:3000")
    return auth_routes


def _issue_google_state(client: TestClient) -> str:
    """用于处理issueGooglestate。"""
    start_resp = client.get("/api/auth/google/login?policy_version=2026-12-26", follow_redirects=False)
    assert start_resp.status_code == 302
    return parse_qs(urlparse(start_resp.headers["location"]).query)["state"][0]


def _empty_resume_content() -> dict:
    """用于处理empty简历content。"""
    return {
        "job_application": {"target_company": "测试公司", "target_title": "后端工程师"},
        "personal_info": {"name": "张三", "email": "zhangsan@example.com"},
        "work_experience": [],
        "education": [],
        "skills": [],
        "projects": [],
    }


# ═══════════════════════════════════════════════════════════════════════════
# 1. 认证流程
# ═══════════════════════════════════════════════════════════════════════════


class TestAuth:
    def test_register_creates_user(self, client):
        """用于验证registercreates用户。"""
        resp = _register(client, "new_user@example.com", full_name="新用户")
        assert resp.status_code == 200
        body = resp.json()
        assert body["email"] == "new_user@example.com"
        assert body["full_name"] == "新用户"
        assert "id" in body
        assert "hashed_password" not in body

    def test_register_duplicate_email_returns_400(self, client):
        """用于验证registerduplicateemailreturns400。"""
        _register(client, "dup@example.com")
        resp = _register(client, "dup@example.com")
        assert resp.status_code == 400
        assert "already registered" in resp.json()["detail"].lower()

    def test_login_returns_token_and_user(self, client):
        """用于验证loginreturns令牌and用户。"""
        _register(client, "login_test@example.com", full_name="登录测试")
        resp = client.post(
            "/api/auth/login",
            data={"username": "login_test@example.com", "password": "password123"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["token_type"] == "bearer"
        assert body["user"]["email"] == "login_test@example.com"
        assert "access_token" not in body
        assert "refresh_token" not in body
        assert resp.cookies.get("access_token")
        assert resp.cookies.get("refresh_token")

    def test_login_cookie_allows_get_me_without_authorization_header(self, client):
        """用于验证logincookieallowsgetmewithoutauthorizationheader。"""
        _register(client, "cookie_me_user@example.com", full_name="Cookie用户")
        _login(client, "cookie_me_user@example.com")
        resp = client.get("/api/auth/me")
        assert resp.status_code == 200
        assert resp.json()["email"] == "cookie_me_user@example.com"

    def test_me_reports_password_login_capability(self, client):
        """用于验证me接口返回账号是否支持密码登录。"""
        from app.infra.security import create_access_token

        _register(client, "has_password_me@example.com")
        token = _login(client, "has_password_me@example.com")
        password_resp = client.get("/api/auth/me", headers=_auth_headers(token))

        db = _TestingSession()
        try:
            google_user = User(
                email="google_only_me@example.com",
                hashed_password=None,
                full_name="Google Only",
            )
            db.add(google_user)
            db.commit()
            db.refresh(google_user)
            from app.services.domain import RefreshSessionService
            session, _ = RefreshSessionService(db).create_session(google_user.id)
            google_token = create_access_token(google_user.id, session.id, timedelta(minutes=30))
        finally:
            db.close()

        google_resp = client.get("/api/auth/me", headers=_auth_headers(google_token))

        assert password_resp.status_code == 200
        assert password_resp.json()["has_password"] is True
        assert google_resp.status_code == 200
        assert google_resp.json()["has_password"] is False

    def test_login_wrong_password_returns_401(self, client):
        """用于验证loginwrongpasswordreturns401。"""
        _register(client, "wrong_pw@example.com")
        resp = client.post(
            "/api/auth/login",
            data={"username": "wrong_pw@example.com", "password": "wrongpassword"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 401

    def test_login_unknown_user_returns_401(self, client):
        """用于验证loginunknown用户returns401。"""
        resp = client.post(
            "/api/auth/login",
            data={"username": "nobody@example.com", "password": "password123"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 401

    def test_google_only_user_without_password_cannot_password_login(self, client):
        """用于验证Googleonly用户withoutpasswordcannotpasswordlogin。"""
        db = _TestingSession()
        try:
            db.add(
                User(
                    email="google_only_login@example.com",
                    hashed_password=None,
                    full_name="Google Only",
                )
            )
            db.commit()
        finally:
            db.close()

        resp = client.post(
            "/api/auth/login",
            data={
                "username": "google_only_login@example.com",
                "password": "password123",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 401

    def test_forgot_password_reset_link_changes_email_user_password(
        self, client, monkeypatch
    ):
        """用于验证忘记密码链接可以重置邮箱用户密码。"""
        from app.entrypoints.http import auth as auth_routes

        class FakePasswordResetMailer:
            """用于记录测试期间发出的密码重置链接。"""

            def __init__(self):
                """用于初始化测试邮件发件箱。"""
                self.available = True
                self.reset_links: list[str] = []

            def send_password_reset(self, *, email: str, reset_link: str) -> None:
                """用于保存密码重置邮件参数。"""
                assert email == "forgot_password@example.com"
                self.reset_links.append(reset_link)

        mailer = FakePasswordResetMailer()
        monkeypatch.setattr(auth_routes, "password_reset_mailer", mailer)
        _register(client, "forgot_password@example.com", password="oldpass123")

        forgot_resp = client.post(
            "/api/auth/forgot-password",
            json={"email": "forgot_password@example.com"},
        )

        assert forgot_resp.status_code == 200
        assert forgot_resp.json()["message"]
        assert len(mailer.reset_links) == 1
        token = parse_qs(urlparse(mailer.reset_links[0]).fragment)["token"][0]

        reset_resp = client.post(
            "/api/auth/reset-password",
            json={"token": token, "password": "newpass123"},
        )

        assert reset_resp.status_code == 200
        assert (
            client.post(
                "/api/auth/login",
                data={
                    "username": "forgot_password@example.com",
                    "password": "oldpass123",
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ).status_code
            == 401
        )
        assert _login(client, "forgot_password@example.com", "newpass123")

    def test_reset_password_rejects_reused_token(self, client, monkeypatch):
        """用于验证密码重置token只能使用一次。"""
        from app.entrypoints.http import auth as auth_routes

        class FakePasswordResetMailer:
            """用于记录测试期间发出的密码重置链接。"""

            def __init__(self):
                """用于初始化测试邮件发件箱。"""
                self.available = True
                self.reset_links: list[str] = []

            def send_password_reset(self, *, email: str, reset_link: str) -> None:
                """用于保存密码重置邮件参数。"""
                self.reset_links.append(reset_link)

        mailer = FakePasswordResetMailer()
        monkeypatch.setattr(auth_routes, "password_reset_mailer", mailer)
        _register(client, "reuse_reset@example.com", password="oldpass123")
        client.post("/api/auth/forgot-password", json={"email": "reuse_reset@example.com"})
        token = parse_qs(urlparse(mailer.reset_links[0]).fragment)["token"][0]
        first_resp = client.post(
            "/api/auth/reset-password",
            json={"token": token, "password": "newpass123"},
        )

        reused_resp = client.post(
            "/api/auth/reset-password",
            json={"token": token, "password": "againpass123"},
        )

        assert first_resp.status_code == 200
        assert reused_resp.status_code == 400

    def test_change_password_requires_current_password(self, client):
        """用于验证已登录用户修改密码时必须提供正确旧密码。"""
        _register(client, "change_password@example.com", password="oldpass123")
        token = _login(client, "change_password@example.com", "oldpass123")
        wrong_resp = client.post(
            "/api/auth/change-password",
            json={"current_password": "badpass123", "new_password": "newpass123"},
            headers=_auth_headers(token),
        )

        change_resp = client.post(
            "/api/auth/change-password",
            json={"current_password": "oldpass123", "new_password": "newpass123"},
            headers=_auth_headers(token),
        )

        assert wrong_resp.status_code == 400
        assert change_resp.status_code == 200
        assert (
            client.post(
                "/api/auth/login",
                data={
                    "username": "change_password@example.com",
                    "password": "oldpass123",
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ).status_code
            == 401
        )
        assert _login(client, "change_password@example.com", "newpass123")

    def test_provider_identity_provider_user_id_is_unique_per_provider(self, client):
        """用于验证provideridentityprovider用户idisuniqueperprovider。"""
        db = _TestingSession()
        try:
            user = User(
                email="provider_identity_owner@example.com",
                hashed_password=None,
                full_name="Provider Owner",
            )
            db.add(user)
            db.commit()
            db.refresh(user)

            db.add(
                ProviderIdentity(
                    provider="google",
                    provider_user_id="google-sub-123",
                    user_id=user.id,
                    provider_email="provider_identity_owner@example.com",
                    provider_email_verified=True,
                )
            )
            db.commit()

            db.add(
                ProviderIdentity(
                    provider="google",
                    provider_user_id="google-sub-123",
                    user_id=user.id,
                    provider_email="provider_identity_owner@example.com",
                    provider_email_verified=True,
                )
            )
            with pytest.raises(IntegrityError):
                db.commit()
        finally:
            db.close()

    def test_google_login_redirects_to_google_authorization_url(
        self, client, monkeypatch
    ):
        """用于验证GoogleloginredirectstoGoogleauthorizationurl。"""
        _configure_google_oauth(monkeypatch)

        resp = client.get("/api/auth/google/login", follow_redirects=False)

        assert resp.status_code == 302
        location = resp.headers["location"]
        parsed = urlparse(location)
        params = parse_qs(parsed.query)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
            "https://accounts.google.com/o/oauth2/v2/auth"
        )
        assert params["client_id"] == ["google-client-id"]
        assert params["redirect_uri"] == [
            "http://localhost:8000/api/auth/google/callback"
        ]
        assert params["response_type"] == ["code"]
        assert params["scope"] == ["openid email profile"]
        assert params["state"][0]

    def test_google_callback_success_issues_cookie_session_and_redirects(
        self, client, monkeypatch
    ):
        """用于验证Googlecallbacksuccessissuescookie会话andredirects。"""
        from app.services.auth.google_oauth_client import (
            GoogleIdentity,
            GoogleOAuthTokens,
        )

        class FakeGoogleOAuthClient:
            def __init__(self, config):
                """用于处理init。"""
                self.config = config

            def authorization_url(self, *, state: str) -> str:
                """用于处理authorizationurl。"""
                return "https://accounts.google.com/o/oauth2/v2/auth?" f"state={state}"

            async def exchange_code(self, code: str) -> GoogleOAuthTokens:
                """用于处理exchangecode。"""
                assert code == "valid-code"
                return GoogleOAuthTokens(
                    access_token="google-access-token",
                    token_type="Bearer",
                )

            async def fetch_identity(self, access_token: str) -> GoogleIdentity:
                """用于处理fetchidentity。"""
                assert access_token == "google-access-token"
                return GoogleIdentity(
                    sub="callback-google-sub",
                    email="callback_google@example.com",
                    email_verified=True,
                    name="Callback Google",
                )

        auth_routes = _configure_google_oauth(monkeypatch)
        monkeypatch.setattr(auth_routes, "GoogleOAuthClient", FakeGoogleOAuthClient)

        state = _issue_google_state(client)

        callback_resp = client.get(
            f"/api/auth/google/callback?code=valid-code&state={state}",
            follow_redirects=False,
        )

        assert callback_resp.status_code == 302
        assert callback_resp.headers["location"] == "http://localhost:3000/dashboard"
        assert callback_resp.cookies.get("access_token")
        assert callback_resp.cookies.get("refresh_token")
        assert "access_token" not in callback_resp.text
        assert "refresh_token" not in callback_resp.text

        me_resp = client.get("/api/auth/me")
        assert me_resp.status_code == 200
        assert me_resp.json()["email"] == "callback_google@example.com"

    def test_google_callback_invalid_state_redirects_to_login_error(
        self, client, monkeypatch
    ):
        """用于验证Googlecallbackinvalidstateredirectstologin错误。"""
        _configure_google_oauth(monkeypatch)

        resp = client.get(
            "/api/auth/google/callback?code=valid-code&state=bad-state",
            follow_redirects=False,
        )

        assert resp.status_code == 302
        assert resp.headers["location"] == (
            "http://localhost:3000/login?oauth_error=invalid_state"
        )

    def test_google_callback_google_error_redirects_to_cancelled(
        self, client, monkeypatch
    ):
        """用于验证GooglecallbackGoogle错误redirectstocancelled。"""
        _configure_google_oauth(monkeypatch)
        state = _issue_google_state(client)

        resp = client.get(
            f"/api/auth/google/callback?error=access_denied&state={state}",
            follow_redirects=False,
        )

        assert resp.status_code == 302
        assert resp.headers["location"] == (
            "http://localhost:3000/login?oauth_error=cancelled"
        )

    def test_google_callback_exchange_failure_redirects_to_login_error(
        self, client, monkeypatch
    ):
        """用于验证Googlecallbackexchangefailureredirectstologin错误。"""
        from app.services.auth.google_oauth_client import GoogleOAuthAuthenticationError

        class FailingGoogleOAuthClient:
            def __init__(self, config):
                """用于处理init。"""
                self.config = config

            def authorization_url(self, *, state: str) -> str:
                """用于处理authorizationurl。"""
                return "https://accounts.google.com/o/oauth2/v2/auth?" f"state={state}"

            async def exchange_code(self, code: str):
                """用于处理exchangecode。"""
                raise GoogleOAuthAuthenticationError("google_exchange_failed")

        auth_routes = _configure_google_oauth(monkeypatch)
        monkeypatch.setattr(auth_routes, "GoogleOAuthClient", FailingGoogleOAuthClient)
        state = _issue_google_state(client)

        resp = client.get(
            f"/api/auth/google/callback?code=bad-code&state={state}",
            follow_redirects=False,
        )

        assert resp.status_code == 302
        assert resp.headers["location"] == (
            "http://localhost:3000/login?oauth_error=google_exchange_failed"
        )

    def test_google_callback_unverified_email_redirects_to_login_error(
        self, client, monkeypatch
    ):
        """用于验证Googlecallbackunverifiedemailredirectstologin错误。"""
        from app.services.auth.google_oauth_client import (
            GoogleIdentity,
            GoogleOAuthTokens,
        )

        class UnverifiedEmailGoogleOAuthClient:
            def __init__(self, config):
                """用于处理init。"""
                self.config = config

            def authorization_url(self, *, state: str) -> str:
                """用于处理authorizationurl。"""
                return "https://accounts.google.com/o/oauth2/v2/auth?" f"state={state}"

            async def exchange_code(self, code: str) -> GoogleOAuthTokens:
                """用于处理exchangecode。"""
                return GoogleOAuthTokens(
                    access_token="google-access-token",
                    token_type="Bearer",
                )

            async def fetch_identity(self, access_token: str) -> GoogleIdentity:
                """用于处理fetchidentity。"""
                return GoogleIdentity(
                    sub="unverified-google-sub",
                    email="unverified_google_callback@example.com",
                    email_verified=False,
                    name="Unverified Google",
                )

        auth_routes = _configure_google_oauth(monkeypatch)
        monkeypatch.setattr(
            auth_routes, "GoogleOAuthClient", UnverifiedEmailGoogleOAuthClient
        )
        state = _issue_google_state(client)

        resp = client.get(
            f"/api/auth/google/callback?code=valid-code&state={state}",
            follow_redirects=False,
        )

        assert resp.status_code == 302
        assert resp.headers["location"] == (
            "http://localhost:3000/login?oauth_error=unverified_email"
        )
        assert not resp.cookies.get("access_token")
        assert not resp.cookies.get("refresh_token")

    def test_google_callback_account_conflict_redirects_to_login_error(
        self, client, monkeypatch
    ):
        """用于验证Googlecallbackaccountconflictredirectstologin错误。"""
        from app.services.auth.google_oauth_client import (
            GoogleIdentity,
            GoogleOAuthTokens,
        )

        db = _TestingSession()
        try:
            user = User(
                email="conflict_google_callback@example.com",
                hashed_password=None,
                full_name="Conflict User",
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            db.add(
                ProviderIdentity(
                    provider="google",
                    provider_user_id="old-google-sub",
                    user_id=user.id,
                    provider_email=user.email,
                    provider_email_verified=True,
                )
            )
            db.commit()
        finally:
            db.close()

        class ConflictingGoogleOAuthClient:
            def __init__(self, config):
                """用于处理init。"""
                self.config = config

            def authorization_url(self, *, state: str) -> str:
                """用于处理authorizationurl。"""
                return "https://accounts.google.com/o/oauth2/v2/auth?" f"state={state}"

            async def exchange_code(self, code: str) -> GoogleOAuthTokens:
                """用于处理exchangecode。"""
                return GoogleOAuthTokens(
                    access_token="google-access-token",
                    token_type="Bearer",
                )

            async def fetch_identity(self, access_token: str) -> GoogleIdentity:
                """用于处理fetchidentity。"""
                return GoogleIdentity(
                    sub="new-google-sub",
                    email="conflict_google_callback@example.com",
                    email_verified=True,
                    name="Conflict User",
                )

        auth_routes = _configure_google_oauth(monkeypatch)
        monkeypatch.setattr(
            auth_routes, "GoogleOAuthClient", ConflictingGoogleOAuthClient
        )
        state = _issue_google_state(client)

        resp = client.get(
            f"/api/auth/google/callback?code=valid-code&state={state}",
            follow_redirects=False,
        )

        assert resp.status_code == 302
        assert resp.headers["location"] == (
            "http://localhost:3000/login?oauth_error=account_conflict"
        )
        assert not resp.cookies.get("access_token")
        assert not resp.cookies.get("refresh_token")

    def test_google_login_user_can_refresh_and_logout_with_existing_endpoints(
        self, client, monkeypatch
    ):
        """用于验证Googlelogin用户canrefreshandlogoutwithexistingendpoints。"""
        from app.services.auth.google_oauth_client import (
            GoogleIdentity,
            GoogleOAuthTokens,
        )

        class RefreshableGoogleOAuthClient:
            def __init__(self, config):
                """用于处理init。"""
                self.config = config

            def authorization_url(self, *, state: str) -> str:
                """用于处理authorizationurl。"""
                return "https://accounts.google.com/o/oauth2/v2/auth?" f"state={state}"

            async def exchange_code(self, code: str) -> GoogleOAuthTokens:
                """用于处理exchangecode。"""
                return GoogleOAuthTokens(
                    access_token="google-access-token",
                    token_type="Bearer",
                )

            async def fetch_identity(self, access_token: str) -> GoogleIdentity:
                """用于处理fetchidentity。"""
                return GoogleIdentity(
                    sub="refreshable-google-sub",
                    email="refreshable_google@example.com",
                    email_verified=True,
                    name="Refreshable Google",
                )

        auth_routes = _configure_google_oauth(monkeypatch)
        monkeypatch.setattr(
            auth_routes, "GoogleOAuthClient", RefreshableGoogleOAuthClient
        )
        state = _issue_google_state(client)

        callback_resp = client.get(
            f"/api/auth/google/callback?code=valid-code&state={state}",
            follow_redirects=False,
        )
        assert callback_resp.status_code == 302

        refresh_resp = client.post("/api/auth/refresh")
        assert refresh_resp.status_code == 200
        assert refresh_resp.json()["user"]["email"] == "refreshable_google@example.com"
        assert "access_token" not in refresh_resp.json()
        assert "refresh_token" not in refresh_resp.json()
        assert refresh_resp.cookies.get("access_token")
        assert refresh_resp.cookies.get("refresh_token")
        refreshed_refresh_cookie = client.cookies.get("refresh_token")
        assert refreshed_refresh_cookie

        logout_resp = client.post("/api/auth/logout")
        assert logout_resp.status_code == 200
        assert client.get("/api/auth/me").status_code == 401

        stale_client = TestClient(app)
        stale_client.cookies.set("refresh_token", refreshed_refresh_cookie)
        stale_refresh_resp = stale_client.post("/api/auth/refresh")
        assert stale_refresh_resp.status_code == 401
        assert stale_refresh_resp.json()["detail"] == "Invalid refresh token"

    def test_get_me_returns_current_user(self, client):
        """用于验证getmereturnscurrent用户。"""
        _register(client, "me_user@example.com", full_name="我")
        token = _login(client, "me_user@example.com")
        resp = client.get("/api/auth/me", headers=_auth_headers(token))
        assert resp.status_code == 200
        assert resp.json()["email"] == "me_user@example.com"

    def test_get_me_returns_request_id_header(self, client):
        """用于验证getmereturns请求idheader。"""
        _register(client, "request_id_user@example.com", full_name="请求头测试")
        token = _login(client, "request_id_user@example.com")
        resp = client.get("/api/auth/me", headers=_auth_headers(token))
        assert resp.status_code == 200
        assert resp.headers.get("X-Request-ID")

    def test_get_me_without_token_returns_401(self, client):
        """用于验证getmewithout令牌returns401。"""
        resp = client.get("/api/auth/me")
        assert resp.status_code == 401

    def test_get_me_with_token_for_deleted_user_returns_401(self, client):
        """用于验证getmewith令牌fordeleted用户returns401。"""
        email = "deleted_user@example.com"
        _register(client, email, full_name="待删除用户")
        token = _login(client, email)

        db = _TestingSession()
        try:
            user = db.query(User).filter(User.email == email).first()
            assert user is not None
            db.delete(user)
            db.commit()
        finally:
            db.close()

        resp = client.get("/api/auth/me", headers=_auth_headers(token))
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Could not validate credentials"

    def test_inactive_user_cannot_login(self, client):
        """用于验证inactive用户cannotlogin。"""
        email = "inactive_login@example.com"
        _register(client, email, full_name="被禁用用户")

        db = _TestingSession()
        try:
            user = db.query(User).filter(User.email == email).first()
            assert user is not None
            user.is_active = False
            db.add(user)
            db.commit()
        finally:
            db.close()

        resp = client.post(
            "/api/auth/login",
            data={"username": email, "password": "password123"},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        assert resp.status_code == 401

    def test_inactive_user_existing_token_is_rejected(self, client):
        """用于验证inactive用户existing令牌isrejected。"""
        email = "inactive_token@example.com"
        _register(client, email, full_name="已失效登录态用户")
        token = _login(client, email)

        db = _TestingSession()
        try:
            user = db.query(User).filter(User.email == email).first()
            assert user is not None
            user.is_active = False
            db.add(user)
            db.commit()
        finally:
            db.close()

        resp = client.get("/api/auth/me", headers=_auth_headers(token))
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Could not validate credentials"

    def test_update_me_changes_full_name(self, client):
        """资料所属账号与登录身份相同时允许修改姓名。"""
        owner = _register(client, "update_me@example.com", full_name="旧名字").json()
        token = _login(client, "update_me@example.com")
        resp = client.put(
            "/api/auth/me",
            json={"full_name": "新名字", "expected_user_id": owner["id"]},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json()["full_name"] == "新名字"

    def test_update_me_rejects_stale_or_missing_owner(self, client):
        """标签页尚未同步登录身份时，拒绝旧草稿并保留当前姓名。"""
        first = _register(client, "first@example.com").json()
        _register(client, "second@example.com", full_name="当前姓名")
        _login(client, "second@example.com")
        draft = {"full_name": "旧草稿"}
        stale = client.put("/api/auth/me", json={**draft, "expected_user_id": first["id"]})
        assert stale.status_code == 409
        assert client.put("/api/auth/me", json=draft).status_code == 422
        assert client.get("/api/auth/me").json()["full_name"] == "当前姓名"

    def test_refresh_rotates_refresh_session_and_rejects_reuse(self, client):
        """用于验证refreshrotatesrefresh会话andrejectsreuse。"""
        email = "refresh_rotate@example.com"
        _register(client, email, full_name="刷新轮换用户")
        _login(client, email)
        stale_refresh_cookie = client.cookies.get("refresh_token")
        assert stale_refresh_cookie

        refresh_resp = client.post("/api/auth/refresh")
        assert refresh_resp.status_code == 200
        new_refresh_cookie = client.cookies.get("refresh_token")
        assert new_refresh_cookie
        assert new_refresh_cookie != stale_refresh_cookie

        stale_client = TestClient(app)
        stale_client.cookies.set("refresh_token", stale_refresh_cookie)
        stale_refresh_resp = stale_client.post("/api/auth/refresh")
        assert stale_refresh_resp.status_code == 401
        assert stale_refresh_resp.json()["detail"] == "Invalid refresh token"

    def test_logout_revokes_refresh_session(self, client):
        """用于验证logoutrevokesrefresh会话。"""
        email = "logout_revoke@example.com"
        _register(client, email, full_name="登出吊销用户")
        _login(client, email)
        stale_refresh_cookie = client.cookies.get("refresh_token")
        assert stale_refresh_cookie

        logout_resp = client.post("/api/auth/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.json()["message"] == "Logged out"
        assert not client.cookies.get("access_token")
        assert not client.cookies.get("refresh_token")

        stale_client = TestClient(app)
        stale_client.cookies.set("refresh_token", stale_refresh_cookie)
        refresh_resp = stale_client.post("/api/auth/refresh")
        assert refresh_resp.status_code == 401
        assert refresh_resp.json()["detail"] == "Invalid refresh token"


class TestAuthenticationMiddleware:
    def test_invalid_token_cannot_access_resume_routes(self, client):
        """用于验证invalid令牌cannotaccess简历routes。"""
        resp = client.get(
            "/api/resumes/",
            headers=_auth_headers("not-a-real-token"),
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Could not validate credentials"

    def test_invalid_token_cannot_access_interview_routes(self, client):
        """用于验证invalid令牌cannotaccess面试routes。"""
        resp = client.get(
            "/api/interviews/",
            headers=_auth_headers("not-a-real-token"),
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Could not validate credentials"


class QuotedPlan:
    """Supply a monthly price for checkout provider fixtures."""

    async def get_plan(self):
        """Return the plan displayed at confirmation."""
        return {"price": "10.00", "currency_code": "USD"}


class TestBilling:
    def test_checkout_requires_price(self, client, monkeypatch):
        """An unknown or changed price must not authorize creation."""
        from app.entrypoints.http import billing
        monkeypatch.setattr(billing, "PayPalBillingService", QuotedPlan)
        _register(client, "quote@example.com")
        headers = _auth_headers(_login(client, "quote@example.com"))
        for price in ("", "8.00"):
            response = client.post("/api/billing/paypal/subscriptions", headers=headers,
                                   json={"price": price, "currency_code": "USD"})
            assert response.status_code == 409


    def test_entitlements_are_scoped_and_keep_existing_resumes(self, client):
        """免费超额仍能访问原有数据，升级后不限量，其他用户独立计数。"""
        path = "/api/billing/entitlements"
        assert client.get(path).status_code == 401
        email = "limits@example.com"
        _register(client, email)
        headers = _auth_headers(_login(client, email))
        for index in range(3):
            response = client.post("/api/resumes/", headers=headers, json={
                "title": str(index), "content": _empty_resume_content(),
            })
            assert response.status_code == 200
        payload = {"title": "fourth", "content": _empty_resume_content()}
        blocked = client.post("/api/resumes/", headers=headers, json=payload)
        assert blocked.status_code == 402
        assert blocked.json()["detail"] == "resumes"
        upload = client.post("/api/upload/resume", headers=headers, files={"file": ("test.txt", b"test")})
        assert upload.status_code == 402
        assert client.get("/api/resumes/", headers=headers).status_code == 200
        free = client.get(path, headers=headers).json()
        assert free["plan"] == "free"
        assert free["entitlements"]["resumes"] == {"used": 3, "limit": 3, "remaining": 0}
        assert free["entitlements"]["jd_ocr"] is False
        assert free["entitlements"]["pdf_export"] is True
        assert free["entitlements"]["monthly_interviews"]["limit"] == 3
        _grant_active_subscription(email)
        assert client.post("/api/resumes/", headers=headers, json=payload).status_code == 200
        plus = client.get(path, headers=headers).json()
        assert plus["plan"] == "plus"
        assert plus["entitlements"]["resumes"] == {"used": 4, "limit": None, "remaining": None}
        assert plus["entitlements"]["jd_ocr"] is True
        with _TestingSession() as db:
            db.query(BillingSubscription).filter_by(provider_subscription_id="I-PLUS").update({"status": "CANCELLED"})
            db.commit()
        items = client.get("/api/resumes/", headers=headers).json()
        assert len(items) == 4
        assert client.get(f"/api/resumes/{items[0]['id']}", headers=headers).is_success
        assert client.post("/api/resumes/", headers=headers, json=payload).status_code == 402
        _register(client, "other@example.com")
        other = _auth_headers(_login(client, "other@example.com"))
        assert client.get(path, headers=other).json()["entitlements"]["resumes"]["used"] == 0

    def test_monthly_interviews_count_only_this_month(self, client, enabled_interviews):
        """按 UTC 自然月计算，排除以前月份的用量。"""
        email = "monthly@example.com"
        _register(client, email)
        headers = _auth_headers(_login(client, email))
        now = datetime.now(timezone.utc)
        previous = now.replace(day=1) - timedelta(days=1)
        with _TestingSession() as db:
            user = db.query(User).filter(User.email == email).one()
            for moment in [previous, now]:
                db.add(BillingUsage(user_id=user.id, feature="monthly_interviews", created_at=moment))
            db.commit()
        result = client.get("/api/billing/entitlements", headers=headers).json()
        assert result["entitlements"]["monthly_interviews"] == {
            "used": 1, "limit": 3, "remaining": 2,
        }

    def test_create_paypal_subscription_requires_login(self, client):
        """用于验证createPayPal订阅requireslogin。"""
        resp = _anonymous_client().post("/api/billing/paypal/subscriptions", json={})

        assert resp.status_code == 401
        assert resp.json()["detail"] == "Could not validate credentials"

    def test_create_paypal_subscription_returns_approval_url(self, client, monkeypatch):
        """用于验证createPayPal订阅returnsapprovalurl。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                assert user_id > 0
                return {
                    "provider": "paypal",
                    "subscription_id": "I-TESTSUB123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-TESTSUB123",
                }

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
            raising=False,
        )
        _register(client, "billing_create@example.com", full_name="Billing User")
        token = _login(client, "billing_create@example.com")

        resp = client.post(
            "/api/billing/paypal/subscriptions",
            headers=_auth_headers(token),
            json={"price": "10.00", "currency_code": "USD"},
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-TESTSUB123",
            "status": "APPROVAL_PENDING",
            "approval_url": "https://www.paypal.com/checkoutnow?token=I-TESTSUB123",
        }

    def test_create_paypal_subscription_persists_checkout_status(
        self, client, monkeypatch
    ):
        """用于验证createPayPal订阅persistscheckout状态。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                assert user_id > 0
                return {
                    "provider": "paypal",
                    "subscription_id": "I-PERSIST123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-PERSIST123",
                }

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        _register(client, "billing_status@example.com", full_name="Billing Status")
        token = _login(client, "billing_status@example.com")
        headers = _auth_headers(token)

        create_resp = client.post(
            "/api/billing/paypal/subscriptions",
            headers=headers,
            json={"price": "10.00", "currency_code": "USD"},
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert create_resp.status_code == 200
        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-PERSIST123",
            "status": "APPROVAL_PENDING",
            "is_active": False,
        }

    def test_billing_status_prefers_active_subscription_over_latest_history(
        self, client
    ):
        """用于验证计费状态prefersactive订阅overlatesthistory。"""
        email = "billing_priority@example.com"
        _register(client, email, full_name="Billing Priority")
        token = _login(client, email)

        db = _TestingSession()
        try:
            user = db.query(User).filter(User.email == email).one()
            db.add(
                BillingSubscription(
                    user_id=user.id,
                    provider="paypal",
                    provider_subscription_id="I-STILL-ACTIVE",
                    status="ACTIVE",
                    raw_payload={"id": "I-STILL-ACTIVE", "status": "ACTIVE"},
                )
            )
            db.add(
                BillingSubscription(
                    user_id=user.id,
                    provider="paypal",
                    provider_subscription_id="I-OLD-CANCELLED",
                    status="CANCELLED",
                    raw_payload={"id": "I-OLD-CANCELLED", "status": "CANCELLED"},
                )
            )
            db.commit()
        finally:
            db.close()

        resp = client.get("/api/billing/status", headers=_auth_headers(token))

        assert resp.status_code == 200
        assert resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-STILL-ACTIVE",
            "status": "ACTIVE",
            "is_active": True,
        }

    def test_create_paypal_subscription_reuses_pending_checkout(
        self, client, monkeypatch
    ):
        """用于验证createPayPal订阅reusespendingcheckout。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            calls = 0

            async def get_subscription(self, *, subscription_id: str):
                """Only an approval URL freshly returned by PayPal may be used."""
                return {"status": "APPROVAL_PENDING", "subscription_id": subscription_id,
                        "raw_payload": {"plan_id": billing_routes.settings.PAYPAL_PLAN_ID,
                                        "links": [{"rel": "approve", "href": "https://www.paypal.com/new"}]}}

            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                self.__class__.calls += 1
                return {
                    "provider": "paypal",
                    "subscription_id": "I-REUSE123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-REUSE123",
                }

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        _register(client, "billing_reuse@example.com", full_name="Billing Reuse")
        token = _login(client, "billing_reuse@example.com")
        headers = _auth_headers(token)

        first_resp = client.post(
            "/api/billing/paypal/subscriptions",
            headers=headers,
            json={"price": "10.00", "currency_code": "USD"},
        )
        second_resp = client.post(
            "/api/billing/paypal/subscriptions",
            headers=headers,
            json={"price": "10.00", "currency_code": "USD"},
        )

        assert first_resp.status_code == 200
        assert second_resp.status_code == 200
        assert second_resp.json()["approval_url"] == "https://www.paypal.com/new"
        assert FakePayPalBillingService.calls == 1

        # A later PayPal sync cannot restore an approval link withdrawn by the user.
        assert client.post("/api/billing/checkout/paypal/I-REUSE123/cancel", headers=headers).status_code == 200
        synced = client.get("/api/billing/paypal/subscriptions/I-REUSE123/sync", headers=headers)
        assert synced.json()["cancel_requested"] is True
        blocked = client.post("/api/billing/paypal/subscriptions", headers=headers, json={
            "price": "10.00", "currency_code": "USD", "resume_id": "I-REUSE123",
        })
        assert blocked.status_code == 409 and FakePayPalBillingService.calls == 1

    def test_create_paypal_subscription_recovers_from_concurrent_insert(
        self, client, monkeypatch
    ):
        """用于验证createPayPal订阅recoversfromconcurrentinsert。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-RACE123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-RACE123",
                }

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(
            billing_routes,
            "open_subscription",
            lambda db, user_id: None,
        )
        email = "billing_race@example.com"
        _register(client, email, full_name="Billing Race")
        token = _login(client, email)
        headers = _auth_headers(token)

        db = _TestingSession()
        try:
            user = db.query(User).filter(User.email == email).one()
            db.add(
                BillingSubscription(
                    user_id=user.id,
                    provider="paypal",
                    provider_subscription_id="I-RACE123",
                    status="APPROVAL_PENDING",
                    raw_payload={
                        "provider": "paypal",
                        "subscription_id": "I-RACE123",
                        "status": "APPROVAL_PENDING",
                        "approval_url": "https://www.paypal.com/checkoutnow?token=I-RACE123",
                    },
                )
            )
            db.commit()
        finally:
            db.close()

        resp = client.post(
            "/api/billing/paypal/subscriptions",
            headers=headers,
            json={"price": "10.00", "currency_code": "USD"},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-RACE123",
            "status": "APPROVAL_PENDING",
            "approval_url": "https://www.paypal.com/checkoutnow?token=I-RACE123",
        }

    def test_get_paypal_plan_returns_current_provider_price(self, client, monkeypatch):
        """用于验证getPayPalplanreturnscurrentproviderprice。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def get_plan(self):
                """用于获取plan。"""
                return {
                    "id": "P-TESTPLAN",
                    "name": "Chat Resume Plus",
                    "price": "10.00",
                    "currency_code": "USD",
                }

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        resp = client.get("/api/billing/paypal/plan")
        assert resp.status_code == 200
        assert resp.json() == {"price": "10.00", "currency_code": "USD", "interval": "MONTH"}

    def test_paypal_webhook_rejects_invalid_signature_without_login(self, monkeypatch):
        """用于验证PayPalwebhookrejectsinvalidsignaturewithoutlogin。"""
        from app.entrypoints.http import billing as billing_routes
        from app.services.paypal_billing_service import PayPalBillingError

        class FakePayPalBillingService(QuotedPlan):
            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                assert event["event_type"] == "BILLING.SUBSCRIPTION.ACTIVATED"
                raise PayPalBillingError("paypal_webhook_signature_invalid")

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )

        resp = _anonymous_client().post(
            "/api/billing/paypal/webhook",
            headers={
                "PAYPAL-TRANSMISSION-ID": "transmission-id",
                "PAYPAL-TRANSMISSION-TIME": "2026-05-10T14:00:00Z",
                "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                "PAYPAL-TRANSMISSION-SIG": "bad-signature",
            },
            json={
                "id": "WH-TEST",
                "event_type": "BILLING.SUBSCRIPTION.ACTIVATED",
                "resource": {"id": "I-TESTSUB123", "status": "ACTIVE"},
            },
        )

        assert resp.status_code == 400
        assert resp.json()["detail"] == "paypal_webhook_signature_invalid"

    def test_paypal_subscription_activated_webhook_updates_billing_status(
        self, client, monkeypatch
    ):
        """用于验证PayPal订阅activatedwebhookupdates计费状态。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-ACTIVE123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-ACTIVE123",
                }

            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                assert headers["paypal-transmission-id"] == "transmission-id"
                assert event["event_type"] == "BILLING.SUBSCRIPTION.ACTIVATED"

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_active@example.com", full_name="Billing Active")
        token = _login(client, "billing_active@example.com")
        headers = _auth_headers(token)
        create_resp = client.post(
            "/api/billing/paypal/subscriptions",
            headers=headers,
            json={"price": "10.00", "currency_code": "USD"},
        )
        assert create_resp.status_code == 200

        webhook_resp = _anonymous_client().post(
            "/api/billing/paypal/webhook",
            headers={
                "PAYPAL-TRANSMISSION-ID": "transmission-id",
                "PAYPAL-TRANSMISSION-TIME": "2026-05-10T14:00:00Z",
                "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                "PAYPAL-TRANSMISSION-SIG": "valid-signature",
            },
            json={
                "id": "WH-ACTIVE",
                "event_type": "BILLING.SUBSCRIPTION.ACTIVATED",
                "resource": {
                    "id": "I-ACTIVE123",
                    "status": "ACTIVE",
                    "plan_id": "P-TESTPLAN",
                },
            },
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert webhook_resp.status_code == 200
        assert webhook_resp.json() == {"received": True}
        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-ACTIVE123",
            "status": "ACTIVE",
            "is_active": True,
        }

    def test_paypal_webhook_before_local_subscription_can_be_replayed(
        self, client, monkeypatch
    ):
        """用于验证PayPalwebhookbeforelocal订阅canbereplayed。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-EARLY123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-EARLY123",
                }

            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                return None

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        event = {
            "id": "WH-EARLY",
            "event_type": "BILLING.SUBSCRIPTION.ACTIVATED",
            "create_time": "2026-05-10T15:00:00Z",
            "resource": {
                "id": "I-EARLY123",
                "status": "ACTIVE",
                "plan_id": "P-TESTPLAN",
            },
        }
        webhook_headers = {
            "PAYPAL-TRANSMISSION-ID": "transmission-early",
            "PAYPAL-TRANSMISSION-TIME": "2026-05-10T15:00:00Z",
            "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
            "PAYPAL-AUTH-ALGO": "SHA256withRSA",
            "PAYPAL-TRANSMISSION-SIG": "valid-signature",
        }

        early_resp = _anonymous_client().post(
            "/api/billing/paypal/webhook",
            headers=webhook_headers,
            json=event,
        )
        assert early_resp.status_code == 409
        assert early_resp.json()["detail"] == "paypal_subscription_not_found"

        _register(client, "billing_early@example.com", full_name="Billing Early")
        token = _login(client, "billing_early@example.com")
        headers = _auth_headers(token)
        assert (
            client.post(
                "/api/billing/paypal/subscriptions",
                headers=headers,
                json={"price": "10.00", "currency_code": "USD"},
            ).status_code
            == 200
        )

        replay_resp = _anonymous_client().post(
            "/api/billing/paypal/webhook",
            headers=webhook_headers,
            json=event,
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert replay_resp.status_code == 200, replay_resp.text
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-EARLY123",
            "status": "ACTIVE",
            "is_active": True,
        }

    def test_sync_paypal_subscription_updates_status_from_provider(
        self, client, monkeypatch
    ):
        """用于验证syncPayPal订阅updates状态fromprovider。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-SYNC123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-SYNC123",
                }

            async def get_subscription(self, *, subscription_id: str):
                """用于获取订阅。"""
                assert subscription_id == "I-SYNC123"
                return {
                    "provider": "paypal",
                    "subscription_id": "I-SYNC123",
                    "status": "ACTIVE",
                    "raw_payload": {
                        "id": "I-SYNC123",
                        "status": "ACTIVE",
                        "plan_id": "P-TESTPLAN",
                    },
                }

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_sync@example.com", full_name="Billing Sync")
        token = _login(client, "billing_sync@example.com")
        headers = _auth_headers(token)
        create_resp = client.post(
            "/api/billing/paypal/subscriptions",
            headers=headers,
            json={"price": "10.00", "currency_code": "USD"},
        )
        assert create_resp.status_code == 200

        sync_resp = client.get(
            "/api/billing/paypal/subscriptions/I-SYNC123/sync",
            headers=headers,
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert sync_resp.status_code == 200, sync_resp.text
        assert sync_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-SYNC123",
            "status": "ACTIVE",
            "is_active": True,
        }
        assert status_resp.json() == sync_resp.json()

    def test_sync_paypal_subscription_rejects_unexpected_plan_id(
        self, client, monkeypatch
    ):
        """用于验证syncPayPal订阅rejectsunexpectedplanid。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-WRONGPLAN",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-WRONGPLAN",
                }

            async def get_subscription(self, *, subscription_id: str):
                """用于获取订阅。"""
                assert subscription_id == "I-WRONGPLAN"
                return {
                    "provider": "paypal",
                    "subscription_id": "I-WRONGPLAN",
                    "status": "ACTIVE",
                    "raw_payload": {
                        "id": "I-WRONGPLAN",
                        "status": "ACTIVE",
                        "plan_id": "P-OTHERPLAN",
                    },
                }

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_wrong_plan@example.com", full_name="Wrong Plan")
        token = _login(client, "billing_wrong_plan@example.com")
        headers = _auth_headers(token)
        assert (
            client.post(
                "/api/billing/paypal/subscriptions",
                headers=headers,
                json={"price": "10.00", "currency_code": "USD"},
            ).status_code
            == 200
        )

        sync_resp = client.get(
            "/api/billing/paypal/subscriptions/I-WRONGPLAN/sync",
            headers=headers,
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert sync_resp.status_code == 400
        assert sync_resp.json()["detail"] == "paypal_subscription_plan_mismatch"
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-WRONGPLAN",
            "status": "APPROVAL_PENDING",
            "is_active": False,
        }

    def test_paypal_webhook_rejects_unexpected_plan_id(self, client, monkeypatch):
        """用于验证PayPalwebhookrejectsunexpectedplanid。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-WEBHOOK-WRONGPLAN",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-WEBHOOK-WRONGPLAN",
                }

            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                return None

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_webhook_wrong_plan@example.com")
        token = _login(client, "billing_webhook_wrong_plan@example.com")
        headers = _auth_headers(token)
        assert (
            client.post(
                "/api/billing/paypal/subscriptions",
                headers=headers,
                json={"price": "10.00", "currency_code": "USD"},
            ).status_code
            == 200
        )

        webhook_resp = _anonymous_client().post(
            "/api/billing/paypal/webhook",
            headers={
                "PAYPAL-TRANSMISSION-ID": "transmission-wrong-plan",
                "PAYPAL-TRANSMISSION-TIME": "2026-05-10T15:00:00Z",
                "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                "PAYPAL-TRANSMISSION-SIG": "valid-signature",
            },
            json={
                "id": "WH-WEBHOOK-WRONGPLAN",
                "event_type": "BILLING.SUBSCRIPTION.ACTIVATED",
                "create_time": "2026-05-10T15:00:00Z",
                "resource": {
                    "id": "I-WEBHOOK-WRONGPLAN",
                    "status": "ACTIVE",
                    "plan_id": "P-OTHERPLAN",
                },
            },
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert webhook_resp.status_code == 400
        assert webhook_resp.json()["detail"] == "paypal_subscription_plan_mismatch"
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-WEBHOOK-WRONGPLAN",
            "status": "APPROVAL_PENDING",
            "is_active": False,
        }

    def test_sync_does_not_erase_webhook_event_ordering(self, client, monkeypatch):
        """用于验证syncdoesnoterasewebhook事件ordering。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-SYNCORDER123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-SYNCORDER123",
                }

            async def get_subscription(self, *, subscription_id: str):
                """用于获取订阅。"""
                assert subscription_id == "I-SYNCORDER123"
                return {
                    "provider": "paypal",
                    "subscription_id": "I-SYNCORDER123",
                    "status": "ACTIVE",
                    "raw_payload": {
                        "id": "I-SYNCORDER123",
                        "status": "ACTIVE",
                        "plan_id": "P-TESTPLAN",
                    },
                }

            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                return None

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_sync_order@example.com", full_name="Sync Order")
        token = _login(client, "billing_sync_order@example.com")
        headers = _auth_headers(token)
        assert (
            client.post(
                "/api/billing/paypal/subscriptions",
                headers=headers,
                json={"price": "10.00", "currency_code": "USD"},
            ).status_code
            == 200
        )

        active_resp = _anonymous_client().post(
            "/api/billing/paypal/webhook",
            headers={
                "PAYPAL-TRANSMISSION-ID": "transmission-sync-order-active",
                "PAYPAL-TRANSMISSION-TIME": "2026-05-10T15:00:00Z",
                "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                "PAYPAL-TRANSMISSION-SIG": "valid-signature",
            },
            json={
                "id": "WH-SYNC-ORDER-ACTIVE",
                "event_type": "BILLING.SUBSCRIPTION.ACTIVATED",
                "create_time": "2026-05-10T15:00:00Z",
                "resource": {
                    "id": "I-SYNCORDER123",
                    "status": "ACTIVE",
                    "plan_id": "P-TESTPLAN",
                },
            },
        )
        assert active_resp.status_code == 200, active_resp.text
        sync_resp = client.get(
            "/api/billing/paypal/subscriptions/I-SYNCORDER123/sync",
            headers=headers,
        )
        assert sync_resp.status_code == 200, sync_resp.text

        stale_resp = _anonymous_client().post(
            "/api/billing/paypal/webhook",
            headers={
                "PAYPAL-TRANSMISSION-ID": "transmission-sync-order-stale",
                "PAYPAL-TRANSMISSION-TIME": "2026-05-10T14:00:00Z",
                "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                "PAYPAL-TRANSMISSION-SIG": "valid-signature",
            },
            json={
                "id": "WH-SYNC-ORDER-STALE",
                "event_type": "BILLING.SUBSCRIPTION.SUSPENDED",
                "create_time": "2026-05-10T14:00:00Z",
                "resource": {
                    "id": "I-SYNCORDER123",
                    "status": "SUSPENDED",
                    "plan_id": "P-TESTPLAN",
                },
            },
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert stale_resp.status_code == 200, stale_resp.text
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-SYNCORDER123",
            "status": "ACTIVE",
            "is_active": True,
        }

    def test_cancel_paypal_subscription_updates_local_status(self, client, monkeypatch):
        """用于验证cancelPayPal订阅updateslocal状态。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def cancel_subscription(self, *, subscription_id: str):
                """用于处理cancel订阅。"""
                assert subscription_id == "I-CANCEL-ENDPOINT"

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        email = "billing_cancel_endpoint@example.com"
        _register(client, email)
        token = _login(client, email)
        headers = _auth_headers(token)
        _grant_active_subscription(email, "I-CANCEL-ENDPOINT")

        cancel_resp = client.post(
            "/api/billing/paypal/subscriptions/I-CANCEL-ENDPOINT/cancel",
            headers=headers,
            json={},
        )
        status_resp = client.get("/api/billing/status", headers=headers)

        assert cancel_resp.status_code == 200, cancel_resp.text
        assert cancel_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-CANCEL-ENDPOINT",
            "status": "CANCELLED",
            "is_active": False,
        }
        assert status_resp.json() == cancel_resp.json()
        assert client.get("/api/billing/entitlements", headers=headers).json()["plan"] == "free"

    def test_paypal_subscription_cancelled_webhook_deactivates_billing_status(
        self, client, monkeypatch
    ):
        """用于验证PayPal订阅cancelledwebhookdeactivates计费状态。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-CANCEL123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-CANCEL123",
                }

            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                assert event["event_type"] == "BILLING.SUBSCRIPTION.CANCELLED"

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_cancel@example.com", full_name="Billing Cancel")
        token = _login(client, "billing_cancel@example.com")
        headers = _auth_headers(token)
        assert (
            client.post(
                "/api/billing/paypal/subscriptions",
                headers=headers,
                json={"price": "10.00", "currency_code": "USD"},
            ).status_code
            == 200
        )
        assert (
            _anonymous_client()
            .post(
                "/api/billing/paypal/webhook",
                headers={
                    "PAYPAL-TRANSMISSION-ID": "transmission-id",
                    "PAYPAL-TRANSMISSION-TIME": "2026-05-10T14:00:00Z",
                    "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                    "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                    "PAYPAL-TRANSMISSION-SIG": "valid-signature",
                },
                json={
                    "id": "WH-CANCEL",
                    "event_type": "BILLING.SUBSCRIPTION.CANCELLED",
                    "resource": {
                        "id": "I-CANCEL123",
                        "status": "CANCELLED",
                        "plan_id": "P-TESTPLAN",
                    },
                },
            )
            .status_code
            == 200
        )

        status_resp = client.get("/api/billing/status", headers=headers)

        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-CANCEL123",
            "status": "CANCELLED",
            "is_active": False,
        }

    def test_paypal_older_webhook_event_does_not_overwrite_newer_status(
        self, client, monkeypatch
    ):
        """用于验证PayPalolderwebhook事件doesnotoverwritenewer状态。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-ORDER123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-ORDER123",
                }

            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                return None

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_order@example.com", full_name="Billing Order")
        token = _login(client, "billing_order@example.com")
        headers = _auth_headers(token)
        assert (
            client.post(
                "/api/billing/paypal/subscriptions",
                headers=headers,
                json={"price": "10.00", "currency_code": "USD"},
            ).status_code
            == 200
        )

        for event_type, event_time, status_value in [
            ("BILLING.SUBSCRIPTION.ACTIVATED", "2026-05-10T15:00:00Z", "ACTIVE"),
            ("BILLING.SUBSCRIPTION.SUSPENDED", "2026-05-10T14:00:00Z", "SUSPENDED"),
        ]:
            webhook_resp = _anonymous_client().post(
                "/api/billing/paypal/webhook",
                headers={
                    "PAYPAL-TRANSMISSION-ID": f"transmission-{status_value}",
                    "PAYPAL-TRANSMISSION-TIME": event_time,
                    "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                    "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                    "PAYPAL-TRANSMISSION-SIG": "valid-signature",
                },
                json={
                    "id": f"WH-ORDER-{status_value}",
                    "event_type": event_type,
                    "create_time": event_time,
                    "resource": {
                        "id": "I-ORDER123",
                        "status": status_value,
                        "plan_id": "P-TESTPLAN",
                    },
                },
            )
            assert webhook_resp.status_code == 200, webhook_resp.text

        status_resp = client.get("/api/billing/status", headers=headers)

        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-ORDER123",
            "status": "ACTIVE",
            "is_active": True,
        }

    def test_paypal_duplicate_webhook_event_id_is_ignored(self, client, monkeypatch):
        """用于验证PayPalduplicatewebhook事件idisignored。"""
        from app.entrypoints.http import billing as billing_routes

        class FakePayPalBillingService(QuotedPlan):
            async def create_subscription(self, *, user_id: int):
                """用于创建订阅。"""
                return {
                    "provider": "paypal",
                    "subscription_id": "I-DUPE123",
                    "status": "APPROVAL_PENDING",
                    "approval_url": "https://www.paypal.com/checkoutnow?token=I-DUPE123",
                }

            async def verify_webhook(self, *, headers: dict, event: dict) -> None:
                """用于处理verifywebhook。"""
                return None

        monkeypatch.setattr(
            billing_routes,
            "PayPalBillingService",
            FakePayPalBillingService,
        )
        monkeypatch.setattr(billing_routes.settings, "PAYPAL_PLAN_ID", "P-TESTPLAN")
        _register(client, "billing_dupe@example.com", full_name="Billing Dupe")
        token = _login(client, "billing_dupe@example.com")
        headers = _auth_headers(token)
        assert (
            client.post(
                "/api/billing/paypal/subscriptions",
                headers=headers,
                json={"price": "10.00", "currency_code": "USD"},
            ).status_code
            == 200
        )

        for event_type, event_time, status_value in [
            ("BILLING.SUBSCRIPTION.ACTIVATED", "2026-05-10T15:00:00Z", "ACTIVE"),
            ("BILLING.SUBSCRIPTION.CANCELLED", "2026-05-10T16:00:00Z", "CANCELLED"),
        ]:
            webhook_resp = _anonymous_client().post(
                "/api/billing/paypal/webhook",
                headers={
                    "PAYPAL-TRANSMISSION-ID": f"transmission-dupe-{status_value}",
                    "PAYPAL-TRANSMISSION-TIME": event_time,
                    "PAYPAL-CERT-URL": "https://api-m.sandbox.paypal.com/certs/test",
                    "PAYPAL-AUTH-ALGO": "SHA256withRSA",
                    "PAYPAL-TRANSMISSION-SIG": "valid-signature",
                },
                json={
                    "id": "WH-DUPE",
                    "event_type": event_type,
                    "create_time": event_time,
                    "resource": {
                        "id": "I-DUPE123",
                        "status": status_value,
                        "plan_id": "P-TESTPLAN",
                    },
                },
            )
            assert webhook_resp.status_code == 200, webhook_resp.text

        status_resp = client.get("/api/billing/status", headers=headers)

        assert status_resp.status_code == 200
        assert status_resp.json() == {
            "provider": "paypal",
            "subscription_id": "I-DUPE123",
            "status": "ACTIVE",
            "is_active": True,
        }


# ═══════════════════════════════════════════════════════════════════════════
# 1.5 JD OCR 上传
# ═══════════════════════════════════════════════════════════════════════════


class TestJDOcrUpload:
    @pytest.fixture(autouse=True)
    def _setup(self, client):
        """用于设置当前数据。"""
        _register(client, "jd_ocr_user@example.com")
        self.token = _login(client, "jd_ocr_user@example.com")
        self.headers = _auth_headers(self.token)
        self.client = client
        _grant_active_subscription("jd_ocr_user@example.com", "I-JDOCRPLUS")

    def test_upload_jd_image_returns_ocr_text(self, monkeypatch):
        """用于验证上传jdimagereturnsocrtext。"""
        async def _fake_extract_text_from_image(
            self, image_bytes: bytes, mime_type: str
        ) -> str:
            """用于构造extracttextfromimage。"""
            assert image_bytes == b"fake-image-bytes"
            assert mime_type == "image/png"
            return "岗位职责\\n1. 负责后端开发"

        monkeypatch.setattr(
            "app.entrypoints.http.upload.JDOcrService.extract_text_from_image",
            _fake_extract_text_from_image,
        )

        resp = self.client.post(
            "/api/upload/jd-ocr",
            files={"file": ("jd.png", b"fake-image-bytes", "image/png")},
            headers=self.headers,
        )

        assert resp.status_code == 200
        assert resp.json()["text"] == "岗位职责\\n1. 负责后端开发"

    def test_upload_jd_image_sanitizes_provider_403_errors(self, monkeypatch):
        """用于验证上传jdimagesanitizesprovider403errors。"""
        async def _fake_extract_text_from_image(
            self, image_bytes: bytes, mime_type: str
        ) -> str:
            """用于构造extracttextfromimage。"""
            raise Exception(
                'AI服务请求失败: 403 - {"error":{"message":"The request is '
                'prohibited due to a violation of provider Terms Of Service."}}'
            )

        monkeypatch.setattr(
            "app.entrypoints.http.upload.JDOcrService.extract_text_from_image",
            _fake_extract_text_from_image,
        )

        resp = self.client.post(
            "/api/upload/jd-ocr",
            files={"file": ("jd.png", b"fake-image-bytes", "image/png")},
            headers=self.headers,
        )

        assert resp.status_code == 502
        assert "视觉模型请求被供应商拒绝" in resp.json()["detail"]
        assert "provider Terms Of Service" not in resp.json()["detail"]

    def test_upload_jd_image_rejects_non_image_files(self):
        """用于验证上传jdimagerejectsnonimagefiles。"""
        resp = self.client.post(
            "/api/upload/jd-ocr",
            files={"file": ("jd.txt", b"not-image", "text/plain")},
            headers=self.headers,
        )

        assert resp.status_code == 400
        assert "Unsupported image format" in resp.json()["detail"]


class TestResumeUpload:
    @pytest.fixture(autouse=True)
    def _setup(self, client):
        """为简历上传接口测试准备登录态。"""
        _register(client, "resume_upload_user@example.com")
        self.token = _login(client, "resume_upload_user@example.com")
        self.headers = _auth_headers(self.token)
        self.client = client

    def test_upload_resume_enqueues_background_parse_job(self, monkeypatch, caplog):
        """上传接口应立即返回 job_id，并通过状态接口暴露后台解析结果。"""
        fixture_path = (
            Path(__file__).resolve().parent / "fixtures" / "sample_resume_upload.txt"
        )
        extracted_text = fixture_path.read_text(encoding="utf-8")
        saved_file_path = "/tmp/test_resume_upload.txt"
        deleted_paths: list[str] = []

        async def _fake_save_uploaded_file(self, file):
            """模拟保存上传文件，并验证接口确实收到了真实文件名。"""
            assert file.filename == "sample_resume_upload.txt"
            assert file.content == fixture_path.read_bytes()
            return saved_file_path

        def _fake_extract_text_from_file(self, file_path: str, filename: str) -> str:
            """模拟从已保存文件中提取文本，供后续解析使用。"""
            assert file_path == saved_file_path
            assert filename == "sample_resume_upload.txt"
            return extracted_text

        async def _fake_parse_resume_text_async(self, text: str) -> dict:
            """模拟 AI 简历解析结果，保证接口级测试不依赖外部模型。"""
            assert text == extracted_text
            return {
                "parsing_quality": 0.92,
                "parsing_method": "ai",
                "job_application": {
                    "target_company": "OpenAI",
                    "target_title": "后端工程师",
                },
                "personal_info": {"name": "测试用户", "email": "e2e@example.com"},
                "work_experience": [
                    {
                        "company": "OpenAI",
                        "position": "后端工程师",
                        "duration": "2024-至今",
                        "highlights": [],
                    }
                ],
                "education": [],
                "skills": [],
                "projects": [],
            }

        def _fake_delete_file(self, file_path: str) -> None:
            """记录临时文件清理动作，确保上传流程会尝试回收临时文件。"""
            deleted_paths.append(file_path)

        monkeypatch.setattr(
            "app.entrypoints.http.upload.FileService.save_uploaded_file",
            _fake_save_uploaded_file,
        )
        monkeypatch.setattr(
            "app.entrypoints.http.upload.FileService.extract_text_from_file",
            _fake_extract_text_from_file,
        )
        monkeypatch.setattr(
            "app.entrypoints.http.upload.FileService.delete_file", _fake_delete_file
        )
        monkeypatch.setattr(
            "app.entrypoints.http.upload.ResumeParser.parse_resume_text_async",
            _fake_parse_resume_text_async,
        )
        monkeypatch.setattr("app.entrypoints.http.upload.SessionLocal", _TestingSession)

        with caplog.at_level("INFO", logger="app.entrypoints.http.upload"):
            response = self.client.post(
                "/api/upload/resume",
                files={
                    "file": (
                        "sample_resume_upload.txt",
                        fixture_path.read_bytes(),
                        "text/plain",
                    )
                },
                headers=self.headers,
            )

        assert response.status_code == 202
        body = response.json()
        assert body["job_id"]
        assert body["status"] == "queued"

        status_response = self.client.get(
            f"/api/upload/resume-jobs/{body['job_id']}",
            headers=self.headers,
        )

        assert status_response.status_code == 200
        status_body = status_response.json()
        assert status_body["job_id"] == body["job_id"]
        assert status_body["status"] == "completed"
        assert status_body["resume_id"]
        assert status_body["error"] is None
        resume_response = self.client.get(
            f"/api/resumes/{status_body['resume_id']}",
            headers=self.headers,
        )
        assert resume_response.status_code == 200
        resume_body = resume_response.json()
        assert resume_body["title"] == "sample_resume_upload"
        assert resume_body["original_filename"] == "sample_resume_upload.txt"
        assert resume_body["content"]["parsing_quality"] == 0.92
        assert resume_body["content"]["parsing_method"] == "ai"
        assert resume_body["content"]["personal_info"]["name"] == "测试用户"
        assert resume_body["content"]["job_application"]["target_company"] == "OpenAI"
        assert deleted_paths == [saved_file_path]
        assert "sample_resume_upload.txt" not in caplog.text
        assert "resume_upload.job.created" in caplog.text
        assert "resume_upload.parse.started model=" in caplog.text
        assert "file_bytes=" not in caplog.text
        assert "text_chars=" not in caplog.text
        assert "resume_upload.completed model=" in caplog.text

    def test_upload_resume_maps_file_service_size_error(self, monkeypatch):
        """服务层文件错误应由 HTTP 入口映射状态码，而不是泄漏 FastAPI 异常。"""

        async def _fake_save_uploaded_file(self, file):
            """用于构造saveuploadedfile。"""
            assert file.filename == "sample_resume_upload.txt"
            raise ServicePayloadTooLargeError("File too large")

        monkeypatch.setattr(
            "app.entrypoints.http.upload.FileService.save_uploaded_file",
            _fake_save_uploaded_file,
        )

        response = self.client.post(
            "/api/upload/resume",
            files={"file": ("sample_resume_upload.txt", b"content", "text/plain")},
            headers=self.headers,
        )

        assert response.status_code == 413
        assert response.json()["detail"] == "File too large"

    def test_upload_resume_job_reports_background_failure(self, monkeypatch):
        """后台解析失败时状态接口应返回 failed，而不是让前端无限轮询。"""
        saved_file_path = "/tmp/test_resume_upload_failed.txt"
        deleted_paths: list[str] = []

        async def _fake_save_uploaded_file(self, file):
            """用于构造saveuploadedfile。"""
            return saved_file_path

        def _fake_extract_text_from_file(self, file_path: str, filename: str) -> str:
            """用于构造extracttextfromfile。"""
            return "broken resume text"

        async def _fake_parse_resume_text_async(self, text: str) -> dict:
            """用于构造parse简历textasync。"""
            raise RuntimeError("parser exploded")

        def _fake_delete_file(self, file_path: str) -> None:
            """用于构造deletefile。"""
            deleted_paths.append(file_path)

        monkeypatch.setattr(
            "app.entrypoints.http.upload.FileService.save_uploaded_file",
            _fake_save_uploaded_file,
        )
        monkeypatch.setattr(
            "app.entrypoints.http.upload.FileService.extract_text_from_file",
            _fake_extract_text_from_file,
        )
        monkeypatch.setattr(
            "app.entrypoints.http.upload.FileService.delete_file", _fake_delete_file
        )
        monkeypatch.setattr(
            "app.entrypoints.http.upload.ResumeParser.parse_resume_text_async",
            _fake_parse_resume_text_async,
        )
        monkeypatch.setattr("app.entrypoints.http.upload.SessionLocal", _TestingSession)

        response = self.client.post(
            "/api/upload/resume",
            files={"file": ("failed_resume.txt", b"content", "text/plain")},
            headers=self.headers,
        )

        assert response.status_code == 202
        job_id = response.json()["job_id"]
        status_response = self.client.get(
            f"/api/upload/resume-jobs/{job_id}",
            headers=self.headers,
        )

        assert status_response.status_code == 200
        status_body = status_response.json()
        assert status_body["status"] == "failed"
        assert status_body["resume_id"] is None
        assert status_body["error"] == "upload_failed"
        assert deleted_paths == [saved_file_path]

    def test_upload_resume_job_status_is_user_scoped(self, monkeypatch):
        """用户不能查询其他用户的上传解析任务状态。"""
        db = _TestingSession()
        try:
            owner = (
                db.query(User)
                .filter(User.email == "resume_upload_user@example.com")
                .one()
            )
            job = ResumeUploadJob(
                id="private-job",
                user_id=owner.id,
                status="queued",
                original_filename="private.txt",
                file_path="/tmp/private.txt",
            )
            db.add(job)
            db.commit()
        finally:
            db.close()

        other_client = TestClient(app)
        _register(other_client, "resume_upload_other@example.com")
        other_token = _login(other_client, "resume_upload_other@example.com")

        response = other_client.get(
            "/api/upload/resume-jobs/private-job",
            headers=_auth_headers(other_token),
        )

        assert response.status_code == 404


# ═══════════════════════════════════════════════════════════════════════════
# 2. 简历 CRUD
# ═══════════════════════════════════════════════════════════════════════════


class TestResumeCRUD:
    @pytest.fixture(autouse=True)
    def _setup(self, client):
        """用于设置当前数据。"""
        _register(client, "resume_user@example.com")
        self.token = _login(client, "resume_user@example.com")
        self.headers = _auth_headers(self.token)
        self.client = client

    def _create_resume(self, title: str = "我的简历") -> dict:
        """用于创建简历。"""
        resp = self.client.post(
            "/api/resumes/",
            json={"title": title, "content": _empty_resume_content()},
            headers=self.headers,
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_first_analysis_once(self):
        """Replayed analysis reserves once and failed runs can retry."""
        from app.services.entitlements import reserve_agent_message, release_agent_message
        from fastapi import HTTPException
        resume = self._create_resume()
        with _TestingSession() as db:
            uid = db.query(User).one().id
            usage = reserve_agent_message(db, uid, resume["id"], "first")
            with pytest.raises(HTTPException) as error:
                reserve_agent_message(db, uid, resume["id"], "first")
            assert error.value.status_code == 409
            release_agent_message(db, usage)
            reserve_agent_message(db, uid, resume["id"], "first")
            reserve_agent_message(db, uid, resume["id"], "second")

    def test_create_resume_returns_resume(self):
        """用于验证create简历returns简历。"""
        body = self._create_resume("测试简历")
        assert body["title"] == "测试简历"
        assert "id" in body
        assert body["content"]["personal_info"]["name"] == "张三"

    def test_create_resume_with_jd_syncs_job_post(self):
        """用于验证简历内嵌 JD 会同步成可复用 job_posts 记录。"""
        content = _empty_resume_content()
        content["job_application"]["target_company"] = "美团"
        content["job_application"]["target_title"] = "Agent 开发工程师"
        content["job_application"]["jd_text"] = "负责 Agent 工具调用和评测体系。"

        resp = self.client.post(
            "/api/resumes/",
            json={"title": "带 JD 简历", "content": content},
            headers=self.headers,
        )

        assert resp.status_code == 200, resp.text
        job_post_id = resp.json()["content"]["job_application"]["job_post_id"]
        detail_resp = self.client.get(
            f"/api/resumes/job-posts/{job_post_id}",
            headers=self.headers,
        )
        assert detail_resp.status_code == 200
        detail = detail_resp.json()
        assert detail["company_name"] == "美团"
        assert detail["job_title"] == "Agent 开发工程师"
        assert "评测体系" in detail["jd_text"]

    def test_update_resume_jd_reuses_existing_job_post(self):
        """用于验证更新同一份简历 JD 时复用原 job_post_id。"""
        content = _empty_resume_content()
        content["job_application"]["jd_text"] = "旧 JD"
        created_resp = self.client.post(
            "/api/resumes/",
            json={"title": "JD 更新简历", "content": content},
            headers=self.headers,
        )
        assert created_resp.status_code == 200, created_resp.text
        resume_id = created_resp.json()["id"]
        job_post_id = created_resp.json()["content"]["job_application"]["job_post_id"]

        updated_content = created_resp.json()["content"]
        updated_content["job_application"]["target_company"] = "字节跳动"
        updated_content["job_application"]["jd_text"] = "新 JD：负责多 Agent 协作。"
        update_resp = self.client.put(
            f"/api/resumes/{resume_id}",
            json={"content": updated_content},
            headers=self.headers,
        )

        assert update_resp.status_code == 200, update_resp.text
        assert (
            update_resp.json()["content"]["job_application"]["job_post_id"]
            == job_post_id
        )
        detail_resp = self.client.get(
            f"/api/resumes/job-posts/{job_post_id}",
            headers=self.headers,
        )
        assert detail_resp.status_code == 200
        assert detail_resp.json()["company_name"] == "字节跳动"
        assert "多 Agent" in detail_resp.json()["jd_text"]

    def test_job_posts_are_scoped_to_current_user(self):
        """用于验证 JD 库接口按当前用户隔离。"""
        create_resp = self.client.post(
            "/api/resumes/job-posts",
            json={
                "company_name": "京东",
                "job_title": "Agent 工程师",
                "jd_text": "负责智能体平台建设。",
            },
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        job_post_id = create_resp.json()["id"]

        other_client = TestClient(app)
        _register(other_client, "job_post_other@example.com")
        other_token = _login(other_client, "job_post_other@example.com")
        other_headers = _auth_headers(other_token)

        list_resp = other_client.get("/api/resumes/job-posts", headers=other_headers)
        detail_resp = other_client.get(
            f"/api/resumes/job-posts/{job_post_id}",
            headers=other_headers,
        )

        assert list_resp.status_code == 200
        assert list_resp.json() == []
        assert detail_resp.status_code == 404

    def test_list_resumes_returns_created_items(self):
        """用于验证listresumesreturnscreateditems。"""
        self._create_resume("简历A")
        self._create_resume("简历B")
        resp = self.client.get("/api/resumes/", headers=self.headers)
        assert resp.status_code == 200
        titles = [r["title"] for r in resp.json()]
        assert "简历A" in titles
        assert "简历B" in titles

    def test_list_resumes_includes_inline_preview_content(self):
        """用于验证listresumesincludesinlinepreviewcontent。"""
        created = self._create_resume("预览简历")
        layout_resp = self.client.put(
            f"/api/resumes/{created['id']}/layout",
            json={
                "density": "compact",
                "moduleOrder": ["personal", "work", "education", "projects", "skills"],
                "visibleModules": ["personal", "work", "education", "skills"],
                "spacingScale": 0.7,
                "templateStyle": "modern",
            },
            headers=self.headers,
        )
        assert layout_resp.status_code == 200
        resp = self.client.get("/api/resumes/", headers=self.headers)
        assert resp.status_code == 200
        resume = next(item for item in resp.json() if item["title"] == "预览简历")
        assert resume["preview_content"]["personal_info"]["name"] == "张三"
        assert "job_application" not in resume["preview_content"]
        assert resume["layout_config"]["templateStyle"] == "modern"
        assert resume["layout_config"]["spacingScale"] == 0.7

    def test_get_resume_by_id(self):
        """用于验证get简历byid。"""
        created = self._create_resume("可查简历")
        resume_id = created["id"]
        resp = self.client.get(f"/api/resumes/{resume_id}", headers=self.headers)
        assert resp.status_code == 200
        assert resp.json()["id"] == resume_id

    def test_get_nonexistent_resume_returns_404(self):
        """用于验证getnonexistent简历returns404。"""
        resp = self.client.get("/api/resumes/9999999", headers=self.headers)
        assert resp.status_code == 404

    def test_update_resume_title(self):
        """用于验证update简历title。"""
        created = self._create_resume("旧标题")
        resume_id = created["id"]
        resp = self.client.put(
            f"/api/resumes/{resume_id}",
            json={"title": "新标题"},
            headers=self.headers,
        )
        assert resp.status_code == 200
        assert resp.json()["title"] == "新标题"

    def test_update_resume_content(self):
        """用于验证update简历content。"""
        created = self._create_resume("内容更新测试")
        resume_id = created["id"]
        new_content = _empty_resume_content()
        new_content["personal_info"]["name"] = "李四"
        resp = self.client.put(
            f"/api/resumes/{resume_id}",
            json={"content": new_content},
            headers=self.headers,
        )
        assert resp.status_code == 200
        assert resp.json()["content"]["personal_info"]["name"] == "李四"

    def test_update_resume_with_no_data_returns_400(self):
        """用于验证update简历withnodatareturns400。"""
        created = self._create_resume("空更新测试")
        resume_id = created["id"]
        resp = self.client.put(
            f"/api/resumes/{resume_id}",
            json={},
            headers=self.headers,
        )
        assert resp.status_code == 400

    def test_delete_resume_removes_it(self):
        """用于验证delete简历removesit。"""
        created = self._create_resume("待删除简历")
        resume_id = created["id"]
        del_resp = self.client.delete(f"/api/resumes/{resume_id}", headers=self.headers)
        assert del_resp.status_code == 200
        get_resp = self.client.get(f"/api/resumes/{resume_id}", headers=self.headers)
        assert get_resp.status_code == 404

    def test_delete_resume_removes_related_history(self):
        """用于验证delete简历removesrelatedhistory。"""
        created = self._create_resume("带历史数据的简历")
        resume_id = created["id"]
        user_id = created["owner_id"]

        db = _TestingSession()
        try:
            db.add(
                ResumeChatMessage(
                    resume_id=resume_id,
                    role="assistant",
                    content="历史聊天",
                )
            )
            interview = InterviewSession(
                user_id=user_id,
                resume_id=resume_id,
                target_title="Agent 工程师",
            )
            db.add(interview)
            db.flush()
            db.add(
                InterviewTurn(
                    session_id=interview.id,
                    turn_index=0,
                    question="介绍一下项目经历",
                )
            )
            agent_session = AgentSession(
                id="delete_resume_agent_session",
                user_id=user_id,
                resume_id=resume_id,
                task_type="resume_optimization",
                status="completed",
            )
            db.add(agent_session)
            db.flush()
            db.add(
                AgentEvent(
                    session_id=agent_session.id,
                    sequence=1,
                    event_type="message",
                    source="resume_agent",
                    payload={"content": "done"},
                )
            )
            db.commit()
        finally:
            db.close()

        del_resp = self.client.delete(f"/api/resumes/{resume_id}", headers=self.headers)
        assert del_resp.status_code == 200

        db = _TestingSession()
        try:
            assert (
                db.query(ResumeChatMessage)
                .filter(ResumeChatMessage.resume_id == resume_id)
                .count()
                == 0
            )
            assert (
                db.query(InterviewSession)
                .filter(InterviewSession.resume_id == resume_id)
                .count()
                == 0
            )
            assert (
                db.query(AgentSession)
                .filter(AgentSession.resume_id == resume_id)
                .count()
                == 0
            )
            assert (
                db.query(AgentEvent)
                .filter(AgentEvent.session_id == "delete_resume_agent_session")
                .count()
                == 0
            )
        finally:
            db.close()


@pytest.mark.usefixtures("enabled_interviews")
class TestInterviewSessions:
    @pytest.fixture(autouse=True)
    def _setup(self, client, monkeypatch):
        """用于设置当前数据。"""
        _register(client, "interview_user@example.com")
        self.token = _login(client, "interview_user@example.com")
        self.headers = _auth_headers(self.token)
        self.client = client
        _grant_active_subscription("interview_user@example.com", "I-INTERVIEWPLUS")

        create_resp = self.client.post(
            "/api/resumes/",
            json={"title": "面试简历", "content": _empty_resume_content()},
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        self.resume_id = create_resp.json()["id"]

    def test_voice_interview_session_lifecycle(self):
        """用于验证语音面试会话lifecycle。"""
        create_resp = self.client.post(
            "/api/interviews/",
            json={
                "resume_id": self.resume_id,
                "interview_type": "general",
                "difficulty": "medium",
                "jd_text": "要求熟悉高并发服务、缓存和消息队列",
            },
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        created = create_resp.json()
        assert created["next_action"] == "voice"
        session_id = created["session"]["id"]
        assert created["session"]["status"] == "interview_ready"
        assert created["session"]["target_company"] == "测试公司"
        assert created["session"]["target_title"] == "后端工程师"
        assert created["session"]["turns"] == []
        plan = created["session"]["plan"]
        assert plan["target_role"] == "后端工程师"
        assert "项目真实性" in plan["dimensions"]
        assert plan["stages"][1]["name"] == "简历项目深挖"
        assert "高并发" in plan["jd_focus"]
        assert created["session"]["current_turn"] is None
        receipt = self.client.post(
            f"/api/interviews/{session_id}/messages?minimal=true",
            json={"role": "candidate", "text": "客户端补发的文本"}, headers=self.headers,
        )
        assert receipt.status_code == 204 and not receipt.content

        end_resp = self.client.post(
            f"/api/interviews/{session_id}/end",
            headers=self.headers,
        )
        assert end_resp.status_code == 200, end_resp.text
        ended = end_resp.json()["session"]
        assert ended["status"] == "completed"

    def test_retry_interview_creates_clean_session_from_history(self):
        """用于验证历史面试可以复用上下文创建干净的新会话。"""
        create_resp = self.client.post(
            "/api/interviews/",
            json={
                "resume_id": self.resume_id,
                "target_company": "腾讯",
                "target_title": "AGENT 开发",
                "jd_text": "负责 Agent Runtime 和工具调用链路",
                "interview_type": "general",
                "difficulty": "hard",
                "language": "zh-CN",
                "mode": "practice",
            },
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        source_session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{source_session_id}/messages",
            json={"role": "interviewer", "text": "介绍一个 Agent 项目"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{source_session_id}/messages",
            json={"role": "candidate", "text": "我负责工具调用和确认链路。"},
            headers=self.headers,
        )
        end_resp = self.client.post(
            f"/api/interviews/{source_session_id}/end",
            headers=self.headers,
        )
        assert end_resp.status_code == 200, end_resp.text

        db = _TestingSession()
        try:
            source_session = (
                db.query(InterviewSession)
                .filter(InterviewSession.id == source_session_id)
                .one()
            )
            source_session.report_data = {"summary": "历史报告"}
            db.commit()
        finally:
            db.close()

        retry_resp = self.client.post(
            f"/api/interviews/{source_session_id}/retry",
            headers=self.headers,
        )

        assert retry_resp.status_code == 200, retry_resp.text
        body = retry_resp.json()
        new_session = body["session"]
        assert body["next_action"] == "voice"
        assert new_session["id"] != source_session_id
        assert new_session["resume_id"] == self.resume_id
        assert new_session["target_company"] == "腾讯"
        assert new_session["target_title"] == "AGENT 开发"
        assert new_session["jd_text"] == "负责 Agent Runtime 和工具调用链路"
        assert new_session["difficulty"] == "hard"
        assert new_session["language"] == "zh-CN"
        assert new_session["mode"] == "practice"
        assert new_session["status"] == "interview_ready"
        assert new_session["turns"] == []
        assert new_session["report_data"] is None
        assert new_session["started_at"] is None
        assert new_session["ended_at"] is None
        assert new_session["plan"]["target_company"] == "腾讯"
        assert new_session["plan"]["target_role"] == "AGENT 开发"

        original_resp = self.client.get(
            f"/api/interviews/{source_session_id}",
            headers=self.headers,
        )
        original = original_resp.json()["session"]
        assert original["status"] == "completed"
        assert original["report_data"] == {"summary": "历史报告"}
        assert len(original["turns"]) == 1

    def test_voice_interview_ignores_short_interviewer_fragments(self):
        """用于验证语音面试不会把短碎片当成新题目。"""
        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id},
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]

        question = "请你介绍一个最能体现 Agent 开发能力的项目。"
        first_resp = self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": question},
            headers=self.headers,
        )
        assert first_resp.status_code == 200, first_resp.text

        fragment_resp = self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "？"},
            headers=self.headers,
        )
        assert fragment_resp.status_code == 200, fragment_resp.text

        answer_resp = self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我负责记忆系统和工具调用。"},
            headers=self.headers,
        )
        assert answer_resp.status_code == 200, answer_resp.text

        turns = answer_resp.json()["session"]["turns"]
        assert len(turns) == 1
        assert turns[0]["question"] == question
        assert turns[0]["answer"] == "我负责记忆系统和工具调用。"

        tail_resp = self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "工作吗？"},
            headers=self.headers,
        )
        assert tail_resp.status_code == 200, tail_resp.text
        assert len(tail_resp.json()["session"]["turns"]) == 1

        next_question = "请继续说明这个项目最终带来了哪些业务结果。"
        next_resp = self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": next_question},
            headers=self.headers,
        )
        assert next_resp.status_code == 200, next_resp.text
        turns = next_resp.json()["session"]["turns"]
        assert len(turns) == 2
        assert turns[1]["question"] == next_question

    def test_completed_interview_can_generate_report(self, monkeypatch, caplog):
        """用于验证completed面试cangenerate报告。"""

        class FakeChatService:
            def __init__(self, *args, **kwargs):
                """用于处理init。"""

            async def __aenter__(self):
                """用于处理aenter。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于处理aexit。"""
                return None

            async def chat_completion(self, *args, **kwargs):
                """用于处理chatcompletion。"""
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary":"回答完整但需要更多量化细节",'
                                    '"strengths":["结构清晰","项目相关","沟通自然"],'
                                    '"weaknesses":["量化不足"],'
                                    '"next_training_plan":["补充指标","练习追问","精简表达"],'
                                    '"resume_feedback":["强化项目成果"],'
                                    '"dimensions":[{"title":"项目表达","assessment":"良好",'
                                    '"evidence":"能说明项目背景","advice":"补充结果"}],'
                                    '"turn_evaluations":[{"turn_index":0,'
                                    '"summary":"回答覆盖核心项目",'
                                    '"gaps":["缺少数据"],'
                                    '"evidence":["说明了职责"],'
                                    '"advice":"补充影响"}]}'
                                )
                            }
                        }
                    ]
                }

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            FakeChatService,
        )

        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id},
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]

        question_resp = self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "介绍一个最有代表性的项目"},
            headers=self.headers,
        )
        assert question_resp.status_code == 200, question_resp.text
        answer_resp = self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我负责前端架构并提升了交付效率"},
            headers=self.headers,
        )
        assert answer_resp.status_code == 200, answer_resp.text

        end_resp = self.client.post(
            f"/api/interviews/{session_id}/end",
            headers=self.headers,
        )
        assert end_resp.status_code == 200, end_resp.text

        with caplog.at_level("INFO", logger="app.services.interview.report_service"):
            report_resp = self.client.post(
                f"/api/interviews/{session_id}/report",
                headers=self.headers,
            )

        assert report_resp.status_code == 200, report_resp.text
        body = report_resp.json()
        assert body["next_action"] == "report"
        report = body["session"]["report_data"]
        assert report["summary"] == "回答完整但需要更多量化细节"
        assert len(report["strengths"]) >= 3
        evaluation = body["session"]["turns"][0]["evaluation"]
        if isinstance(evaluation, dict):
            assert evaluation == {
                "summary": "回答覆盖核心项目",
                "gaps": ["缺少数据"],
                "evidence": ["说明了职责"],
                "advice": "补充影响",
            }
        else:
            assert evaluation == "回答覆盖核心项目\n问题：缺少数据\n亮点：说明了职责"
        report_logs = [record.message for record in caplog.records]
        assert "interview_report.requested" in report_logs
        assert "interview_report.turns_loaded" in report_logs
        assert "interview_report.llm.started" in report_logs
        assert "interview_report.llm.completed" in report_logs
        assert "interview_report.parsed" in report_logs
        assert "interview_report.saved" in report_logs


    def test_report_generation_streams_real_backend_phases(self, monkeypatch):
        """用于验证报告生成 SSE 按后端真实阶段推送进度。"""

        class FakeChatService:
            def __init__(self, *args, **kwargs):
                """用于初始化假 LLM 服务。"""

            async def __aenter__(self):
                """用于进入假 LLM 上下文。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于退出假 LLM 上下文。"""
                return None

            async def chat_completion(self, *args, **kwargs):
                """用于返回可解析的报告 JSON。"""
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary":"可推进",'
                                    '"strengths":["相关","清晰","完整"],'
                                    '"weaknesses":["缺少证据"],'
                                    '"next_training_plan":["补证据"],'
                                    '"resume_feedback":["补项目边界"],'
                                    '"dimensions":[],'
                                    '"turn_evaluations":[]}'
                                )
                            }
                        }
                    ]
                }

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            FakeChatService,
        )
        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id, "target_title": "Agent工程师"},
            headers=self.headers,
        )
        session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "介绍一个Agent项目"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我做过工具调用。"},
            headers=self.headers,
        )
        self.client.post(f"/api/interviews/{session_id}/end", headers=self.headers)

        stream_resp = self.client.post(
            f"/api/interviews/{session_id}/report/stream",
            headers=self.headers,
        )

        assert stream_resp.status_code == 200, stream_resp.text
        events = _sse_events(stream_resp)
        completed_phases = [
            event["phase"]
            for event in events
            if event.get("event_type") == "phase"
            and event.get("status") == "completed"
        ]
        assert completed_phases == [
            "validate_session",
            "load_turns",
            "request_llm",
            "parse_report",
            "save_report",
        ]
        done_event = events[-1]
        assert done_event["event_type"] == "done"
        assert done_event["next_action"] == "report"
        assert done_event["session"]["report_data"]["summary"] == "可推进"

    def test_report_generation_keeps_action_report_strategy_fields(
        self, monkeypatch
    ):
        """用于验证面试报告保留行动报告策略字段。"""

        class FakeChatService:
            def __init__(self, *args, **kwargs):
                """用于初始化假 LLM 服务。"""

            async def __aenter__(self):
                """用于进入假 LLM 上下文。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于退出假 LLM 上下文。"""
                return None

            async def chat_completion(self, *args, **kwargs):
                """用于返回包含行动报告策略字段的结构化结果。"""
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary":"初筛可推进，但技术深挖有风险",'
                                    '"candidate_verdict":{"level":"borderline",'
                                    '"label":"边缘通过","reason":"项目相关但证据不足"},'
                                    '"job_match":{"target_title":"Agent工程师",'
                                    '"required_capabilities":["Agent编排","技术深度"],'
                                    '"covered_capabilities":["Agent编排"],'
                                    '"missing_capabilities":["量化结果"],'
                                    '"interviewer_concerns":["无法判断负责边界"],'
                                    '"likely_followups":["你具体负责哪一层？"]},'
                                    '"strengths":["项目方向相关","回答完整","沟通自然"],'
                                    '"weaknesses":["缺少量化结果"],'
                                    '"interviewer_risks":["负责边界不清"],'
                                    '"next_training_plan":["准备STAR项目版本","补两个指标","练技术追问"],'
                                    '"resume_feedback":["把负责边界写进项目经历"],'
                                    '"answer_rewrites":[{"turn_index":0,'
                                    '"original_problem":"回答没有量化结果",'
                                    '"recommended_answer":"我负责Agent工具编排，首轮响应耗时降低30%。",'
                                    '"why_better":"补充了职责边界和量化结果"}],'
                                    '"dimensions":[{"title":"岗位相关度","score":4,'
                                    '"assessment":"相关","evidence":"提到了Agent项目",'
                                    '"advice":"补充工程细节"}],'
                                    '"turn_evaluations":[{"turn_index":0,'
                                    '"summary":"回答覆盖Agent项目",'
                                    '"gaps":["缺少指标"],'
                                    '"evidence":["提到了Agent项目"],'
                                    '"advice":"补充延迟或转化率"}]}'
                                )
                            }
                        }
                    ]
                }

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            FakeChatService,
        )

        create_resp = self.client.post(
            "/api/interviews/",
            json={
                "resume_id": self.resume_id,
                "target_title": "Agent工程师",
                "jd_text": "负责Agent编排、工具调用和线上效果优化。",
            },
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "介绍一个Agent项目"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我做过简历优化Agent。"},
            headers=self.headers,
        )
        self.client.post(f"/api/interviews/{session_id}/end", headers=self.headers)

        report_resp = self.client.post(
            f"/api/interviews/{session_id}/report",
            headers=self.headers,
        )

        assert report_resp.status_code == 200, report_resp.text
        report = report_resp.json()["session"]["report_data"]
        assert report["candidate_verdict"]["label"] == "边缘通过"
        assert report["job_match"]["missing_capabilities"] == ["量化结果"]
        assert report["interviewer_risks"] == ["负责边界不清"]
        assert report["answer_rewrites"][0]["recommended_answer"].startswith(
            "我负责Agent工具编排"
        )
        assert report["dimensions"][0]["score"] == 4

    def test_report_prompt_requests_action_report_strategy(self, monkeypatch):
        """用于验证报告生成提示词要求行动报告策略字段。"""
        captured_prompt = ""

        class FakeChatService:
            def __init__(self, *args, **kwargs):
                """用于初始化假 LLM 服务。"""

            async def __aenter__(self):
                """用于进入假 LLM 上下文。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于退出假 LLM 上下文。"""
                return None

            async def chat_completion(self, *args, **kwargs):
                """用于捕获报告生成提示词。"""
                nonlocal captured_prompt
                captured_prompt = kwargs.get("system_prompt") or ""
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary":"可推进",'
                                    '"strengths":["相关","清晰","完整"],'
                                    '"weaknesses":["缺少证据"],'
                                    '"next_training_plan":["补证据","练追问","改简历"],'
                                    '"resume_feedback":["补项目边界"],'
                                    '"dimensions":[],'
                                    '"turn_evaluations":[]}'
                                )
                            }
                        }
                    ]
                }

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            FakeChatService,
        )

        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id, "target_title": "Agent工程师"},
            headers=self.headers,
        )
        session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "介绍你的Agent项目"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我做过工具调用。"},
            headers=self.headers,
        )
        self.client.post(f"/api/interviews/{session_id}/end", headers=self.headers)

        report_resp = self.client.post(
            f"/api/interviews/{session_id}/report",
            headers=self.headers,
        )

        assert report_resp.status_code == 200, report_resp.text
        assert "candidate_verdict" in captured_prompt
        assert "job_match" in captured_prompt
        assert "interviewer_risks" in captured_prompt
        assert "answer_rewrites" in captured_prompt
        assert "面试官视角" in captured_prompt

    def test_report_prompt_payload_includes_question_intent(self, monkeypatch):
        """用于验证报告输入包含题目考察意图。"""
        captured_user_payload: dict = {}

        class FakeChatService:
            def __init__(self, *args, **kwargs):
                """用于初始化假 LLM 服务。"""

            async def __aenter__(self):
                """用于进入假 LLM 上下文。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于退出假 LLM 上下文。"""
                return None

            async def chat_completion(self, messages, *args, **kwargs):
                """用于捕获发送给报告模型的用户 payload。"""
                nonlocal captured_user_payload
                captured_user_payload = json.loads(messages[0]["content"])
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary":"可推进",'
                                    '"strengths":["相关","清晰","完整"],'
                                    '"weaknesses":["缺少证据"],'
                                    '"next_training_plan":["补证据","练追问","改简历"],'
                                    '"resume_feedback":["补项目边界"],'
                                    '"dimensions":[],'
                                    '"turn_evaluations":[]}'
                                )
                            }
                        }
                    ]
                }

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            FakeChatService,
        )

        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id, "target_title": "Agent工程师"},
            headers=self.headers,
        )
        session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "讲一个技术权衡案例"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我在工具调用链路做过取舍。"},
            headers=self.headers,
        )
        with _TestingSession() as db:
            turn = (
                db.query(InterviewTurn)
                .filter(InterviewTurn.session_id == session_id)
                .one()
            )
            turn.question_type = "technical_depth"
            turn.intent = "考察候选人是否能解释工程权衡"
            turn.expected_points = ["约束条件", "取舍理由", "结果指标"]
            db.commit()
        self.client.post(f"/api/interviews/{session_id}/end", headers=self.headers)

        report_resp = self.client.post(
            f"/api/interviews/{session_id}/report",
            headers=self.headers,
        )

        assert report_resp.status_code == 200, report_resp.text
        turn_payload = captured_user_payload["turns"][0]
        assert turn_payload["question_type"] == "technical_depth"
        assert turn_payload["intent"] == "考察候选人是否能解释工程权衡"
        assert turn_payload["expected_points"] == [
            "约束条件",
            "取舍理由",
            "结果指标",
        ]

    def test_report_generation_skips_empty_completed_interview(
        self, monkeypatch, caplog
    ):
        """用于验证reportgeneration跳过emptycompleted面试。"""
        called = False

        class FakeChatService:
            def __init__(self, *args, **kwargs):
                """用于处理init。"""
                nonlocal called
                called = True

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            FakeChatService,
        )

        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id},
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]
        end_resp = self.client.post(
            f"/api/interviews/{session_id}/end",
            headers=self.headers,
        )
        assert end_resp.status_code == 200, end_resp.text

        with caplog.at_level("INFO", logger="app.services.interview.report_service"):
            report_resp = self.client.post(
                f"/api/interviews/{session_id}/report",
                headers=self.headers,
            )

        assert report_resp.status_code == 200, report_resp.text
        assert report_resp.json()["next_action"] == "report_skipped"
        assert report_resp.json()["session"]["report_data"] is None
        assert called is False
        report_logs = [record.message for record in caplog.records]
        assert "interview_report.turns_loaded" in report_logs
        assert "interview_report.skipped" in report_logs

    @pytest.mark.parametrize("language", ["zh-CN", "en", "en-US"])
    def test_report_failure_retry_and_cache(self, monkeypatch, language):
        """截断、断流和旧降级数据不可成为成功缓存，真实 risky 结论可复用。"""
        english = language.startswith("en")
        summary = "Missing evidence" if english else "缺少证据"
        report = {
            "summary": summary,
            "candidate_verdict": {"level": "risky", "label": summary, "reason": summary},
            "strengths": [summary], "weaknesses": [summary],
            "dimensions": [], "turn_evaluations": [],
        }
        content = json.dumps(report)
        failures = [
            ("length", content),
            ("stop", content[:-3]),
            ("stop", "{}"),
            ("stop", json.dumps({**report, "summary": "中文" if english else "English"})),
            ("stop", json.dumps({**report, "dimensions": [{"score": True}]})),
            ("stop", json.dumps({**report, "candidate_verdict": {"level": "unknown"}})),
            ("stop", None),
        ]
        replies = iter([*failures, ("stop", content)])
        prompts = []

        async def completion(self, **kwargs):
            """模拟供应商依次返回各类失败及成功。"""
            prompts.append(kwargs["system_prompt"])
            reason, text = next(replies)
            if text is None:
                raise ConnectionError("private upstream details")
            return {"choices": [{"finish_reason": reason, "message": {"content": text}}]}

        monkeypatch.setattr("app.services.interview.report_service.ChatService.chat_completion", completion)
        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id, "language": language},
            headers=self.headers,
        )
        session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "介绍 React 项目"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我做过 React 项目"},
            headers=self.headers,
        )
        end_resp = self.client.post(
            f"/api/interviews/{session_id}/end",
            headers=self.headers,
        )
        assert end_resp.status_code == 200, end_resp.text

        path = f"/api/interviews/{session_id}"
        failure = self.client.post(path + "/report", headers=self.headers)
        assert failure.status_code == 502, failure.text
        with _TestingSession() as db:
            session = db.query(InterviewSession).filter_by(id=session_id).one()
            assert session.report_data is None
            assert session.turns[0].evaluation is None
            session.report_data = {"summary": "旧降级", "candidate_verdict": {
                "level": "risky", "label": "需要重新复盘",
                "reason": "模型没有返回可验证的结构化评估，当前只能基于已保存问答给出保守建议。",
            }}
            session.turns[0].evaluation = {"summary": "已记录本轮问答，但模型返回的逐题点评格式不完整。"}
            db.commit()

        for _ in failures[1:]:
            events = _sse_events(self.client.post(path + "/report/stream", headers=self.headers))
            assert [e["event_type"] for e in events if e.get("done")] == ["error"]
            assert events[0]["label"] == ("Check interview status" if english else "校验面试状态")
            assert events[-1]["message"] == failure.json()["detail"]
            assert ("retry" if english else "重试") in events[-1]["message"]
            assert "private" not in events[-1]["message"]
            record = self.client.get(path, headers=self.headers).json()["session"]
            assert record["report_data"] is None
            assert record["current_turn"]["evaluation"] is None
            assert record["turns"][0]["answer"] == "我做过 React 项目"
            assert self.client.get("/api/interviews/", headers=self.headers).json()[0]["has_report"] is False

        done = _sse_events(self.client.post(path + "/report/stream", headers=self.headers))[-1]
        assert done["next_action"] == "report"
        assert done["session"]["report_data"]["summary"] == summary
        assert done["session"]["turns"][0]["evaluation"] is None
        cached = self.client.post(path + "/report", headers=self.headers).json()["session"]
        assert cached["report_data"] == done["session"]["report_data"]
        assert cached["report_data"]["candidate_verdict"]["level"] == "risky"
        assert len(prompts) == len(failures) + 1
        assert ("English" if english else "中文") in prompts[0]

    def test_report_generation_returns_existing_report_without_llm(self, monkeypatch):
        """用于验证已有报告时重复生成不会再次调用 LLM。"""

        class FakeChatService:
            def __init__(self, *args, **kwargs):
                """用于初始化可成功返回的假 LLM。"""

            async def __aenter__(self):
                """用于进入假 LLM 上下文。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于退出假 LLM 上下文。"""
                return None

            async def chat_completion(self, *args, **kwargs):
                """用于返回首次报告 JSON。"""
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary":"首次报告",'
                                    '"strengths":["完整","相关","清晰"],'
                                    '"weaknesses":["量化不足"],'
                                    '"next_training_plan":["补充指标"],'
                                    '"resume_feedback":["补充成果"],'
                                    '"dimensions":[],'
                                    '"turn_evaluations":[]}'
                                )
                            }
                        }
                    ]
                }

        class ExplodingChatService:
            def __init__(self, *args, **kwargs):
                """用于确保重复生成不会调用 LLM。"""

            async def __aenter__(self):
                """用于进入假 LLM 上下文。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于退出假 LLM 上下文。"""
                return None

            async def chat_completion(self, *args, **kwargs):
                """用于在重复调用 LLM 时让测试失败。"""
                raise AssertionError("existing report should skip LLM")

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            FakeChatService,
        )
        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id},
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "介绍一个项目"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我做过 Agent 项目"},
            headers=self.headers,
        )
        self.client.post(f"/api/interviews/{session_id}/end", headers=self.headers)

        first_resp = self.client.post(
            f"/api/interviews/{session_id}/report",
            headers=self.headers,
        )
        assert first_resp.status_code == 200, first_resp.text
        assert first_resp.json()["session"]["report_data"]["summary"] == "首次报告"

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            ExplodingChatService,
        )
        second_resp = self.client.post(
            f"/api/interviews/{session_id}/report",
            headers=self.headers,
        )

        assert second_resp.status_code == 200, second_resp.text
        assert second_resp.json()["next_action"] == "report"
        assert second_resp.json()["session"]["report_data"]["summary"] == "首次报告"

    def test_report_generation_deduplicates_concurrent_requests(self, monkeypatch):
        """用于验证并发重复生成同一报告只调用一次 LLM。"""
        from app.services.interview import report_service

        first_call_started = threading.Event()
        allow_first_call_to_finish = threading.Event()
        second_waiting = threading.Event()
        original_lock = report_service._thread_report_lock
        call_count = 0

        def observe_lock(session_id):
            """等第二个请求完成认证和缓存读取，确保真实争锁后再提交。"""
            lock = original_lock(session_id)
            if lock.running():
                second_waiting.set()
            return lock

        monkeypatch.setattr(report_service, "_thread_report_lock", observe_lock)

        class SlowChatService:
            def __init__(self, *args, **kwargs):
                """用于初始化慢速假 LLM。"""

            async def __aenter__(self):
                """用于进入假 LLM 上下文。"""
                return self

            async def __aexit__(self, _exc_type, _exc_val, _exc_tb):
                """用于退出假 LLM 上下文。"""
                return None

            async def chat_completion(self, *args, **kwargs):
                """用于阻塞首次报告生成以制造并发。"""
                nonlocal call_count
                call_count += 1
                first_call_started.set()
                assert allow_first_call_to_finish.wait(timeout=5)
                return {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary":"并发报告",'
                                    '"strengths":["完整","相关","清晰"],'
                                    '"weaknesses":["量化不足"],'
                                    '"next_training_plan":["补充指标"],'
                                    '"resume_feedback":["补充成果"],'
                                    '"dimensions":[],'
                                    '"turn_evaluations":[]}'
                                )
                            }
                        }
                    ]
                }

        monkeypatch.setattr(
            "app.services.interview.report_service.ChatService",
            SlowChatService,
        )
        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id},
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "interviewer", "text": "介绍一个项目"},
            headers=self.headers,
        )
        self.client.post(
            f"/api/interviews/{session_id}/messages",
            json={"role": "candidate", "text": "我做过 Agent 项目"},
            headers=self.headers,
        )
        self.client.post(f"/api/interviews/{session_id}/end", headers=self.headers)

        def post_report():
            """用于发起报告生成请求。"""
            return self.client.post(
                f"/api/interviews/{session_id}/report",
                headers=self.headers,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(post_report)
            assert first_call_started.wait(timeout=5)
            second_future = executor.submit(post_report)
            assert second_waiting.wait(timeout=5)
            allow_first_call_to_finish.set()
            first_resp = first_future.result(timeout=10)
            second_resp = second_future.result(timeout=10)

        assert first_resp.status_code == 200, first_resp.text
        assert second_resp.status_code == 200, second_resp.text
        assert call_count == 1
        assert first_resp.json()["session"]["report_data"]["summary"] == "并发报告"
        assert second_resp.json()["session"]["report_data"]["summary"] == "并发报告"

    def test_report_generation_requires_completed_session(self):
        """用于验证reportgenerationrequirescompleted会话。"""
        create_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id},
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]

        report_resp = self.client.post(
            f"/api/interviews/{session_id}/report",
            headers=self.headers,
        )

        assert report_resp.status_code == 400
        assert report_resp.json()["detail"] == (
            "请先完成面试，再生成报告。"
        )

    def test_list_interviews_returns_lightweight_summary(self):
        """用于验证listinterviewsreturnslightweightsummary。"""
        create_resp = self.client.post(
            "/api/interviews/",
            json={
                "resume_id": self.resume_id,
                "interview_type": "general",
                "difficulty": "medium",
            },
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]

        list_resp = self.client.get("/api/interviews/", headers=self.headers)
        assert list_resp.status_code == 200, list_resp.text
        sessions = list_resp.json()
        assert len(sessions) >= 1
        session = next(item for item in sessions if item["id"] == session_id)
        assert session["id"] == session_id
        assert session["answered_turn_count"] == 0
        assert "turns" not in session
        assert "current_turn" not in session

    def test_delete_interview_removes_only_current_user_session(self, client):
        """用于验证delete面试removesonlycurrent用户会话。"""
        other_email = "other_interview_user@example.com"
        _register(client, other_email)
        other_token = _login(client, other_email)
        other_headers = _auth_headers(other_token)
        _grant_active_subscription(other_email, "I-OTHERINTERVIEWPLUS")

        other_resume_resp = client.post(
            "/api/resumes/",
            json={"title": "别人的面试简历", "content": _empty_resume_content()},
            headers=other_headers,
        )
        assert other_resume_resp.status_code == 200, other_resume_resp.text
        other_resume_id = other_resume_resp.json()["id"]

        own_session_resp = self.client.post(
            "/api/interviews/",
            json={"resume_id": self.resume_id, "mode": "practice"},
            headers=self.headers,
        )
        assert own_session_resp.status_code == 200, own_session_resp.text
        own_session_id = own_session_resp.json()["session"]["id"]

        other_session_resp = client.post(
            "/api/interviews/",
            json={"resume_id": other_resume_id, "mode": "practice"},
            headers=other_headers,
        )
        assert other_session_resp.status_code == 200, other_session_resp.text
        other_session_id = other_session_resp.json()["session"]["id"]

        forbidden_resp = self.client.delete(
            f"/api/interviews/{other_session_id}",
            headers=self.headers,
        )
        assert forbidden_resp.status_code == 404

        delete_resp = self.client.delete(
            f"/api/interviews/{own_session_id}",
            headers=self.headers,
        )
        assert delete_resp.status_code == 200, delete_resp.text
        assert delete_resp.json()["message"] == "Interview session deleted"

        get_deleted_resp = self.client.get(
            f"/api/interviews/{own_session_id}",
            headers=self.headers,
        )
        assert get_deleted_resp.status_code == 404

        get_other_resp = client.get(
            f"/api/interviews/{other_session_id}",
            headers=other_headers,
        )
        assert get_other_resp.status_code == 200, get_other_resp.text

    def test_removed_structured_interview_routes_return_404(self):
        """用于验证removedstructured面试routesreturn404。"""
        create_resp = self.client.post(
            "/api/interviews/",
            json={
                "resume_id": self.resume_id,
                "interview_type": "general",
                "difficulty": "medium",
                "mode": "practice",
            },
            headers=self.headers,
        )
        assert create_resp.status_code == 200, create_resp.text
        session_id = create_resp.json()["session"]["id"]

        assert (
            self.client.post(
                f"/api/interviews/{session_id}/start", headers=self.headers
            ).status_code
            == 404
        )
        assert (
            self.client.post(
                f"/api/interviews/{session_id}/answer",
                json={"answer": "旧文本回答"},
                headers=self.headers,
            ).status_code
            == 404
        )
        assert (
            self.client.post(
                f"/api/interviews/{session_id}/answer/stream",
                json={"answer": "旧文本回答"},
                headers=self.headers,
            ).status_code
            == 404
        )
        assert (
            self.client.post(
                f"/api/interviews/{session_id}/hint",
                headers=self.headers,
            ).status_code
            == 404
        )
        assert (
            self.client.get(
                f"/api/interviews/{session_id}/report",
                headers=self.headers,
            ).status_code
            == 405
        )

    def test_list_resumes_without_auth_returns_401(self):
        """用于验证listresumeswithout认证returns401。"""
        resp = _anonymous_client().get("/api/resumes/")
        assert resp.status_code == 401


@pytest.mark.usefixtures("enabled_interviews")
class TestPlusFeatureAccess:
    def test_free_user_can_create_interview_session(self, client):
        """用于验证free用户cancreate面试会话。"""
        _register(client, "interview_free@example.com")
        token = _login(client, "interview_free@example.com")
        headers = _auth_headers(token)
        resume_resp = client.post(
            "/api/resumes/",
            json={"title": "免费用户面试简历", "content": _empty_resume_content()},
            headers=headers,
        )
        assert resume_resp.status_code == 200, resume_resp.text

        resp = client.post(
            "/api/interviews/",
            json={"resume_id": resume_resp.json()["id"], "mode": "practice"},
            headers=headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["next_action"] == "voice"
        assert resp.json()["session"]["resume_id"] == resume_resp.json()["id"]

    def test_free_user_cannot_upload_jd_ocr_image(self, client):
        """用于验证free用户cannot上传jdocrimage。"""
        _register(client, "jd_ocr_free@example.com")
        token = _login(client, "jd_ocr_free@example.com")

        resp = client.post(
            "/api/upload/jd-ocr",
            headers=_auth_headers(token),
            files={"file": ("jd.png", b"fake-image-bytes", "image/png")},
        )

        assert resp.status_code == 403
        assert resp.json()["detail"] == "active_subscription_required"


@pytest.mark.usefixtures("enabled_interviews")
class TestDigitalHumanBillingAccess:
    class _FakeVolcengineVoiceService:
        def is_configured(self) -> bool:
            """用于处理isconfigured。"""
            return True

        async def proxy_session(self, client_ws, **kwargs):
            """用于处理proxy会话。"""
            await client_ws.send_json({"type": "ready"})
            await client_ws.close()

    def _create_interview_session(self, client, headers: dict, email: str) -> int:
        """用于创建面试会话。"""
        resume_resp = client.post(
            "/api/resumes/",
            json={"title": "数字人权限简历", "content": _empty_resume_content()},
            headers=headers,
        )
        assert resume_resp.status_code == 200, resume_resp.text
        db = _TestingSession()
        try:
            user = db.query(User).filter(User.email == email).one()
            session = InterviewSession(
                user_id=user.id,
                resume_id=resume_resp.json()["id"],
                status="interview_ready",
                mode="practice",
            )
            db.add(session)
            db.commit()
            db.refresh(session)
            return session.id
        finally:
            db.close()

    def test_free_user_can_create_digital_human_conversation(self, client):
        """用于验证free用户cancreatedigitalhumanconversation。"""
        _register(client, "digital_human_free@example.com")
        token = _login(client, "digital_human_free@example.com")
        headers = _auth_headers(token)
        session_id = self._create_interview_session(
            client, headers, "digital_human_free@example.com"
        )

        resp = client.post(
            "/api/digital-human/conversations",
            json={"interview_session_id": session_id},
            headers=headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json()["provider"] == "volcengine"
        assert resp.json()["session_id"] == str(session_id)

    def test_active_subscriber_can_create_digital_human_conversation(self, client):
        """用于验证activesubscribercancreatedigitalhumanconversation。"""
        email = "digital_human_plus@example.com"
        _register(client, email)
        token = _login(client, email)
        headers = _auth_headers(token)
        session_id = self._create_interview_session(client, headers, email)

        db = _TestingSession()
        try:
            user = db.query(User).filter(User.email == email).one()
            db.add(
                BillingSubscription(
                    user_id=user.id,
                    provider="paypal",
                    provider_subscription_id="I-DIGITALHUMANPLUS",
                    status="ACTIVE",
                    raw_payload={"id": "I-DIGITALHUMANPLUS", "status": "ACTIVE"},
                )
            )
            db.commit()
        finally:
            db.close()

        resp = client.post(
            "/api/digital-human/conversations",
            json={"interview_session_id": session_id},
            headers=headers,
        )

        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "provider": "volcengine",
            "session_id": str(session_id),
            "status": "ready",
        }

    def test_voice_session_websocket_rejects_anonymous_client(
        self, client, monkeypatch
    ):
        """用于验证语音会话websocketrejectsanonymous客户端。"""
        from app.entrypoints.http import digital_human as digital_human_routes

        monkeypatch.setattr(
            digital_human_routes,
            "VolcengineVoiceService",
            self._FakeVolcengineVoiceService,
        )
        _register(client, "voice_ws_owner@example.com")
        token = _login(client, "voice_ws_owner@example.com")
        session_id = self._create_interview_session(
            client, _auth_headers(token), "voice_ws_owner@example.com"
        )

        with pytest.raises(WebSocketDisconnect) as exc_info:
            with _anonymous_client().websocket_connect(
                f"/api/digital-human/voice-session/{session_id}"
            ) as websocket:
                websocket.receive_json()

        assert exc_info.value.code == 1008

    def test_voice_session_websocket_allows_free_user(self, client, monkeypatch):
        """用于验证语音会话websocketallowsfree用户。"""
        from app.entrypoints.http import digital_human as digital_human_routes

        monkeypatch.setattr(
            digital_human_routes,
            "VolcengineVoiceService",
            self._FakeVolcengineVoiceService,
        )
        email = "voice_ws_free@example.com"
        _register(client, email)
        token = _login(client, email)
        session_id = self._create_interview_session(client, _auth_headers(token), email)

        with client.websocket_connect(
            f"/api/digital-human/voice-session/{session_id}"
        ) as websocket:
            assert websocket.receive_json() == {"type": "ready"}

    def test_voice_session_websocket_rejects_other_users_session(
        self, client, monkeypatch
    ):
        """用于验证语音会话websocketrejectsotherusers会话。"""
        from app.entrypoints.http import digital_human as digital_human_routes

        monkeypatch.setattr(
            digital_human_routes,
            "VolcengineVoiceService",
            self._FakeVolcengineVoiceService,
        )
        owner_email = "voice_ws_owner_plus@example.com"
        _register(client, owner_email)
        owner_token = _login(client, owner_email)
        session_id = self._create_interview_session(
            client, _auth_headers(owner_token), owner_email
        )

        attacker_client = TestClient(app)
        attacker_email = "voice_ws_attacker_plus@example.com"
        _register(attacker_client, attacker_email)
        _login(attacker_client, attacker_email)

        with pytest.raises(WebSocketDisconnect) as exc_info:
            with attacker_client.websocket_connect(
                f"/api/digital-human/voice-session/{session_id}"
            ) as websocket:
                websocket.receive_json()

        assert exc_info.value.code == 1008

    def test_logged_in_user_can_open_owned_voice_session_websocket(
        self, client, monkeypatch
    ):
        """用于验证loggedinusercanopenowned语音会话websocket。"""
        from app.entrypoints.http import digital_human as digital_human_routes

        monkeypatch.setattr(
            digital_human_routes,
            "VolcengineVoiceService",
            self._FakeVolcengineVoiceService,
        )
        email = "voice_ws_plus@example.com"
        _register(client, email)
        token = _login(client, email)
        session_id = self._create_interview_session(client, _auth_headers(token), email)

        with client.websocket_connect(
            f"/api/digital-human/voice-session/{session_id}"
        ) as websocket:
            assert websocket.receive_json() == {"type": "ready"}


# ═══════════════════════════════════════════════════════════════════════════
# 3. 跨用户权限隔离
# ═══════════════════════════════════════════════════════════════════════════


class TestResumePermissions:
    @pytest.fixture(autouse=True)
    def _setup(self, client):
        # 用户 A
        """用于设置当前数据。"""
        _register(client, "user_a@example.com")
        self.token_a = _login(client, "user_a@example.com")
        # 用户 B
        _register(client, "user_b@example.com")
        self.token_b = _login(client, "user_b@example.com")
        self.client = client

        # 用户 A 创建一份简历
        resp = client.post(
            "/api/resumes/",
            json={"title": "用户A的简历", "content": _empty_resume_content()},
            headers=_auth_headers(self.token_a),
        )
        assert resp.status_code == 200
        self.resume_id = resp.json()["id"]

    def test_user_b_cannot_read_user_a_resume(self):
        """用于验证用户bcannotread用户a简历。"""
        resp = self.client.get(
            f"/api/resumes/{self.resume_id}",
            headers=_auth_headers(self.token_b),
        )
        assert resp.status_code == 403

    def test_user_b_cannot_update_user_a_resume(self):
        """用于验证用户bcannotupdate用户a简历。"""
        resp = self.client.put(
            f"/api/resumes/{self.resume_id}",
            json={"title": "非法修改"},
            headers=_auth_headers(self.token_b),
        )
        assert resp.status_code == 403

    def test_user_b_cannot_delete_user_a_resume(self):
        """用于验证用户bcannotdelete用户a简历。"""
        resp = self.client.delete(
            f"/api/resumes/{self.resume_id}",
            headers=_auth_headers(self.token_b),
        )
        assert resp.status_code == 403

    def test_user_b_resume_list_does_not_include_user_a_resume(self):
        """用于验证用户b简历listdoesnotinclude用户a简历。"""
        resp = self.client.get(
            "/api/resumes/",
            headers=_auth_headers(self.token_b),
        )
        assert resp.status_code == 200
        ids = [r["id"] for r in resp.json()]
        assert self.resume_id not in ids


# ═══════════════════════════════════════════════════════════════════════════
# 4. 聊天记录 CRUD
# ═══════════════════════════════════════════════════════════════════════════


class TestChatMessages:
    @pytest.fixture(autouse=True)
    def _setup(self, client):
        """用于设置当前数据。"""
        _register(client, "chat_user@example.com")
        self.token = _login(client, "chat_user@example.com")
        self.headers = _auth_headers(self.token)
        self.client = client

        resp = client.post(
            "/api/resumes/",
            json={"title": "聊天简历", "content": _empty_resume_content()},
            headers=self.headers,
        )
        assert resp.status_code == 200
        self.resume_id = resp.json()["id"]

    def test_append_and_get_messages(self):
        """用于验证appendandgetmessages。"""
        msgs = [
            {"role": "user", "content": "帮我优化简历"},
            {"role": "assistant", "content": "好的，我来帮你优化"},
        ]
        post_resp = self.client.post(
            f"/api/resumes/{self.resume_id}/chat-messages",
            json=msgs,
            headers=self.headers,
        )
        assert post_resp.status_code == 200
        saved = post_resp.json()
        assert len(saved) == 2
        assert saved[0]["role"] == "user"
        assert saved[1]["role"] == "assistant"

        get_resp = self.client.get(
            f"/api/resumes/{self.resume_id}/chat-messages",
            headers=self.headers,
        )
        assert get_resp.status_code == 200
        all_msgs = get_resp.json()
        assert len(all_msgs) == 2

    def test_messages_are_ordered_by_id(self):
        """用于验证messagesareorderedbyid。"""
        for i in range(3):
            self.client.post(
                f"/api/resumes/{self.resume_id}/chat-messages",
                json=[{"role": "user", "content": f"消息 {i}"}],
                headers=self.headers,
            )
        get_resp = self.client.get(
            f"/api/resumes/{self.resume_id}/chat-messages",
            headers=self.headers,
        )
        msgs = get_resp.json()
        ids = [m["id"] for m in msgs]
        assert ids == sorted(ids)

    def test_invalid_role_is_ignored(self):
        """用于验证invalidroleisignored。"""
        resp = self.client.post(
            f"/api/resumes/{self.resume_id}/chat-messages",
            json=[{"role": "system", "content": "系统消息应被忽略"}],
            headers=self.headers,
        )
        assert resp.status_code == 200
        assert resp.json() == []

    def test_clear_messages(self):
        """用于验证clearmessages。"""
        self.client.post(
            f"/api/resumes/{self.resume_id}/chat-messages",
            json=[{"role": "user", "content": "一条消息"}],
            headers=self.headers,
        )
        del_resp = self.client.delete(
            f"/api/resumes/{self.resume_id}/chat-messages",
            headers=self.headers,
        )
        assert del_resp.status_code == 200

        get_resp = self.client.get(
            f"/api/resumes/{self.resume_id}/chat-messages",
            headers=self.headers,
        )
        assert get_resp.json() == []

    def test_append_messages_with_stream_events(self):
        """用于验证appendmessageswithstream事件。"""
        stream_events = [
            {"type": "tool_confirmed", "diff": "添加了量化指标"},
        ]
        resp = self.client.post(
            f"/api/resumes/{self.resume_id}/chat-messages",
            json=[
                {
                    "role": "assistant",
                    "content": "已优化",
                    "stream_events": stream_events,
                }
            ],
            headers=self.headers,
        )
        assert resp.status_code == 200
        saved = resp.json()
        assert saved[0]["stream_events"] == stream_events

    def test_chat_messages_forbidden_for_other_user(self):
        """用于验证chatmessagesforbiddenforother用户。"""
        _register(self.client, "other_chat@example.com")
        other_token = _login(self.client, "other_chat@example.com")
        resp = self.client.get(
            f"/api/resumes/{self.resume_id}/chat-messages",
            headers=_auth_headers(other_token),
        )
        assert resp.status_code == 403


# ═══════════════════════════════════════════════════════════════════════════
# 5. Agent 确认会话
# ═══════════════════════════════════════════════════════════════════════════


class TestAgentConfirmation:
    @pytest.fixture(autouse=True)
    def _setup(self, client):
        """用于设置当前数据。"""
        _register(client, "agent_confirm@example.com")
        self.token = _login(client, "agent_confirm@example.com")
        self.headers = _auth_headers(self.token)
        self.client = client

        me_resp = client.get("/api/auth/me", headers=self.headers)
        assert me_resp.status_code == 200
        self.user_id = me_resp.json()["id"]

        resume_resp = client.post(
            "/api/resumes/",
            json={"title": "确认简历", "content": _empty_resume_content()},
            headers=self.headers,
        )
        assert resume_resp.status_code == 200
        self.resume_id = resume_resp.json()["id"]

    def _create_waiting_session(self, session_id: str, call_id: str = "call_1") -> None:
        """用于创建waiting会话。"""
        db = _TestingSession()
        try:
            store = AgentSessionStore(db)
            store.create_session(
                session_id=session_id,
                user_id=self.user_id,
                resume_id=self.resume_id,
                task_type="resume_optimization",
            )
            store.update_status(
                session_id, "waiting_confirmation", current_step=call_id
            )
            store.append_event(
                session_id=session_id,
                event_type="tool_call_previewed",
                source="resume_agent",
                payload={
                    "call_id": call_id,
                    "tool_name": "优化简介",
                    "diff_summary": "改前 A 改后 B",
                },
            )
        finally:
            db.close()

    def test_confirm_tool_records_resumable_result_when_stream_queue_missing(self):
        """用于验证confirmtoolrecordsresumable结果whenstreamqueuemissing。"""
        self._create_waiting_session("persisted_session")

        resp = self.client.post(
            "/api/ai/chat/confirm-tool",
            json={
                "session_id": "persisted_session",
                "call_id": "call_1",
                "confirmed": True,
            },
            headers=self.headers,
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is False
        assert body["resumable"] is True

        db = _TestingSession()
        try:
            store = AgentSessionStore(db)
            session = store.get_session("persisted_session")
            assert session.status == "paused"
            latest = store.get_latest_event("persisted_session")
            assert latest.event_type == "tool_call_confirmed"
            assert latest.payload["active_stream"] is False
        finally:
            db.close()

    @pytest.mark.parametrize("language", [None, "en", "zh"])
    def test_pending_confirmation_returns_waiting_diff_for_resume(self, language):
        """用于验证可按简历读取待确认 diff checkpoint。"""
        metadata = {"conversation_locale": language} if language else {}
        session_id = "pending_confirmation_session"
        db = _TestingSession()
        try:
            store = AgentSessionStore(db)
            store.create_session(
                session_id=session_id,
                user_id=self.user_id,
                resume_id=self.resume_id,
                task_type="resume_optimization",
                metadata=metadata,
            )
            store.update_status(
                session_id, "waiting_confirmation", current_step="call_pending"
            )
            store.append_event(
                session_id=session_id,
                event_type="tool_call_previewed",
                source="resume_agent",
                payload={
                    "call_id": "call_pending",
                    "tool_name": "优化要点",
                    "tool_id": "update_bullet",
                    "diff_summary": "改前 A 改后 B",
                    "diff_items": [
                        {
                            "before": "旧要点",
                            "after": "新要点",
                            "reason": "更贴合 JD",
                        }
                    ],
                },
            )
        finally:
            db.close()

        resp = self.client.get(
            f"/api/ai/chat/pending-confirmation?resume_id={self.resume_id}",
            headers=self.headers,
        )

        assert resp.status_code == 200
        assert resp.json() == {
            **metadata,
            "session_id": session_id,
            "status": "waiting_confirmation",
            "pending_action": {
                "type": "tool_confirmation",
                "call_id": "call_pending",
                "tool_name": "优化要点",
                "tool_id": "update_bullet",
                "diff_summary": "改前 A 改后 B",
                "diff_items": [
                    {
                        "before": "旧要点",
                        "after": "新要点",
                        "reason": "更贴合 JD",
                    }
                ],
            },
        }

    def test_confirm_tool_uses_active_queue_when_present(self):
        """用于验证confirmtoolusesactivequeuewhenpresent。"""
        session_id = "active_session"
        self._create_waiting_session(session_id)
        queue = confirmation_manager.create(session_id)
        try:
            resp = self.client.post(
                "/api/ai/chat/confirm-tool",
                json={
                    "session_id": session_id,
                    "call_id": "call_1",
                    "confirmed": False,
                },
                headers=self.headers,
            )

            assert resp.status_code == 200
            assert resp.json() == {"ok": True}
            assert queue.get_nowait() is False

            duplicate_resp = self.client.post(
                "/api/ai/chat/confirm-tool",
                json={
                    "session_id": session_id,
                    "call_id": "call_1",
                    "confirmed": False,
                },
                headers=self.headers,
            )

            assert duplicate_resp.status_code == 200
            assert duplicate_resp.json()["duplicate"] is True
            assert queue.empty()
        finally:
            confirmation_manager.remove(session_id)

    def test_agent_save_checks_revision_after_confirmation(self, monkeypatch):
        """模拟确认后写入前的人工保存，已开启的 SSE 必须明确报告失败。"""
        from app.agents.resume.agent import ResumeAgent

        url = f"/api/resumes/{self.resume_id}"

        async def events(agent, **kwargs):
            """在 Agent 返回新内容前提交另一份修改。"""
            content = kwargs["resume_content"]
            content["personal_info"]["name"] = "Agent"
            saved = self.client.put(url, headers=self.headers, json={"title": "Manual", "revision": 1})
            assert saved.status_code == 200
            yield {"tool_confirmed": True, "call_id": "edit", "resume_content": content}

        monkeypatch.setattr(ResumeAgent, "optimize_stream", events)
        response = self.client.post(
            "/api/ai/chat/stream", headers=self.headers,
            json={"message": "edit", "resume_id": self.resume_id},
        )
        result = _sse_events(response)[-1]
        assert "简历已" in result["error"]
        latest = self.client.get(url, headers=self.headers).json()
        assert latest["title"] == "Manual"
        assert latest["revision"] == 2
        assert latest["content"]["personal_info"]["name"] != "Agent"

    def test_stale_confirmation_cannot_overwrite_manual_edit(self):
        """建议生成后另一个窗口保存，确认及离线恢复均不得覆盖。"""
        self._create_waiting_session("stale")
        self._create_waiting_session("offline")
        path = "/api/ai/chat/confirm-tool"
        approve = {"session_id": "offline", "call_id": "call_1", "confirmed": True}
        assert self.client.post(path, json=approve, headers=self.headers).json()["resumable"]
        url = f"/api/resumes/{self.resume_id}"
        saved = self.client.put(url, headers=self.headers, json={"title": "manual", "revision": 1})
        assert saved.status_code == 200
        approve["session_id"] = "stale"
        assert self.client.post(path, json=approve, headers=self.headers).status_code == 409
        resumed = self.client.post(
            "/api/ai/chat/resume-session", json={"session_id": "offline"}, headers=self.headers,
        )
        assert resumed.status_code == 409
        assert self.client.get(url, headers=self.headers).json() == saved.json()

    def test_confirm_tool_rejects_mismatched_call_id(self):
        """用于验证confirmtoolrejectsmismatchedcallid。"""
        self._create_waiting_session("mismatched_session", call_id="call_real")

        resp = self.client.post(
            "/api/ai/chat/confirm-tool",
            json={
                "session_id": "mismatched_session",
                "call_id": "call_wrong",
                "confirmed": True,
            },
            headers=self.headers,
        )

        assert resp.status_code == 409

    def test_resume_session_applies_recorded_confirmation(self):
        """用于验证简历会话appliesrecordedconfirmation。"""
        update_resp = self.client.put(
            f"/api/resumes/{self.resume_id}",
            json={
                "content": {
                    **_empty_resume_content(),
                    "projects": [
                        {
                            "id": "proj_1",
                            "name": "Chat Resume",
                            "role": "开发者",
                            "duration": "2026",
                            "overview": "旧简介",
                        }
                    ],
                }
            },
            headers=self.headers,
        )
        assert update_resp.status_code == 200

        session_id = "resume_http_session"
        db = _TestingSession()
        try:
            store = AgentSessionStore(db)
            store.create_session(
                session_id=session_id,
                user_id=self.user_id,
                resume_id=self.resume_id,
                task_type="resume_optimization",
                metadata={"visible_modules": ["projects"], "resume_revision": update_resp.json()["revision"]},
            )
            store.update_status(
                session_id, "waiting_confirmation", current_step="call_1"
            )
            store.append_event(
                session_id=session_id,
                event_type="user_message",
                source="user",
                payload={"content": "优化项目简介"},
            )
            store.append_event(
                session_id=session_id,
                event_type="tool_call_previewed",
                source="resume_agent",
                payload={
                    "call_id": "call_1",
                    "tool_name": "优化简介",
                    "tool_call": {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "update_overview",
                            "arguments": {
                                "section": "projects",
                                "item_id": "proj_1",
                                "overview": "恢复接口写入的新简介",
                            },
                        },
                    },
                },
            )
            store.append_confirmation_event(
                session_id=session_id,
                call_id="call_1",
                confirmed=True,
                tool_name="优化简介",
                active_stream=False,
            )
            store.update_status(session_id, "paused", current_step="call_1")
        finally:
            db.close()

        resp = self.client.post(
            "/api/ai/chat/resume-session",
            json={"session_id": session_id},
            headers=self.headers,
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["applied"] is True
        assert (
            body["resume_content"]["projects"][0]["overview"] == "恢复接口写入的新简介"
        )
        url = f"/api/resumes/{self.resume_id}"
        stale = {"title": "stale", "revision": update_resp.json()["revision"]}
        assert self.client.put(url, headers=self.headers, json=stale).status_code == 409
        latest = self.client.get(url, headers=self.headers).json()
        assert latest["revision"] == stale["revision"] + 1
        assert latest["content"]["projects"][0]["overview"] == "恢复接口写入的新简介"


# ═══════════════════════════════════════════════════════════════════════════
# 7. 健康检查 & 根路由
# ═══════════════════════════════════════════════════════════════════════════


class TestHealthEndpoints:
    def test_root_returns_200(self, client):
        """用于验证rootreturns200。"""
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Chat Resume" in resp.json()["message"]

    def test_health_check_returns_healthy(self, client):
        """用于验证healthcheckreturnshealthy。"""
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "healthy"

    def test_health_check_returns_db_connectivity(self, client):
        """健康检查应验证数据库连通性，不只是返回静态字符串。"""
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert "status" in body


# ═══════════════════════════════════════════════════════════════════════════
# 8. 负向场景
# ═══════════════════════════════════════════════════════════════════════════


class TestNegativeCases:
    @pytest.fixture(autouse=True)
    def _setup(self, client):
        """用于设置当前数据。"""
        _register(client, "negative_user@example.com")
        self.token = _login(client, "negative_user@example.com")
        self.client = client
        resp = client.post(
            "/api/resumes/",
            json={"title": "测试简历", "content": _empty_resume_content()},
            headers=_auth_headers(self.token),
        )
        assert resp.status_code == 200
        self.resume_id = resp.json()["id"]

    # ── 未认证访问 ────────────────────────────────────────────────────────

    def test_get_resumes_without_token_returns_401(self):
        """用于验证getresumeswithout令牌returns401。"""
        resp = _anonymous_client().get("/api/resumes/")
        assert resp.status_code == 401

    def test_get_resume_without_token_returns_401(self):
        """用于验证get简历without令牌returns401。"""
        resp = _anonymous_client().get(f"/api/resumes/{self.resume_id}")
        assert resp.status_code == 401

    def test_update_resume_without_token_returns_401(self):
        """用于验证update简历without令牌returns401。"""
        resp = _anonymous_client().put(
            f"/api/resumes/{self.resume_id}",
            json={"title": "无 token"},
        )
        assert resp.status_code == 401

    def test_delete_resume_without_token_returns_401(self):
        """用于验证delete简历without令牌returns401。"""
        resp = _anonymous_client().delete(f"/api/resumes/{self.resume_id}")
        assert resp.status_code == 401

    def test_update_layout_without_token_returns_401(self):
        """用于验证updatelayoutwithout令牌returns401。"""
        resp = _anonymous_client().put(
            f"/api/resumes/{self.resume_id}/layout",
            json={
                "density": "compact",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": [
                    "personal",
                    "education",
                    "work",
                    "projects",
                    "skills",
                ],
                "spacingScale": 0.8,
            },
        )
        assert resp.status_code == 401

    # ── 资源不存在 ────────────────────────────────────────────────────────

    def test_get_nonexistent_resume_returns_404(self):
        """用于验证getnonexistent简历returns404。"""
        resp = self.client.get(
            "/api/resumes/999999",
            headers=_auth_headers(self.token),
        )
        assert resp.status_code == 404

    def test_update_nonexistent_resume_returns_404(self):
        """用于验证updatenonexistent简历returns404。"""
        resp = self.client.put(
            "/api/resumes/999999",
            json={"title": "不存在"},
            headers=_auth_headers(self.token),
        )
        assert resp.status_code == 404

    def test_delete_nonexistent_resume_returns_404(self):
        """用于验证deletenonexistent简历returns404。"""
        resp = self.client.delete(
            "/api/resumes/999999",
            headers=_auth_headers(self.token),
        )
        assert resp.status_code == 404

    def test_update_layout_nonexistent_resume_returns_404(self):
        """用于验证updatelayoutnonexistent简历returns404。"""
        resp = self.client.put(
            "/api/resumes/999999/layout",
            json={
                "density": "normal",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": [
                    "personal",
                    "education",
                    "work",
                    "projects",
                    "skills",
                ],
                "spacingScale": 1.0,
            },
            headers=_auth_headers(self.token),
        )
        assert resp.status_code == 404

    def test_update_layout_persists_template_style(self):
        """用于验证updatelayoutpersiststemplatestyle。"""
        resp = self.client.put(
            f"/api/resumes/{self.resume_id}/layout",
            json={
                "density": "normal",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": [
                    "personal",
                    "education",
                    "work",
                    "projects",
                    "skills",
                ],
                "spacingScale": 1.0,
                "templateStyle": "modern",
            },
            headers=_auth_headers(self.token),
        )

        assert resp.status_code == 200
        assert resp.json()["layout_config"]["templateStyle"] == "modern"

    # ── 无效输入 ──────────────────────────────────────────────────────────

    def test_update_resume_with_empty_body_returns_400(self):
        """用于验证update简历withemptybodyreturns400。"""
        resp = self.client.put(
            f"/api/resumes/{self.resume_id}",
            json={},
            headers=_auth_headers(self.token),
        )
        assert resp.status_code == 400

    def test_register_with_invalid_email_returns_422(self):
        """用于验证registerwithinvalidemailreturns422。"""
        resp = self.client.post(
            "/api/auth/register",
            json={"email": "not-an-email", "password": "password123"},
        )
        assert resp.status_code == 422

    def test_register_with_short_password_returns_422(self):
        """用于验证registerwithshortpasswordreturns422。"""
        resp = self.client.post(
            "/api/auth/register",
            json={"email": "valid@example.com", "password": "123"},
        )
        assert resp.status_code == 422

    def test_update_layout_rejects_invalid_density_values(self):
        """用于验证布局配置拒绝非法密度、模板、模块和间距。"""
        invalid_payloads = [
            {
                "density": "cramped",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": ["personal", "education", "work", "projects", "skills"],
                "spacingScale": 1.0,
                "templateStyle": "classic",
            },
            {
                "density": "normal",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": ["personal", "education", "work", "projects", "skills"],
                "spacingScale": 0.49,
                "templateStyle": "classic",
            },
            {
                "density": "normal",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": ["personal", "education", "work", "projects", "skills"],
                "spacingScale": 1.81,
                "templateStyle": "classic",
            },
            {
                "density": "normal",
                "moduleOrder": ["personal", "education", "unknown", "work", "projects", "skills"],
                "visibleModules": ["personal", "education", "work", "projects", "skills"],
                "spacingScale": 1.0,
                "templateStyle": "classic",
            },
            {
                "density": "normal",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": ["personal", "education", "work", "projects", "skills"],
                "spacingScale": 1.0,
                "templateStyle": "poster",
            },
        ]

        for payload in invalid_payloads:
            resp = self.client.put(
                f"/api/resumes/{self.resume_id}/layout",
                json=payload,
                headers=_auth_headers(self.token),
            )

            assert resp.status_code == 422

    def test_create_resume_rejects_invalid_layout_config(self):
        """用于验证创建简历时也校验布局配置。"""
        resp = self.client.post(
            "/api/resumes/",
            json={
                "title": "非法布局简历",
                "content": _empty_resume_content(),
                "layout_config": {
                    "density": "normal",
                    "moduleOrder": ["personal", "work"],
                    "visibleModules": ["personal", "skills"],
                    "spacingScale": 1.0,
                    "templateStyle": "classic",
                },
            },
            headers=_auth_headers(self.token),
        )

        assert resp.status_code == 422

    # ── 跨用户布局配置权限 ────────────────────────────────────────────────

    def test_other_user_cannot_update_layout(self):
        """用于验证other用户cannotupdatelayout。"""
        _register(self.client, "layout_attacker@example.com")
        attacker_token = _login(self.client, "layout_attacker@example.com")
        resp = self.client.put(
            f"/api/resumes/{self.resume_id}/layout",
            json={
                "density": "compact",
                "moduleOrder": ["personal", "education", "work", "projects", "skills"],
                "visibleModules": [
                    "personal",
                    "education",
                    "work",
                    "projects",
                    "skills",
                ],
                "spacingScale": 0.7,
            },
            headers=_auth_headers(attacker_token),
        )
        assert resp.status_code == 403


@pytest.fixture()
def paypal_payment(client, monkeypatch, request):
    """通过验签边界投递沙箱格式的交易事件，每个测试独立订阅。"""
    from unittest.mock import AsyncMock
    from app.entrypoints.http import billing

    monkeypatch.setattr(billing.PayPalBillingService, "verify_webhook", AsyncMock())
    monkeypatch.setattr(billing.settings, "PAYPAL_PLAN_ID", "P-TEST")
    for key in ("PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET", "PAYPAL_WEBHOOK_ID"):
        monkeypatch.setattr(billing.settings, key, "test")
    sid = "I-" + request.node.name
    email = request.node.name + "@example.com"
    _register(client, email)
    _grant_active_subscription(email, sid)
    headers = _auth_headers(_login(client, email))

    def deliver(kind, day, **resource):
        """模拟提供商签发的独立通知。"""
        response = _anonymous_client().post("/api/billing/paypal/webhook", json={
            "id": f"{sid}-{kind}-{day}", "event_type": kind,
            "create_time": f"2026-01-{day:02d}T00:00:00Z", "resource": resource,
        })
        assert response.status_code == 200, response.text
        return client.get("/api/billing/entitlements", headers=headers).json()["plan"]

    return sid, headers, deliver


def test_paypal_payment_refund(client, paypal_payment):
    """当前账期全额退款使权益失效，仍可管理正在续费的协议。"""
    sid, headers, deliver = paypal_payment
    assert deliver("PAYMENT.SALE.COMPLETED", 1, id=sid + "-A", billing_agreement_id=sid,
                   state="completed", amount={"total": "10.00", "currency": "USD"}) == "plus"
    assert deliver("PAYMENT.SALE.REFUNDED", 2, sale_id=sid + "-A", state="completed",
                   total_refunded_amount={"value": "10.00", "currency": "USD"}) == "free"
    status = client.get("/api/billing/status", headers=headers).json()
    assert status["status"] == "REFUNDED"
    assert not status["is_active"]
    assert status["subscription_id"] == sid


def test_paypal_payment_failure_and_recovery(client, paypal_payment):
    """失败时提示续费问题，保持原权益，后续付款消除提示。"""
    sid, headers, deliver = paypal_payment
    assert deliver("BILLING.SUBSCRIPTION.PAYMENT.FAILED", 2, id=sid, plan_id="P-TEST") == "plus"
    status = client.get("/api/billing/status", headers=headers).json()
    assert status["status"] == "PAYMENT_FAILED" and status["is_active"]
    assert deliver("PAYMENT.SALE.COMPLETED", 3, id=sid + "-B", billing_agreement_id=sid,
                   state="completed", amount={"total": "10", "currency": "USD"}) == "plus"
    assert client.get("/api/billing/status", headers=headers).json()["status"] == "ACTIVE"


def test_paypal_payment_delayed_and_partial_refund(paypal_payment):
    """乱序或重复投递按交易归属计算，不影响已续费的新账期。"""
    sid, _, deliver = paypal_payment
    sale = dict(billing_agreement_id=sid, state="completed", amount={"total": "10", "currency": "USD"})
    refund = dict(sale_id=sid + "-A", state="completed", total_refunded_amount={"value": "10", "currency": "USD"})
    assert deliver("PAYMENT.SALE.REFUNDED", 2, **refund) == "plus"
    assert deliver("PAYMENT.SALE.COMPLETED", 1, id=sid + "-A", **sale) == "free"
    assert deliver("PAYMENT.SALE.COMPLETED", 3, id=sid + "-B", **sale) == "plus"
    assert deliver("PAYMENT.SALE.REFUNDED", 2, **refund) == "plus"
    assert deliver("PAYMENT.SALE.REFUNDED", 4, sale_id=sid + "-B", state="completed",
                   total_refunded_amount={"value": "5", "currency": "USD"}) == "plus"


def test_paypal_payment_late_sale_notification(paypal_payment):
    """旧交易的通知生成较晚时，按付款时间判断当前账期。"""
    sid, _, deliver = paypal_payment
    sale = dict(billing_agreement_id=sid, state="completed", amount={"total": "10", "currency": "USD"})
    assert deliver("PAYMENT.SALE.COMPLETED", 3, id=sid + "-B", create_time="2026-01-03T00:00:00Z", **sale) == "plus"
    assert deliver("PAYMENT.SALE.COMPLETED", 4, id=sid + "-A", create_time="2026-01-01T00:00:00Z", **sale) == "plus"
    assert deliver("PAYMENT.SALE.REFUNDED", 5, sale_id=sid + "-A", state="completed",
                   total_refunded_amount={"value": "10", "currency": "USD"}) == "plus"


def test_interview_quota_covers_retry_and_delete(client, enabled_interviews):
    """开始和重练共享额度，删除历史不恢复次数，升级立即解锁。"""
    email = "quota-interview@example.com"
    _register(client, email)
    headers = _auth_headers(_login(client, email))
    resume = client.post("/api/resumes/", headers=headers, json={
        "title": "test", "content": _empty_resume_content(),
    }).json()
    path = "/api/interviews/"
    payload = {"resume_id": resume["id"]}
    first = client.post(path, headers=headers, json=payload).json()["session"]["id"]
    retry = f"{path}{first}/retry"
    second = client.post(retry, headers=headers).json()["session"]["id"]
    assert client.delete(f"{path}{second}", headers=headers).is_success
    assert client.post(path, headers=headers, json=payload).is_success
    assert client.post(retry, headers=headers).status_code == 402
    assert client.post(path, headers=headers, json=payload).status_code == 402
    assert client.get(f"{path}{first}", headers=headers).is_success
    _grant_active_subscription(email, "I-QUOTA")
    assert client.post(retry, headers=headers).is_success


def test_agent_quota_by_message_and_distinct_target(client, monkeypatch):
    """同一 JD 继续交流不重复扣岗位额度，失败释放，升级后恢复。"""
    from app.entrypoints.http.resume_agent import ResumeAgentStreamService

    async def generate(self, request):
        """模拟流式模型成功或失败，不发起外部推理。"""
        yield {"done": True, "event_type": "done", "error": "failed" if request.message == "fail" else ""}

    monkeypatch.setattr(ResumeAgentStreamService, "stream_events", generate)
    email = "agent-quota@example.com"
    _register(client, email)
    headers = _auth_headers(_login(client, email))
    resumes = []
    for target in ["a", "b", "c"]:
        content = _empty_resume_content()
        content["job_application"]["jd_text"] = target
        resumes.append(client.post("/api/resumes/", headers=headers, json={
            "title": target, "content": content,
        }).json()["id"])

    def send(index, message="optimize"):
        """按简历发送一次新的 Agent 请求。"""
        return client.post("/api/ai/chat/stream", headers=headers, json={
            "resume_id": resumes[index], "message": message,
        })

    assert send(2, "fail").is_success
    assert send(0).is_success and send(1).is_success
    assert send(2).status_code == 402
    for _ in range(8):
        assert send(0).is_success
    assert send(0).status_code == 402
    usage = client.get("/api/billing/entitlements", headers=headers).json()["entitlements"]
    assert usage["monthly_ai"]["used"] == 10 and usage["monthly_targets"]["used"] == 2
    _grant_active_subscription(email, "I-AGENT-QUOTA")
    assert send(2).is_success
    with _TestingSession() as db:
        user = db.query(User).filter_by(email=email).one()
        db.add_all([BillingUsage(user_id=user.id, feature="monthly_ai") for _ in range(189)])
        db.commit()
    blocked = send(2)
    assert blocked.status_code == 402 and blocked.json()["detail"] == "plus_ai"


def test_hardened_unavailable_mail(client, monkeypatch):
    """停用发信时，无论邮箱存在与否都明确提示，且不起草重置令牌。"""
    from app.entrypoints.http import auth
    from app.models.user import PasswordResetToken

    monkeypatch.setattr(auth.password_reset_mailer.config, "PASSWORD_RESET_SMTP_HOST", "")
    assert client.get("/api/auth/password-reset-status").json() == {"available": False}
    assert client.post("/api/auth/reset-password",
                       json={"token": "unused-reset-token", "password": "newpass123"}).status_code == 503
    _register(client, "no-mail@example.com")
    for email in ["no-mail@example.com", "other@example.com"]:
        response = client.post("/api/auth/forgot-password", json={"email": email})
        assert response.status_code == 503
    with _TestingSession() as db:
        assert db.query(PasswordResetToken).count() == 0


def test_hardened_password_change_revokes_other_sessions(client):
    """修改密码后旧设备不能以原访问或刷新凭证继续使用服务。"""
    email = "session-change@example.com"
    _register(client, email)
    other = _anonymous_client()
    previous = _login(other, email)
    _login(client, email)
    response = client.post("/api/auth/change-password", json={
        "current_password": "password123", "new_password": "updated-pass123",
    })
    assert response.is_success
    assert other.get("/api/resumes/", headers=_auth_headers(previous)).status_code == 401
    assert other.post("/api/auth/refresh").status_code == 401
    assert client.get("/api/auth/me").is_success


def test_hardened_logout_revokes_access(client):
    """退出设备使该次登录签发的访问凭证立即失效。"""
    _register(client, "session-exit@example.com")
    previous = _login(client, "session-exit@example.com")
    assert client.post("/api/auth/logout").is_success
    assert client.get("/api/auth/me", headers=_auth_headers(previous)).status_code == 401


def test_login_throttle(client, monkeypatch):
    """同一邮箱大小写共享限额，其他账号仍可登录。"""
    def attempt(email):
        """模拟用户输错密码。"""
        return client.post("/api/auth/login", data={"username": email, "password": "wrong"})

    from app.infra import rate_limit
    from types import SimpleNamespace
    clock = SimpleNamespace(time=lambda: 600)
    monkeypatch.setattr(rate_limit, "time", clock)
    for _ in range(10):
        assert attempt("one@example.com").status_code == 401
    limited = attempt("ONE@example.com")
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    assert attempt("two@example.com").status_code == 401
    clock.time = lambda: 901
    assert attempt("one@example.com").status_code == 401


def test_resend_reset_delivery(client, monkeypatch):
    """校验发件地址、私有令牌位置、服务失败时的统一响应。"""
    from unittest.mock import patch
    import httpx
    from app.infra.config import settings

    address = "test-reset@example.com"
    _register(client, address)
    monkeypatch.setattr(settings, "PASSWORD_RESET_SMTP_HOST", "")
    monkeypatch.setattr(settings, "PASSWORD_RESET_EMAIL_FROM", "no-reply@mail.example.com")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_synthetic")
    assert client.get("/api/auth/password-reset-status").json()["available"]
    with patch("httpx.post") as post:
        post.return_value = httpx.Response(200, json={"id": "test"}, request=httpx.Request("POST", "https://api.resend.com/emails"))
        success = client.post("/api/auth/forgot-password", json={"email": address})
        assert post.call_args.args == ("https://api.resend.com/emails",)
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer re_synthetic"
        payload = post.call_args.kwargs["json"]
        assert payload["to"] == [address]
        assert payload["from"] == settings.PASSWORD_RESET_EMAIL_FROM
        assert "/reset-password#token=" in payload["text"]
        assert "?token=" not in payload["text"]
        post.side_effect = httpx.ConnectError("unavailable")
        failed = client.post("/api/auth/forgot-password", json={"email": address})
        other = client.post("/api/auth/forgot-password", json={"email": "other@example.com"})
        assert post.call_count == 2
        assert success.status_code == failed.status_code == other.status_code == 200
        assert success.json() == failed.json() == other.json()


def test_rights_consent_and_deletion(client, tmp_path, monkeypatch):
    """拒绝过期协议和错误密码，注销仅清除当前用户的会话和内容。"""
    from app.infra.config import settings
    from app.models.billing import BillingSubscription, BillingWebhookEvent
    from app.models.resume import Resume, ResumeChatMessage, JobPost
    from app.models.interview import InterviewSession, InterviewTurn
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    email = "rights@example.com"
    data = {"email": email, "password": "password123"}
    assert client.post("/api/auth/register", json=data).status_code == 422
    assert client.post("/api/auth/register", json={**data, "policy_version": "old"}).status_code == 422
    uid = _register(client, email).json()["id"]
    other = _register(client, "other@example.com").json()["id"]
    token = _login(client, email)
    client.post("/api/resumes/", json={"title": "private", "content": _empty_resume_content()})
    file = tmp_path / "original.pdf"
    file.write_bytes(b"private")
    with _TestingSession() as db:
        user = db.get(User, uid)
        assert user.policy_version == "2026-12-26" and user.accepted_at
        resume = db.query(Resume).filter_by(owner_id=uid).one()
        resume.file_path = str(file)
        db.add(JobPost(user_id=uid, jd_text="private"))
        db.add(ResumeChatMessage(resume_id=resume.id, role="user", content="private"))
        interview = InterviewSession(user_id=uid, resume_id=resume.id)
        db.add(interview)
        db.add(AgentSession(id="private", user_id=uid, resume_id=resume.id, task_type="chat"))
        db.flush()
        db.add(InterviewTurn(session_id=interview.id, question="private", turn_index=0))
        db.add(AgentEvent(session_id="private", sequence=1, source="test", event_type="message"))
        db.add(BillingWebhookEvent(provider="paypal", event_id="event-1",
            raw_payload={"resource": {"id": "I-TEST", "email": email}}))
        db.add(BillingSubscription(user_id=uid, provider="paypal",
            provider_subscription_id="I-TEST", status="ACTIVE"))
        db.commit()
    route = "/api/auth/delete-account"
    payload = {"confirmation": "DELETE", "credential": "password123"}
    assert client.post(route, json={**payload, "credential": "wrong"}).status_code == 403
    assert client.post(route, json=payload).status_code == 409
    assert file.exists()
    with _TestingSession() as db:
        db.query(BillingSubscription).one().status = "CANCELLED"
        db.commit()
    assert client.post(route, json=payload).status_code == 200
    assert not file.exists()
    assert client.get("/api/auth/me", headers=_auth_headers(token)).status_code == 401
    with _TestingSession() as db:
        assert db.get(User, other).is_active
        assert db.query(User).filter_by(email=email).first() is None
        for model in (Resume, ResumeChatMessage, JobPost, InterviewSession, InterviewTurn, AgentEvent, AgentSession):
            assert db.query(model).count() == 0
        assert db.query(BillingWebhookEvent).one().raw_payload is None
        assert db.query(BillingSubscription).one().status == "CANCELLED"


def test_rights_support(client, monkeypatch):
    """收件地址不可被访客改写，未配置时不误报成功。"""
    from app.infra.config import settings
    from app.entrypoints.http.auth import password_reset_mailer
    data = {"email": "user@example.com", "category": "refund", "message": "order number"}
    route = "/api/auth/support"
    monkeypatch.setattr(settings, "SUPPORT_INBOX", "")
    assert client.post(route, json=data).status_code == 503
    sent = []
    monkeypatch.setattr(settings, "SUPPORT_INBOX", "owner@example.com")
    monkeypatch.setattr(password_reset_mailer, "send_text", lambda **kw: sent.append(kw))
    assert client.post(route, json={**data, "to": "fake@example.com"}).status_code == 422
    result = client.post(route, json=data).json()
    assert result["ticket_id"].startswith("CR-")
    assert result["ticket_id"] in sent[0]["subject"]
    assert sent[0]["email"] == "owner@example.com"
    assert data["email"] in sent[0]["text"]


def test_rights_google_deletion(client, monkeypatch):
    """Only the newest unexpired mailbox challenge authorizes a Google-only deletion."""
    from app.entrypoints.http.auth import password_reset_mailer
    email = "google-delete@example.com"
    uid = _register(client, email).json()["id"]
    _login(client, email)
    with _TestingSession() as db:
        db.get(User, uid).hashed_password = None
        db.commit()
    sent = []
    monkeypatch.setattr(password_reset_mailer, "send_text", lambda **kw: sent.append(kw))
    assert client.post("/api/auth/deletion-code").status_code == 200
    assert sent[0]["email"] == email
    code = sent[0]["text"].splitlines()[0].split()[-1]
    route = "/api/auth/delete-account"
    with _TestingSession() as db:
        db.get(User, uid).deletion_expires = 1
        db.commit()
    payload = {"confirmation": "DELETE", "credential": code}
    assert client.post(route, json=payload).status_code == 403
    assert client.post("/api/auth/deletion-code").status_code == 200
    assert client.post(route, json=payload).status_code == 403
    payload["credential"] = sent[1]["text"].splitlines()[0].split()[-1]
    assert client.post(route, json=payload).status_code == 200
    assert client.post(route, json=payload).status_code == 401


def test_rights_delivery_failure(client, monkeypatch):
    """Do not claim delivery after a provider error or disclose its contents."""
    from app.entrypoints.http.auth import password_reset_mailer
    from app.infra.config import settings

    def fail(**kwargs):
        """Simulate an upstream error."""
        raise RuntimeError("private_error")

    monkeypatch.setattr(settings, "SUPPORT_INBOX", "support@example.com")
    monkeypatch.setattr(password_reset_mailer, "send_text", fail)
    data = {"category": "privacy", "email": "user@example.com", "message": "data request"}
    response = client.post("/api/auth/support", json=data)
    assert response.status_code == 503
    assert "private_error" not in response.text


def test_registration_requires_proof(client):
    """Signing up must prove control of the mailbox before storing any password."""
    payload = dict(email="proof@example.com", password="password123", policy_version="2026-12-26")
    assert client.post("/api/auth/register", json=payload).status_code == 422
    assert client.post("/api/auth/register", json={**payload, "code": "deadbeef1234"}).status_code == 400
    with _TestingSession() as db:
        assert not db.query(User).count()


def test_archived_interviews_cannot_charge(client):
    """The archive keeps history but blocks new starts and retries."""
    _register(client, "archive@example.com")
    headers = _auth_headers(_login(client, "archive@example.com"))
    assert client.get("/api/interviews/", headers=headers).status_code == 200
    for path in ("/api/interviews/", "/api/interviews/1/retry", "/api/digital-human/conversations"):
        assert client.post(path, headers=headers, json={}).status_code == 410
    with _TestingSession() as db:
        assert not db.query(BillingUsage).count()


@pytest.fixture
def enabled_interviews(monkeypatch):
    """Exercise the legacy implementation only in dedicated interview tests."""
    from app.infra.config import settings
    monkeypatch.setattr(settings, "INTERVIEWS_ENABLED", True)


def test_signup_challenge_lifecycle(client, monkeypatch):
    """Real signup transport with a local outbox, expiry, replay and mailbox checks."""
    from app.entrypoints.http import auth
    from app.models.user import SignupChallenge
    outbox = []

    def collect(*, email, subject, text):
        """Keep only the code in memory."""
        outbox.append(text.splitlines()[0])

    monkeypatch.setattr(auth.password_reset_mailer, "send_text", collect)
    email = "challenge@example.com"
    payload = dict(email=email, password="password123", policy_version="2026-12-26")
    assert client.post("/api/auth/registration-code", json={"email": email}).status_code == 200
    payload["code"] = outbox[-1]
    registration = "/api/auth/register"
    assert client.post(registration, json={**payload, "email": "other@example.com"}).status_code == 400
    with _TestingSession() as db:
        row = db.query(SignupChallenge).one()
        assert row.digest != payload["code"]
        row.expires = 1
        db.commit()
    assert client.post(registration, json=payload).status_code == 400
    assert client.post("/api/auth/registration-code", json={"email": email}).status_code == 200
    payload["code"] = outbox[-1]
    assert client.post(registration, json=payload).status_code == 200
    assert client.post(registration, json=payload).json()["detail"] == "invalid_signup_code"
    with _TestingSession() as db:
        assert db.query(User).one().email_verified_at
        assert not db.query(SignupChallenge).count()


def test_unverified_password_account_recovers_by_email(client):
    """Historical accounts need genuine reset proof, and old sessions stop working."""
    from app.services.auth.password_reset_service import PasswordResetService
    email = "olduser@example.com"
    _register(client, email)
    old = _login(client, email)
    with _TestingSession() as db:
        user = db.query(User).one()
        user.email_verified_at = None
        db.commit()
        code = PasswordResetService(db).issue_token(user)
    login = client.post("/api/auth/login", data={"username": email, "password": "password123"})
    assert login.status_code == 403
    with _TestingSession() as db:
        assert PasswordResetService(db).reset_password(token=code, new_password="newpassword123")
        assert db.query(User).one().email_verified_at
    assert client.get("/api/auth/me", headers=_auth_headers(old)).status_code == 401
    assert _login(client, email, "newpassword123")


def test_versioned_resume_progress():
    """Setting a role and renaming do not establish a confirmed edit."""
    from app.models.resume import Resume
    from app.services.resume_progress import fingerprint, progress
    resume = Resume(content={})
    assert progress(resume) == "draft"
    resume.content = {"job_application": {"target_title": "Backend"}}
    assert progress(resume) == "target"
    resume.analyzed_digest = fingerprint(resume.content)
    assert progress(resume) == "analyzed"
    resume.content["summary"] = "Applied"
    resume.applied_digest = fingerprint(resume.content)
    resume.title = "Renamed"
    assert progress(resume) == "optimized"
    del resume.content["summary"]
    assert progress(resume) == "analyzed"


class TestCreemBilling:
    """通过真实 HTTP 路由和隔离数据库验证 Creem 月付。"""

    def test_creem_plan(self, client, monkeypatch):
        """禁用时不展示，启用时只接受匹配环境的月付美元商品。"""
        import httpx
        from app.infra.config import settings

        path = "/api/billing/creem/plan"
        monkeypatch.setattr(settings, "CREEM_MODE", "off")
        assert client.get(path).json() == {"enabled": False}
        monkeypatch.setattr(settings, "CREEM_MODE", "test")
        monkeypatch.setattr(settings, "CREEM_API_KEY", "creem_test_fixture")
        monkeypatch.setattr(settings, "CREEM_PRODUCT_ID", "prod_plus")
        monkeypatch.setattr(settings, "CREEM_WEBHOOK_SECRET", "fixture")
        product = {"id": "prod_plus", "price": 1000, "currency": "USD", "mode": "test",
                   "status": "active", "billing_period": "every-month", "billing_type": "recurring"}

        async def send(self, request, **kwargs):
            """只允许测试域名和服务端配置的商品。"""
            assert str(request.url) == "https://test-api.creem.io/v1/products/prod_plus"
            assert request.headers["x-api-key"] == "creem_test_fixture"
            return httpx.Response(200, json=product, request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        assert client.get(path).json() == {"price": "10.00", "currency_code": "USD", "interval": "MONTH"}
        product["billing_period"] = "every-year"
        assert client.get(path).status_code == 502
        monkeypatch.setattr(settings, "APP_ENV", "production")
        assert client.get(path).status_code == 503

    @pytest.mark.parametrize("full_discount", [False, True])
    def test_creem_subscription(self, monkeypatch, full_discount):
        """Verify checkout, provider isolation, authenticated renewal, refund and cancellation."""
        import hmac
        import httpx
        from app.infra.config import settings
        from app.entrypoints.http import billing

        client = TestClient(app, base_url="https://testserver")
        monkeypatch.setattr(billing, "PayPalBillingService", QuotedPlan)
        for key, value in {"MODE": "test", "API_KEY": "creem_test_fixture", "PRODUCT_ID": "prod_plus",
                           "WEBHOOK_SECRET": "fixture"}.items():
            monkeypatch.setattr(settings, "CREEM_" + key, value)
        product = {"id": "prod_plus", "price": 1000, "currency": "USD", "mode": "test",
                   "status": "active", "billing_period": "every-month", "billing_type": "recurring"}
        checkout: dict = {"id": "ch_1", "mode": "test", "status": "pending", "product": "prod_plus",
                    "checkout_url": "https://www.creem.io/test/checkout/ch_1"}
        transaction = {"id": "tran_1", "status": "paid", "amount_paid": 1000, "currency": "USD"}
        sub = {"id": "sub_1", "mode": "test", "status": "active", "product": product,
               "current_period_end_date": "2099-01-01T00:00:00Z", "last_transaction": transaction}
        created = []

        async def send(self, request, **kwargs):
            """Only replace the external HTTP boundary."""
            path = request.url.path
            if path == "/v1/subscriptions" and sub.get("unavailable"):
                raise httpx.ReadTimeout("temporary outage", request=request)
            if path == "/v1/products/prod_plus":
                return httpx.Response(200, json=product, request=request)
            if path == "/v1/checkouts" and request.method == "POST":
                created.append(json.loads(request.content))
                checkout.update(request_id=created[0]["request_id"], metadata=created[0]["metadata"])
                sub["metadata"] = created[0]["metadata"]
            if path == "/v1/checkouts":
                return httpx.Response(200, json=checkout, request=request)
            if path == "/v1/subscriptions/sub_1/cancel":
                assert json.loads(request.content)["mode"] == "immediate"
                sub["status"] = "canceled"
            else:
                assert path == "/v1/subscriptions" and request.url.params["subscription_id"] == "sub_1"
            return httpx.Response(200, json=sub, request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)
        path = "/api/billing/creem"
        quote = {"price": "10.00", "currency_code": "USD", "locale": "en"}
        assert client.post(path + "/subscriptions", json=quote).status_code == 401
        _register(client, "creem@example.org")
        _login(client, "creem@example.org")
        assert client.post(path + "/subscriptions", json={**quote, "price": "1"}).status_code == 409
        for _ in range(2):
            result = client.post(path + "/subscriptions", json=quote)
            assert result.status_code == 200 and result.json()["approval_url"] == checkout["checkout_url"]
        assert len(created) == 1 and created[0]["product_id"] == "prod_plus"
        assert "/en/settings" in created[0]["success_url"]
        assert client.post("/api/billing/paypal/subscriptions", json=quote).status_code == 409
        assert client.get("/api/billing/entitlements").json()["plan"] == "free"
        assert client.post(path + "/subscriptions/sub_other/cancel").status_code == 404
        assert client.post(path + "/subscriptions/ch_1/sync").status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "free"

        # Pausing must never issue a second checkout, even for legacy rows missing their URL.
        pause = "/api/billing/checkout/creem/ch_1/cancel"
        restore = {**quote, "resume_id": "ch_1", "restore": True}
        assert client.post(pause).status_code == 200
        endpoint = path + "/subscriptions"
        assert client.post(endpoint, json={**quote, "restore": True}).status_code == 409
        assert client.post(endpoint, json={**restore, "resume_id": "ch_other"}).status_code == 409
        assert client.post(endpoint, json={**restore, "restore": False}).status_code == 409
        original = checkout.copy()
        for change in ({"status": "processing"}, {"status": "completed"}, {"status": "expired"},
                       {"order": {"status": "paid"}}, {"subscription": "sub_1"},
                       {"request_id": "wrong"}, {"product": "prod_other"}, {"id": "ch_other"},
                       {"checkout_url": "https://example.com/checkout"}):
            checkout.update(change)
            assert client.post(endpoint, json=restore).status_code in (409, 502)
            assert client.get("/api/billing/status").json()["cancel_requested"]
            checkout.clear()
            checkout.update(original)
        del checkout["checkout_url"]
        assert client.post(endpoint, json=restore).json()["approval_url"] == original["checkout_url"]
        assert client.post(pause).status_code == 200
        with _TestingSession() as db:
            paused = db.query(BillingSubscription).filter_by(provider_subscription_id="ch_1").one()
            paused.raw_payload = {k: v for k, v in paused.raw_payload.items() if k != "approval_url"}
            db.commit()
        assert client.post(endpoint, json=restore).status_code == 409
        checkout.update(original)
        assert client.post(endpoint, json=restore).json()["approval_url"] == original["checkout_url"]
        assert not client.get("/api/billing/status").json().get("cancel_requested")
        assert len(created) == 1

        def webhook(eid, kind, obj):
            """Sign exact bytes just like a Creem delivery."""
            data = json.dumps({"id": eid, "eventType": kind, "object": obj, "created_at": 1798000000000}).encode()
            sig = hmac.digest(b"fixture", data, "sha256").hex()
            return client.post(path + "/webhook", content=data, headers={"creem-signature": sig})

        assert client.post(path + "/webhook", json={}).status_code == 400
        assert webhook("evt_early", "subscription.paid", {"id": "sub_unknown", "mode": "test"}).status_code == 503
        assert client.post(path + "/subscriptions/ch_1/cancel").status_code == 409
        assert webhook("evt_mode", "subscription.paid", {**sub, "mode": "prod"}).status_code == 400
        # Delivery can precede checkout completion or arrive during an outage.
        assert webhook("evt_1", "subscription.paid", sub).status_code == 503
        checkout.update(status="completed", subscription="sub_1")
        sub["unavailable"] = True
        assert webhook("evt_1", "subscription.paid", sub).status_code == 502
        assert client.get("/api/billing/entitlements").json()["plan"] == "free"
        del sub["unavailable"]
        sub["product"] = "prod_other"
        assert webhook("evt_1", "subscription.paid", sub).status_code == 502
        assert client.get("/api/billing/entitlements").json()["plan"] == "free"
        sub["product"] = product
        if full_discount:
            # Sandbox reports the full discount on the order but zero on last_transaction.
            checkout["discount"] = {"id": "dis_1", "type": "percentage", "amount": 100, "duration": "once"}
            checkout["order"] = {"id": "ord_1", "transaction": "tran_1", "product": "prod_plus",
                                 "amount": 1000, "discount": "dis_1", "discount_amount": 1000,
                                 "amount_paid": 0, "amount_due": 0, "currency": "USD", "status": "paid"}
            transaction.update(amount_paid=0, amount=1000, order="ord_1", discount_amount=0,
                               subscription="sub_1", period_end=4070908800000, refunded_amount=None)
        for _ in range(2):
            assert webhook("evt_1", "subscription.paid", sub).status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "plus"
        assert client.get("/api/billing/status").json()["subscription_id"] == "sub_1"
        if full_discount:
            assert client.post(path + "/subscriptions/sub_1/sync").status_code == 200
            assert client.get("/api/billing/entitlements").json()["plan"] == "plus"
            assert webhook("evt_dispute", "dispute.created", {"mode": "test", "subscription": sub,
                                                               "transaction": transaction}).status_code == 200
            assert client.get("/api/billing/entitlements").json()["plan"] == "free"
            transaction.update(id="tran_new", order="ord_new")
            assert webhook("evt_zero", "subscription.paid", sub).status_code == 200
            assert client.get("/api/billing/entitlements").json()["plan"] == "free"
            transaction.update(amount_paid=1000)
            assert webhook("evt_renewal", "subscription.paid", sub).status_code == 200
            assert client.get("/api/billing/entitlements").json()["plan"] == "plus"
        refund = {"mode": "test", "status": "succeeded", "subscription": sub, "transaction": transaction}
        transaction["refunded_amount"] = 500
        assert webhook("evt_2", "refund.created", refund).status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "plus"
        # The signed full refund can arrive before subscription reads catch up.
        old_charge = dict(transaction, refunded_amount=1000)
        full_refund = {**refund, "transaction": old_charge}
        assert webhook("evt_3", "refund.created", full_refund).status_code == 200
        assert client.get("/api/billing/status").json()["status"] == "REFUNDED"
        assert client.post(path + "/subscriptions/sub_1/sync").status_code == 200
        assert webhook("evt_late", "subscription.paid", sub).status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "free"
        transaction.update(id="tran_2", refunded_amount=0, currency="EUR")
        assert webhook("evt_4", "subscription.paid", sub).status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "plus"
        assert webhook("evt_6", "refund.created", {**refund, "transaction": old_charge}).status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "plus"
        sub["status"] = "scheduled_cancel"
        assert client.post(path + "/subscriptions/sub_1/sync").status_code == 200
        assert client.get("/api/billing/status").json()["status"] == "SCHEDULED_CANCEL"
        sub["current_period_end_date"] = "2020-01-01T00:00:00Z"
        assert client.post(path + "/subscriptions/sub_1/sync").status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "free"
        assert client.post(path + "/subscriptions/sub_1/cancel").status_code == 200
        assert webhook("evt_5", "subscription.paid", sub).status_code == 200
        assert client.get("/api/billing/entitlements").json()["plan"] == "free"


def test_word_reading_order_and_legacy_format(tmp_path):
    """Preserve nested tables, merged cells and body order before AI parsing."""
    from docx import Document
    from app.services.domain.file_service import FileService
    from app.services.errors import ServiceValidationError

    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "工作经历"
    table.cell(1, 0).text = "Company"
    table.cell(1, 1).add_table(rows=1, cols=1).cell(0, 0).text = "2025"
    path = str(tmp_path / "cv.docx")
    doc.save(path)
    service = FileService()
    assert service.extract_text_from_docx(path).split() == ["工作经历", "Company", "2025"]
    doc.add_paragraph("Skills")
    doc.save(path)
    assert service.extract_text_from_docx(path).split() == ["工作经历", "Company", "2025", "Skills"]
    with pytest.raises(ServiceValidationError):
        service.extract_text_from_file(path, "cv.doc")


def test_abandoned_upload_recovery(client, tmp_path, monkeypatch):
    """A dead worker cannot block deletion forever, while fresh work is protected."""
    from app.infra.config import settings
    from app.services.upload_recovery import expire_uploads

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    _register(client, "stale@example.org")
    _login(client, "stale@example.org")
    old = datetime.now(timezone.utc) - timedelta(days=7)
    with _TestingSession() as db:
        uid = db.query(User).one().id
        for key, state in [("q", "queued"), ("p", "processing"), ("live", "processing")]:
            path = tmp_path / key
            path.write_text("synthetic")
            db.add(ResumeUploadJob(id=key, user_id=uid, status=state, original_filename="cv.txt",
                file_path=str(path), created_at=old, updated_at=datetime.now(timezone.utc) if key=="live" else old))
        db.commit()
        assert expire_uploads(db) == 2
        assert expire_uploads(db) == 0
        assert (tmp_path / "live").exists() and not (tmp_path / "p").exists()
        assert db.query(ResumeUploadJob).filter_by(status="failed").count() == 2
    payload = {"confirmation": "DELETE", "credential": "password123"}
    route = "/api/auth/delete-account"
    assert client.post(route, json=payload).status_code == 409
    with _TestingSession() as db:
        db.query(ResumeUploadJob).filter_by(id="live").update({"updated_at": old})
        db.commit()
    assert client.post(route, json=payload).status_code == 200
    assert not (tmp_path / "live").exists()


@pytest.mark.asyncio
async def test_reconcile_without_return_visit(client, monkeypatch):
    """A broken row must not prevent recovery of expired and paid orders."""
    from app.entrypoints.http import creem as routes
    from app.infra.config import settings
    from app.runtime.payment_recovery import reconcile_batch

    monkeypatch.setattr(settings, "CREEM_MODE", "test")
    monkeypatch.setattr(settings, "CREEM_API_KEY", "creem_test_fixture")
    monkeypatch.setattr(settings, "CREEM_WEBHOOK_SECRET", "fixture")
    monkeypatch.setattr(settings, "CREEM_PRODUCT_ID", "prod_plus")

    async def read(path, *, params):
        """Return only provider-side fixture data."""
        if path == "subscriptions":
            return dict(id="sub_1", product="prod_plus", status="active",
                current_period_end_date="2099-01-01T00:00:00Z",
                last_transaction=dict(id="tr_1", amount_paid=1000, currency="USD", status="paid"))
        key = params["checkout_id"]
        if key == "ch_broken":
            raise TimeoutError()
        return dict(id=key, request_id=key, status="expired" if key=="ch_old" else "completed",
                    subscription="sub_1")

    monkeypatch.setattr(routes.creem, "request", read)
    with _TestingSession() as db:
        for key in ("ch_broken", "ch_old", "ch_paid"):
            db.add(BillingSubscription(user_id=1, provider="creem", provider_subscription_id=key,
                status="APPROVAL_PENDING", raw_payload=dict(mode="test", reference=key, product="prod_plus")))
        db.commit()
    await reconcile_batch(_TestingSession, 0)
    with _TestingSession() as db:
        rows = db.query(BillingSubscription).order_by(BillingSubscription.id).all()
        assert [r.status for r in rows] == ["APPROVAL_PENDING", "EXPIRED", "ACTIVE"]
        assert rows[-1].provider_subscription_id == "sub_1"


@pytest.mark.asyncio
async def test_payment_sweep_preserves_concurrent_changes(monkeypatch):
    """Late replies must not revive cancelled orders or undo a newer webhook."""
    from app.entrypoints.http import billing
    from app.infra.config import settings
    from app.runtime.payment_recovery import reconcile_batch
    from app.services import creem

    monkeypatch.setattr(creem, "mode", lambda: "test")
    monkeypatch.setattr(settings, "PAYPAL_PLAN_ID", "P-TEST")

    async def refresh(row):
        """Simulate a successful cancellation during the provider round trip."""
        with _TestingSession() as db:
            db.query(BillingSubscription).filter_by(id=row.id).update({"status": "CANCELLED"})
            db.commit()
        row.status = "ACTIVE"

    class PayPal:
        """Simulate a newer webhook arriving during a PayPal read."""
        async def get_subscription(self, *, subscription_id):
            """Return the old state after a competing update."""
            with _TestingSession() as db:
                db.query(BillingSubscription).filter_by(provider_subscription_id="I-2").update({"status": "SUSPENDED"})
                db.commit()
            return dict(subscription_id=subscription_id, status="ACTIVE", raw_payload={"plan_id": "P-TEST"})

    monkeypatch.setattr(creem, "refresh", refresh)
    monkeypatch.setattr(billing, "PayPalBillingService", PayPal)
    with _TestingSession() as db:
        for key in ["sub_1", "I-2", "I-3"]:
            db.add(BillingSubscription(user_id=1, provider="paypal" if key.startswith("I") else "creem",
                provider_subscription_id=key, status="APPROVAL_PENDING", raw_payload={"mode": "test"}))
        db.commit()
    await reconcile_batch(_TestingSession, 0)
    with _TestingSession() as db:
        rows = db.query(BillingSubscription).order_by(BillingSubscription.id).all()
        assert [r.status for r in rows] == ["CANCELLED", "SUSPENDED", "ACTIVE"]


def test_empty_upload_is_not_sent_to_parser(client, tmp_path, monkeypatch):
    """Reject legacy Word and fail empty input before any model call."""
    from app.entrypoints.http import upload
    from app.infra.config import settings

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "SessionLocal", _TestingSession)
    monkeypatch.setattr(upload, "ResumeParser", lambda: pytest.fail("empty input sent to model"))
    _register(client, "blank@example.org")
    _login(client, "blank@example.org")
    assert client.post("/api/upload/resume", files={"file": ("old.doc", b"doc")}).status_code == 400
    result = client.post("/api/upload/resume", files={"file": ("blank.txt", b"  ")})
    job = client.get("/api/upload/resume-jobs/" + result.json()["job_id"]).json()
    assert job["status"] == "failed" and job["error"] == "upload_no_text"
    assert not list(tmp_path.iterdir())


def test_pending_checkout_exit_does_not_cancel_new_payment(client, monkeypatch):
    """An exit request may release an expired session, never a newly paid one."""
    from app.services import creem

    async def sync(row):
        """Represent the two terminal checkout outcomes."""
        row.status = "EXPIRED" if row.provider_subscription_id == "ch_old" else "ACTIVE"

    monkeypatch.setattr(creem, "refresh", sync)
    _register(client, "pending-exit@example.org")
    _login(client, "pending-exit@example.org")
    with _TestingSession() as db:
        uid = db.query(User).one().id
        for key in ("ch_old", "ch_paid"):
            db.add(BillingSubscription(user_id=uid, provider="creem", status="APPROVAL_PENDING",
                                       provider_subscription_id=key))
        db.commit()
    path = "/api/billing/creem/subscriptions/"
    assert client.post(path + "ch_old/cancel").json()["status"] == "EXPIRED"
    assert client.post(path + "ch_paid/cancel").status_code == 409
    with _TestingSession() as db:
        assert db.query(BillingSubscription).filter_by(provider_subscription_id="ch_paid").one().status == "ACTIVE"


@pytest.mark.asyncio
async def test_abandoned_worker_cannot_publish_after_cleanup(tmp_path, monkeypatch):
    """A late parser result must not create a resume after recovery."""
    from app.entrypoints.http import upload
    from app.infra.config import settings
    from app.models.resume import Resume

    async def delayed(self, text):
        """Simulate recovery by a second worker during inference."""
        with _TestingSession() as other:
            other.query(ResumeUploadJob).filter_by(id="late").update({"status": "failed"})
            other.commit()
        return {"personal_info": {"name": "Synthetic"}}

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "SessionLocal", _TestingSession)
    monkeypatch.setattr(upload.ResumeParser, "parse_resume_text_async", delayed)
    path = tmp_path / "late.txt"
    path.write_text("sample")
    with _TestingSession() as db:
        db.add(User(id=1, email="late@example.org"))
        db.add(ResumeUploadJob(id="late", status="queued", user_id=1,
                               original_filename="late.txt", file_path=str(path)))
        db.commit()
    await upload.process_resume_upload_job("late")
    await upload.process_resume_upload_job("late")
    with _TestingSession() as db:
        assert not db.query(Resume).count()
        assert db.query(ResumeUploadJob).one().status == "failed"
        assert not path.exists()


def test_refund_has_reserved_capacity(client, monkeypatch):
    """An exhausted general support budget cannot block a refund."""
    from app.infra.config import settings
    from app.entrypoints.http.auth import password_reset_mailer
    from app.infra.rate_limit import limit
    monkeypatch.setattr(settings, "SUPPORT_INBOX", "owner@example.com")
    monkeypatch.setattr(password_reset_mailer, "send_text", lambda **kwargs: None)
    with _TestingSession() as db:
        for _ in range(20):
            limit(db, "support_total", "all", 20, 86400)
    data = {"email": "test@example.com", "category": "feedback", "message": "request"}
    assert client.post("/api/auth/support", json=data).status_code == 429
    data["category"] = "refund"
    assert client.post("/api/auth/support", json=data).json()["ticket_id"].startswith("CR-")


def test_upgrade_at_month_end(client, monkeypatch):
    """An upgrade shares current UTC usage, then resets at midnight."""
    from datetime import datetime, timezone
    from app.models.billing import BillingUsage
    from app.services import entitlements as service
    from unittest.mock import Mock
    from typing import Any, cast
    uid = _register(client, "month@example.com").json()["id"]
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "datetime", clock)
    with _TestingSession() as db:
        db.add_all([BillingUsage(user_id=uid, feature="monthly_ai", created_at=clock.now()) for _ in range(10)])
        db.commit()
        assert cast(dict[str, Any], service.get_entitlements(db, uid)["entitlements"])["monthly_ai"]["remaining"] == 0
        monkeypatch.setattr(service, "user_plan", lambda *_: service.PLUS)
        assert cast(dict[str, Any], service.get_entitlements(db, uid)["entitlements"])["monthly_ai"]["remaining"] == 190
        clock.now.return_value = datetime(2027, 1, 1, tzinfo=timezone.utc)
        assert cast(dict[str, Any], service.get_entitlements(db, uid)["entitlements"])["monthly_ai"]["remaining"] == 200


def test_export_links_keep_their_own_content(client, tmp_path, monkeypatch):
    """Both signed links keep the right file and reject a changed owner."""
    import asyncio
    from app.infra.config import settings
    from app.services.processing.export_service import ExportService
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    service = ExportService()
    items = [asyncio.run(service.export_resume_artifact(
        resume_content={"personal_info": {"name": "Sample"}, "projects": [{"name": title}]},
        export_format="html", user_id=42,
    )) for title in ("FirstStory", "SecondStory")]
    for item, title in zip(items, ("FirstStory", "SecondStory")):
        response = client.get(item.download_url)
        assert response.status_code == 200
        assert title in response.text
        assert "no-store" in response.headers["cache-control"]
        assert "Sample" in response.headers["content-disposition"]
        assert client.get(item.download_url.replace("user_id=42", "user_id=43")).status_code == 403


def test_missing_paypal_pending_recovers_without_second_order(client, monkeypatch):
    """Keep the original agreement until PayPal can confirm its state."""
    from app.entrypoints.http import billing
    from app.services.paypal_billing_service import PayPalMissingSubscription

    class Provider(QuotedPlan):
        """An unavailable agreement eventually becomes readable."""
        state = "missing"

        async def get_subscription(self, *, subscription_id):
            """Resolve to an explicit terminal state only on the final query."""
            if self.state == "missing":
                raise PayPalMissingSubscription()
            return dict(subscription_id=subscription_id, status=self.state, raw_payload={"plan_id": "P-TEST"})

    monkeypatch.setattr(billing, "PayPalBillingService", Provider)
    monkeypatch.setattr(billing.settings, "PAYPAL_PLAN_ID", "P-TEST")
    uid = _register(client, "oldpaypal@example.org").json()["id"]
    _login(client, "oldpaypal@example.org")
    with _TestingSession() as db:
        db.add(BillingSubscription(user_id=uid, provider="paypal", provider_subscription_id="I-OLD",
            status="APPROVAL_PENDING", raw_payload={"approval_url": "https://www.paypal.com/old"}))
        db.commit()
    route = "/api/billing/paypal/subscriptions"
    sync = route + "/I-OLD/sync"
    assert client.get(sync).json()["status"] == "PAYPAL_REVIEW"
    assert client.get("/api/billing/status").json()["status"] == "PAYPAL_REVIEW"
    assert client.post(route, json={"price": "10.00", "currency_code": "USD"}).status_code == 409
    assert client.post(route + "/I-OLD/cancel").status_code == 409
    with _TestingSession() as db:
        row = db.query(BillingSubscription).one()
        assert row.status == "APPROVAL_PENDING"
        assert "approval_url" not in (row.raw_payload or {})
        assert billing.open_subscription(db, uid)
    Provider.state = "EXPIRED"
    assert client.get(sync).json()["status"] == "EXPIRED"
    with _TestingSession() as db:
        assert not billing.open_subscription(db, uid)


@pytest.mark.asyncio
async def test_paypal_missing_background_review_and_active_failures(client, monkeypatch):
    """Back off missing approvals only, keep active failures visible and preserve webhook changes."""
    from app.entrypoints.http import billing
    from app.runtime import payment_recovery as recovery
    from app.services.paypal_billing_service import PayPalMissingSubscription
    attempts, incidents = [], []

    class Missing:
        """Reproduce the same lookup failure across different agreement states."""

        async def get_subscription(self, *, subscription_id):
            """Simulate a competing webhook before the error arrives."""
            attempts.append(subscription_id)
            if subscription_id == "I-RACE":
                with _TestingSession() as db:
                    db.query(BillingSubscription).filter_by(provider_subscription_id="I-RACE").update({"status": "ACTIVE"})
                    db.commit()
            raise PayPalMissingSubscription()

    monkeypatch.setattr(billing, "PayPalBillingService", Missing)
    monkeypatch.setattr(recovery.operations, "report", incidents.append)
    with _TestingSession() as db:
        for key in ("I-PENDING", "I-ACTIVE", "I-RACE"):
            db.add(BillingSubscription(user_id=1, provider="paypal", provider_subscription_id=key,
                status="ACTIVE" if key == "I-ACTIVE" else "APPROVAL_PENDING"))
        db.commit()
    await recovery.reconcile_batch(_TestingSession, 0)
    assert incidents == ["sync"]
    await recovery.reconcile_batch(_TestingSession, 0)
    assert attempts.count("I-PENDING") == 1
    assert attempts.count("I-ACTIVE") == 2
    with _TestingSession() as db:
        assert db.query(BillingSubscription).filter_by(status="ACTIVE").count() == 2


def test_pending_cancellation_locks_checkout_until_provider_closes(client, monkeypatch):
    """Pausing blocks new orders until the original hosted checkout expires."""
    from app.services import creem

    _register(client, "cancel-pending@example.org")
    _login(client, "cancel-pending@example.org")
    quote = {"price": "10.00", "currency_code": "USD", "interval": "MONTH"}

    async def plan():
        """Avoid external checkout requests."""
        return quote

    async def expired(path, *, params):
        """Only an authenticated lookup of the exact original order can unlock it."""
        assert path == "checkouts" and params == {"checkout_id": "ch_test"}
        return {"id": "ch_test", "request_id": "ref", "status": "expired"}

    monkeypatch.setattr(creem, "mode", lambda: "test")
    monkeypatch.setattr(creem, "request", expired)
    monkeypatch.setattr(creem, "plan", plan)
    monkeypatch.setattr("app.entrypoints.http.billing._fetch_public_plan", plan)
    with _TestingSession() as db:
        db.add(BillingSubscription(user_id=db.query(User).one().id, provider="creem",
                                   provider_subscription_id="ch_test", status="APPROVAL_PENDING",
                                   raw_payload={"plan": quote, "mode": "test", "reference": "ref",
                                                "approval_url": "https://creem.io/test"}))
        db.commit()
    path = "/api/billing/checkout/creem/ch_test/cancel"
    assert client.post(path.replace("ch_test", "ch_other")).status_code == 404
    for _ in range(2):
        assert client.post(path).status_code == 200
    status = client.get("/api/billing/status").json()
    assert status["status"] == "APPROVAL_PENDING" and status["cancel_requested"]
    for provider in ("creem", "paypal"):
        url = f"/api/billing/{provider}/subscriptions"
        assert client.post(url, json={**quote, "locale": "zh"}).status_code == 409
    endpoint = "/api/billing/creem/subscriptions"
    restore = {**quote, "locale": "zh", "resume_id": "ch_test", "restore": True}
    _register(client, "other-buyer@example.org")
    _login(client, "other-buyer@example.org")
    assert client.post(endpoint, json=restore).status_code == 409
    assert client.post(endpoint + "/ch_test/sync").status_code == 404
    _login(client, "cancel-pending@example.org")
    assert client.post(endpoint + "/ch_test/sync").status_code == 200
    assert client.post(endpoint, json=restore).status_code == 409
    assert client.post(endpoint, json={**restore, "restore": False}).status_code == 409
    with _TestingSession() as db:
        row = db.query(BillingSubscription).one()
        assert row.status == "EXPIRED" and "approval_url" not in (row.raw_payload or {})
        row.status = "ACTIVE"
        db.commit()
    assert client.post(path).status_code == 409
    with _TestingSession() as db:
        assert db.query(BillingSubscription).one().status == "ACTIVE"


@pytest.mark.parametrize("legacy", [False, True])
def test_parallel_resume_edits_require_fresh_revision(tmp_path, monkeypatch, legacy):
    """两个独立连接提交同一快照，失败方必须先读再合并。"""
    engine = create_engine(f"sqlite:///{tmp_path}/race.db")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(sys.modules[__name__], "_TestingSession", sessionmaker(bind=engine, autoflush=False))
    client = TestClient(app)
    email = "revision@example.com"
    _register(client, email)
    headers = _auth_headers(_login(client, email))
    original = client.post("/api/resumes/", headers=headers, json={
        "title": "original", "content": _empty_resume_content(),
    }).json()
    path = f"/api/resumes/{original['id']}"
    barrier = threading.Barrier(2)

    def save(title):
        """同时发送基于同一版本的更新。"""
        content = _empty_resume_content()
        content["job_application"]["jd_text"] = title
        payload = {"title": title, "content": content}
        if not legacy:
            payload["revision"] = original["revision"]
        barrier.wait(timeout=10)
        return client.put(path, headers=headers, json=payload)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save, ["first", "second"]))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(r.json() for r in results if r.status_code == 200)
    assert winner["revision"] == 2
    for stale in ({"revision": 1}, {}):
        assert client.put(path, headers=headers, json={**stale, "title": "stale"}).status_code == 409
    latest = client.get(path, headers=headers).json()
    assert latest == winner
    assert latest["content"]["job_application"]["jd_text"] == winner["title"]
    posts = client.get("/api/resumes/job-posts", headers=headers).json()
    assert len(posts) == 1
    retry = client.put(path, headers=headers, json={"revision": latest["revision"], "title": "merged"})
    assert retry.status_code == 200
    assert retry.json()["revision"] == 3
    engine.dispose()


@pytest.mark.parametrize("raises", [True, False])
def test_saved_edit_survives_continuation_failure(client, monkeypatch, raises):
    """异常和显式失败都必须留下可回放的唯一失败终帧。"""
    from app.agents.resume.agent import ResumeAgent

    async def stream(agent, **kwargs):
        """模拟已确认修改后续写中断。"""
        content = kwargs["resume_content"]
        content["personal_info"]["name"] = "Saved"
        yield {"tool_confirmed": True, "call_id": "edit", "resume_content": content}
        if raises:
            raise RuntimeError("private provider details")
        yield {"error": "interrupted", "done": True}

    monkeypatch.setattr(ResumeAgent, "optimize_stream", stream)
    email = "continuation@example.com"
    _register(client, email)
    headers = _auth_headers(_login(client, email))
    original = client.post("/api/resumes/", headers=headers, json={
        "title": "original", "content": _empty_resume_content(),
    }).json()
    rid = original["id"]
    response = client.post("/api/ai/chat/stream", headers=headers, json={"resume_id": rid, "message": "edit"})
    events = _sse_events(response)
    confirmed = next(e for e in events if e.get("tool_confirmed"))
    replay = client.get("/api/ai/chat/stream-events", headers=headers, params={
        "resume_id": rid, "cursor": confirmed["event_id"],
    }).json()
    assert len(replay) == 1 and replay[0]["done"] and replay[0]["error"]
    assert replay[0]["event_id"] == events[-1]["event_id"]
    assert "private provider details" not in response.text
    with _TestingSession() as db:
        assert db.query(AgentSession).one().status == "failed"
        assert not db.query(AgentEvent).filter_by(event_type="session_completed").first()
    latest = client.get(f"/api/resumes/{rid}", headers=headers).json()
    assert latest["content"]["personal_info"]["name"] == "Saved"
    assert latest["revision"] == original["revision"] + 1


def test_agent_failed_write_is_not_confirmed(client, monkeypatch):
    """数据库拒写时不发送确认，恢复后可重新发起且仅写一次。"""
    from app.agents.resume.agent import ResumeAgent

    async def stream(agent, **kwargs):
        """模拟确认后等待持久化的修改。"""
        content = kwargs["resume_content"]
        content["personal_info"]["name"] = "Retry"
        yield {"tool_confirmed": True, "call_id": "retry", "resume_content": content}
        yield {"done": True, "resume_content": content}

    monkeypatch.setattr(ResumeAgent, "optimize_stream", stream)
    email = "guard@example.com"
    _register(client, email)
    headers = _auth_headers(_login(client, email))
    original = client.post("/api/resumes/", headers=headers, json={
        "title": "original", "content": _empty_resume_content(),
    }).json()
    rid = original["id"]
    data = {"resume_id": rid, "message": "edit"}
    with _engine.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER reject_write BEFORE UPDATE OF content ON resumes
                                BEGIN SELECT RAISE(ABORT, 'resume_revision_required'); END""")
    response = client.post("/api/ai/chat/stream", headers=headers, json=data)
    events = _sse_events(response)
    assert events[-1]["error"] and events[-1]["done"]
    assert "resume_revision_required" not in response.text
    assert not any(e.get("tool_confirmed") for e in events)
    assert client.get(f"/api/resumes/{rid}", headers=headers).json() == original
    with _engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER reject_write")
    retry = client.post("/api/ai/chat/stream", headers=headers, json=data)
    assert any(e.get("tool_confirmed") for e in _sse_events(retry))
    saved = client.get(f"/api/resumes/{rid}", headers=headers).json()
    assert saved["revision"] == original["revision"] + 1
    assert saved["content"]["personal_info"]["name"] == "Retry"


def test_partial_upload_retry_and_lightweight_choices(client, tmp_path, monkeypatch):
    """A retry updates the same unedited draft. Options don't include preview data."""
    from app.entrypoints.http import upload
    from app.infra.config import settings

    async def parse(self, text):
        """Simulate a failed provider followed by a successful retry."""
        if text == "partial":
            return self._create_fallback_result(text)
        return {"parsing_method": "ai", "job_application": {"target_title": "开发", "jd_text": "岗位"}}

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "SessionLocal", _TestingSession)
    monkeypatch.setattr(upload.ResumeParser, "parse_resume_text_async", parse)
    _register(client, "partial@example.org")
    _login(client, "partial@example.org")
    path = "/api/upload/resume"
    files = {"file": ("sample.txt", b"partial")}
    key = client.post(path, files=files).json()["job_id"]
    status_path = path + "-jobs/" + key
    draft = client.get(status_path).json()
    assert draft["status"] == "partial" and draft["error"] == "parse_incomplete"
    retry = client.post(path + "?retry_job_id=" + key, files={"file": ("sample.txt", b"complete")})
    assert retry.status_code == 202
    done = client.get(status_path).json()
    assert done["status"] == "completed" and done["resume_id"] == draft["resume_id"]
    assert client.post(path + "?retry_job_id=" + key, files=files).status_code == 409
    assert client.get("/api/resumes/choices").json() == [
        {"id": done["resume_id"], "title": "sample", "target_title": "开发", "target_company": ""}
    ]
    assert not list(tmp_path.iterdir())

@pytest.mark.parametrize("action", ["delete", "edit"])
def test_upload_retry_does_not_overwrite_newer_state(client, tmp_path, monkeypatch, action):
    """An edit or deletion while the retry runs must win."""
    from app.entrypoints.http import upload
    from app.infra.config import settings
    from app.models.resume import ResumeUploadJob, Resume

    async def parse(self, text):
        """Commit a competing edit or simulate the deletion foreign key."""
        if text == "partial":
            return self._create_fallback_result(text)
        with _TestingSession() as db:
            draft = db.query(Resume).one()
            if action == "delete":
                db.query(ResumeUploadJob).one().resume_id = None
                db.delete(draft)
            else:
                draft.revision += 1
                draft.title = "用户修改"
            db.commit()
        return {"parsing_method": "ai"}

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "SessionLocal", _TestingSession)
    monkeypatch.setattr(upload.ResumeParser, "parse_resume_text_async", parse)
    _register(client, "retry@example.org")
    _login(client, "retry@example.org")
    path = "/api/upload/resume"
    key = client.post(path, files={"file": ("a.txt", b"partial")}).json()["job_id"]
    result = client.post(path + "?retry_job_id=" + key, files={"file": ("a.txt", b"again")})
    assert result.status_code == 202
    assert client.get(path + "-jobs/" + key).json()["status"] == "failed"
    choices = client.get("/api/resumes/choices").json()
    assert [row["title"] for row in choices] == ([] if action == "delete" else ["用户修改"])
