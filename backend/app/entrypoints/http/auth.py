"""
用户认证API端点模块

提供用户注册、登录、令牌刷新等认证相关的API端点。
处理用户身份验证和JWT令牌管理。
"""

import logging
import secrets
import time
from sqlalchemy.exc import IntegrityError
from app.infra.security import hash_session_token
from app.models.user import SignupChallenge
from datetime import timedelta
from time import perf_counter
from typing import Literal, TypedDict, cast

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from app.entrypoints.http.deps import get_current_user
from app.infra.config import settings
from app.infra.rate_limit import limit
from app.infra.database import get_db
from app.infra.security import create_access_token
from app.models.refresh_session import RefreshSession
from app.models.user import User
from app.schemas.auth import (
    AuthSessionResponse, DeleteAccount, PolicyVersion, SupportRequest,
    AuthMessageResponse,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LogoutResponse,
    RefreshTokenRequest,
    ResetPasswordRequest,
    UserCreate,
    UserResponse,
    UserUpdate,
)
from app.services.auth.account_deletion import delete_account, issue_code, locked_account
from app.services.auth import (
    OAuthStateService,
    PasswordResetService,
    SettingsPasswordResetMailer,
)
from app.services.auth.google_identity_link_service import (
    GoogleIdentityLinkError,
    GoogleIdentityLinkService,
)
from app.services.auth.google_oauth_client import (
    GoogleOAuthAuthenticationError,
    GoogleOAuthClient,
    GoogleOAuthConfig,
    GoogleOAuthConfigurationError,
)
from app.services.auth.oauth_state_service import OAuthStateError
from app.services.domain import RefreshSessionService, UserService

logger = logging.getLogger(__name__)

router = APIRouter()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_STR}/auth/login")
oauth_state_service = OAuthStateService()
password_reset_mailer = SettingsPasswordResetMailer()


class CookieKwargs(TypedDict, total=False):
    """用于精确定义认证 Cookie 复用参数，方便类型检查器理解展开参数。"""

    httponly: bool
    secure: bool
    samesite: Literal["lax", "strict", "none"] | None
    path: str
    domain: str


def _cookie_base_kwargs() -> CookieKwargs:
    """用于复用认证 Cookie 的公共安全参数。"""
    kwargs: CookieKwargs = {
        "httponly": True,
        "secure": settings.AUTH_COOKIE_SECURE,
        "samesite": cast(
            Literal["lax", "strict", "none"] | None,
            settings.AUTH_COOKIE_SAMESITE,
        ),
        "path": "/",
    }
    if settings.AUTH_COOKIE_DOMAIN.strip():
        kwargs["domain"] = settings.AUTH_COOKIE_DOMAIN.strip()
    return kwargs


def _set_auth_cookies(
    response: Response,
    *,
    access_token: str,
    refresh_token: str,
) -> None:
    """用于把新的访问令牌和刷新令牌写入 HttpOnly Cookie。"""
    cookie_kwargs = _cookie_base_kwargs()
    response.set_cookie(
        settings.ACCESS_TOKEN_COOKIE_NAME,
        access_token,
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        **cookie_kwargs,
    )
    response.set_cookie(
        settings.REFRESH_TOKEN_COOKIE_NAME,
        refresh_token,
        max_age=settings.REFRESH_SESSION_EXPIRE_DAYS * 24 * 60 * 60,
        **cookie_kwargs,
    )


def _clear_auth_cookies(response: Response) -> None:
    """用于在登出或认证失效时清理浏览器中的认证 Cookie。"""
    cookie_kwargs = _cookie_base_kwargs()
    response.delete_cookie(settings.ACCESS_TOKEN_COOKIE_NAME, **cookie_kwargs)
    response.delete_cookie(settings.REFRESH_TOKEN_COOKIE_NAME, **cookie_kwargs)


