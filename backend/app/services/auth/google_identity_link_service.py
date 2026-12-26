"""用于提供google identity link service模块能力。"""

from __future__ import annotations

from datetime import datetime, timezone
from app.schemas.auth import PolicyVersion
from sqlalchemy.orm import Session

from app.models import ProviderIdentity, User
from app.services.auth.google_oauth_client import GoogleIdentity


class GoogleIdentityLinkError(Exception):
    def __init__(self, error_code: str):
        """用于初始化当前对象。"""
        self.error_code = error_code
        super().__init__(error_code)


class GoogleIdentityLinkService:
    """Resolves a verified Google identity to an existing local user."""

    provider = "google"

    def __init__(self, db: Session):
        """用于初始化当前对象。"""
        self.db = db

    def resolve_user(self, identity: GoogleIdentity, policy_version: PolicyVersion | None = None) -> User:
        """用于解析用户。"""
        if not identity.email_verified:
            raise GoogleIdentityLinkError("unverified_email")

        provider_identity = (
            self.db.query(ProviderIdentity)
            .filter(
                ProviderIdentity.provider == self.provider,
                ProviderIdentity.provider_user_id == identity.sub,
            )
            .first()
        )
        if provider_identity:
            return provider_identity.user

        user = self.db.query(User).filter(User.email == identity.email).first()
        if user:
            raise GoogleIdentityLinkError("account_conflict")

        if not policy_version:
            raise GoogleIdentityLinkError("consent_required")
        user = User(
            policy_version=policy_version,
            email_verified_at=datetime.now(timezone.utc),
            accepted_at=datetime.now(timezone.utc),
            email=identity.email,
            hashed_password=None,
            full_name=identity.name,
        )
        self.db.add(user)
        self.db.flush()
        return self._bind_identity(user, identity)

    def _bind_identity(self, user: User, identity: GoogleIdentity) -> User:
        """用于绑定身份。"""
        existing_google_identity = (
            self.db.query(ProviderIdentity)
            .filter(
                ProviderIdentity.provider == self.provider,
                ProviderIdentity.user_id == user.id,
            )
            .first()
        )
        if (
            existing_google_identity
            and existing_google_identity.provider_user_id != identity.sub
        ):
            raise GoogleIdentityLinkError("account_conflict")

        self.db.add(
            ProviderIdentity(
                provider=self.provider,
                provider_user_id=identity.sub,
                user_id=user.id,
                provider_email=identity.email,
                provider_email_verified=identity.email_verified,
            )
        )
        self.db.commit()
        self.db.refresh(user)
        return user