def _issue_auth_session(
    response: Response,
    *,
    user: User,
    db: Session,
    previous: RefreshSession | None = None,
) -> AuthSessionResponse:
    """用于签发访问令牌并轮换服务端刷新会话。"""
    session, refresh_token = RefreshSessionService(db).create_session(user.id, previous)
    access_token = create_access_token(
        subject=user.id, session_id=session.id,
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    _set_auth_cookies(
        response,
        access_token=access_token,
        refresh_token=refresh_token,
    )
    return AuthSessionResponse.model_validate(
        {
            "token_type": "bearer",
            "user": user,
        }
    )


def _get_refresh_token_from_request(
    request: Request,
    payload: RefreshTokenRequest | None,
) -> str | None:
    """用于兼容 Cookie 和旧 body 两种刷新令牌来源。"""
    cookie_token = request.cookies.get(settings.REFRESH_TOKEN_COOKIE_NAME)
    if cookie_token:
        return cookie_token
    if payload is not None:
        return payload.refresh_token
    return None


def _oauth_error_redirect(error_code: str) -> RedirectResponse:
    """用于把 OAuth 失败统一带回前端登录页。"""
    return RedirectResponse(
        url=f"{settings.FRONTEND_URL}/login?oauth_error={error_code}",
        status_code=status.HTTP_302_FOUND,
    )


def _build_password_reset_link(token: str) -> str:
    """用于生成前端密码重置链接。"""
    return f"{settings.FRONTEND_URL.rstrip('/')}/reset-password#token={token}"


def issue_signup_code(db: Session, email: str) -> str:
    """Replace outstanding challenges and purge stale digests."""
    code = secrets.token_hex(6)
    now = int(time.time())
    db.query(SignupChallenge).filter(SignupChallenge.expires <= now).delete()
    db.merge(SignupChallenge(mailbox=hash_session_token(email), digest=hash_session_token(code),
                             expires=now + 600))
    db.commit()
    return code


@router.post("/registration-code")
def send_signup_code(payload: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """Keep the HTTP response independent of membership."""
    limit(db, "signup_code", payload.email, 3, 900, 30)
    code = issue_signup_code(db, payload.email)
    _deliver_notice(payload.email, "Chat Resume | Verify email / 验证邮箱",
                    f"{code}\nValid for 10 minutes. Never share this code. "
                    "If you did not request this, ignore this email. 验证码十分钟内有效，请勿转发。")
    return {"sent": True}


@router.post("/register", response_model=UserResponse)
async def register(user_create: UserCreate, db: Session = Depends(get_db)):
    """用于创建新用户账号并阻止重复邮箱注册。"""
    user_service = UserService(db)

    limit(db, "register", user_create.email, 5, 900, 40)
    consumed = db.query(SignupChallenge).filter(
        SignupChallenge.mailbox == hash_session_token(user_create.email),
        SignupChallenge.digest == hash_session_token(user_create.code),
        SignupChallenge.expires > int(time.time()),
    ).delete(synchronize_session=False)
    if not consumed:
        raise HTTPException(400, "invalid_signup_code")
    # 检查用户是否已存在
    existing_user = user_service.get_by_email(user_create.email)
    if existing_user:
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered"
        )

    # 创建用户
    try:
        user = user_service.create(user_create)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "registration_unavailable") from None
    return UserResponse.model_validate(user)


@router.post("/login", response_model=AuthSessionResponse)
async def login(
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """用于校验邮箱密码并签发访问令牌。"""
    user_service = UserService(db)

    limit(db, "login", form_data.username, 10, 300, 200)
    # 验证用户
    user = user_service.authenticate(form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.email_verified_at:
        raise HTTPException(403, "verify_via_password_reset")
    return _issue_auth_session(response, user=user, db=db)


@router.get("/password-reset-status")
def password_reset_status() -> dict[str, bool]:
    """向登录页提供功能开关，不返回发信配置。"""
    return {"available": password_reset_mailer.available}


def _deliver_reset(email: str, token: str) -> None:
    """后台投递，避免发件耗时或服务故障向请求方泄露账号状态。"""
    try:
        password_reset_mailer.send_password_reset(email=email, reset_link=_build_password_reset_link(token))
    except Exception:
        logger.error("password_reset_delivery_failed")


@router.post("/forgot-password", response_model=AuthMessageResponse)
async def forgot_password(
    payload: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """用于给邮箱密码用户发送密码重置链接。"""
    if not password_reset_mailer.available:
        raise HTTPException(status_code=503, detail="password_reset_unavailable")
    user_service = UserService(db)
    limit(db, "forgot", payload.email, 3, 900, 30)
    user = user_service.get_by_email(payload.email)
    if user and user.is_active and user.hashed_password:
        token = PasswordResetService(db).issue_token(user)
        background_tasks.add_task(_deliver_reset, user.email, token)
    return AuthMessageResponse(
        message="If the email exists, a password reset link has been sent."
    )


@router.post("/reset-password", response_model=AuthMessageResponse)
async def reset_password(
    payload: ResetPasswordRequest,
    db: Session = Depends(get_db),
):
    """用于通过一次性token设置新密码。"""
    if not password_reset_mailer.available:
        raise HTTPException(status_code=503, detail="password_reset_unavailable")
    limit(db, "reset", payload.token, 5, 300, 60)
    changed = PasswordResetService(db).reset_password(
        token=payload.token,
        new_password=payload.password,
    )
    if not changed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired password reset token",
        )
    return AuthMessageResponse(message="Password has been reset.")


@router.post("/change-password", response_model=AuthMessageResponse)
async def change_password(
    payload: ChangePasswordRequest,
    response: Response,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于已登录邮箱密码用户修改自己的密码。"""
    limit(db, "change", current_user["id"], 5, 300)
    changed = PasswordResetService(db).change_password(
        user_id=current_user["id"],
        current_password=payload.current_password,
        new_password=payload.new_password,
    )
    if not changed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect or password login is not enabled.",
        )
    user = db.query(User).filter_by(id=current_user["id"]).one()
    _issue_auth_session(response, user=user, db=db)
    return AuthMessageResponse(message="Password has been changed.")


@router.get("/google/login")
async def google_login(policy_version: PolicyVersion | None = None, upgrade: bool = False):
    """用于启动 Google OAuth 授权码流程。"""
    try:
        config = GoogleOAuthConfig.from_settings(settings)
    except GoogleOAuthConfigurationError as exc:
        return _oauth_error_redirect(exc.error_code)

    state_issue = oauth_state_service.issue_state(policy_version, upgrade)
    authorization_url = GoogleOAuthClient(config).authorization_url(
        state=state_issue.value
    )
    return RedirectResponse(url=authorization_url, status_code=status.HTTP_302_FOUND)


@router.get("/google/callback")
async def google_callback(
    state: str | None = None,
    code: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
):
    """用于处理 Google OAuth 回调并签发现有 Cookie 会话。"""
    try:
        intent = oauth_state_service.consume_state(state)
        policy_version = intent.policy_version
    except OAuthStateError as exc:
        return _oauth_error_redirect(exc.error_code)

    if error:
        return _oauth_error_redirect("cancelled")
    if not code:
        return _oauth_error_redirect("google_exchange_failed")

    try:
        config = GoogleOAuthConfig.from_settings(settings)
        google_client = GoogleOAuthClient(config)
        tokens = await google_client.exchange_code(code)
        identity = await google_client.fetch_identity(tokens.access_token)
        user = GoogleIdentityLinkService(db).resolve_user(identity, policy_version)
    except GoogleOAuthConfigurationError as exc:
        return _oauth_error_redirect(exc.error_code)
    except GoogleOAuthAuthenticationError as exc:
        return _oauth_error_redirect(exc.error_code)
    except GoogleIdentityLinkError as exc:
        if exc.error_code == "consent_required":
            suffix = "&next=/pricing" if intent.upgrade else ""
            return RedirectResponse(f"{settings.FRONTEND_URL}/register?consent=required{suffix}", 302)
        return _oauth_error_redirect(exc.error_code)

    response = RedirectResponse(
        url=settings.FRONTEND_URL + ("/settings?upgrade=1&checkout=plus" if intent.upgrade else "/dashboard"),
        status_code=status.HTTP_302_FOUND,
    )
    _issue_auth_session(response, user=user, db=db)
    return response


@router.post("/refresh", response_model=AuthSessionResponse)
async def refresh_token(
    response: Response,
    request: Request,
    payload: RefreshTokenRequest | None = Body(default=None),
    db: Session = Depends(get_db),
):
    """用于用刷新令牌换发一组新的登录令牌。"""
    refresh_token_value = _get_refresh_token_from_request(request, payload)
    if not refresh_token_value:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    refresh_session_service = RefreshSessionService(db)
    refresh_session = refresh_session_service.get_session_by_token(refresh_token_value)
    if not refresh_session_service.is_session_active(refresh_session):
        _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )
    assert refresh_session is not None

    user_service = UserService(db)
    user = user_service.get_by_id(int(refresh_session.user_id))
    if not user or not user.is_active:
        _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    return _issue_auth_session(
        response,
        user=user,
        db=db,
        previous=refresh_session,
    )


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
):
    """用于吊销当前刷新会话并清理浏览器登录 Cookie。"""
    refresh_token_value = request.cookies.get(settings.REFRESH_TOKEN_COOKIE_NAME)
    if refresh_token_value:
        refresh_session_service = RefreshSessionService(db)
        refresh_session = refresh_session_service.get_session_by_token(
            refresh_token_value
        )
        if refresh_session and refresh_session.revoked_at is None:
            refresh_session_service.revoke_session(refresh_session)
    _clear_auth_cookies(response)
    return LogoutResponse(message="Logged out")


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(current_user: dict = Depends(get_current_user)):
    """用于返回当前登录用户的基础信息。"""
    started_at = perf_counter()
    response = UserResponse.model_validate(current_user)
    total_elapsed_ms = (perf_counter() - started_at) * 1000
    logger.debug(
        "auth.me timings user_id=%s model_validate_ms=%.2f",
        current_user["id"],
        total_elapsed_ms,
    )
    return response


@router.put("/me", response_model=UserResponse)
async def update_current_user(
    user_update: UserUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """只允许当前登录账号保存自己的资料草稿。"""
    if user_update.expected_user_id != current_user["id"]:
        raise HTTPException(status_code=409, detail="Account changed. Reload settings.")
    user_service = UserService(db)

    # 更新用户信息
    updated_user = user_service.update(current_user["id"], user_update)
    if not updated_user:
        logger.error(f"用户不存在: {current_user['id']}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
        )

    return UserResponse.model_validate(updated_user)


def _deliver_notice(email: str, subject: str, text: str) -> None:
    """Fail closed when the mail provider cannot accept a notice."""
    try:
        password_reset_mailer.send_text(email=email, subject=subject, text=text)
    except Exception:
        logger.warning("account notice delivery failed")
        raise HTTPException(503, "delivery_unavailable") from None


@router.post("/support")
def contact_support(data: SupportRequest, db: Session = Depends(get_db)):
    """Route public requests to a private, fixed inbox without trusting sender identity."""
    if not settings.SUPPORT_INBOX.strip():
        raise HTTPException(503, "delivery_unavailable")
    refund = data.category == "refund"
    bucket = "refund" if refund else "support"
    limit(db, bucket, str(data.email), 3, 3600, 5)
    limit(db, bucket + "_total", "all", 10 if refund else 20, 86400)
    ticket = "CR-" + secrets.token_hex(6).upper()
    _deliver_notice(settings.SUPPORT_INBOX, f"Chat Resume / {data.category} / {ticket}",
                    f"Unverified contact: {data.email}\nVerify ownership before any action.\n\n{data.message}")
    return {"sent": True, "ticket_id": ticket}


@router.post("/deletion-code")
def send_deletion_code(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Send a dedicated deletion challenge only to the signed-in Google account."""
    uid = current_user["id"]
    limit(db, "deletion_code", uid, 3, 3600, 10)
    user = locked_account(db, uid)
    code = issue_code(user)
    _deliver_notice(user.email, "Chat Resume | Delete account / 注销账号",
                    f"Deletion code / 注销验证码: {code}\nValid for 10 minutes. Do not share it. "
                    "If you did not request this, ignore this email. 有效期十分钟，请勿转发。")
    db.commit()
    return {"sent": True}


@router.post("/delete-account")
def close_account(data: DeleteAccount, response: Response,
                  current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Erase only the signed-in account after a second identity check."""
    uid = current_user["id"]
    limit(db, "delete_account", uid, 6, 900, 30)
    delete_account(db, uid, data.credential)
    _clear_auth_cookies(response)
    return {"deleted": True}
