"""用于发送密码重置邮件。"""

from __future__ import annotations

import ssl
import smtplib
from email.message import EmailMessage

import httpx

from app.infra.config import Settings, settings


class SettingsPasswordResetMailer:
    """用于按运行时配置发送密码重置链接。"""

    def __init__(self, config: Settings = settings):
        """用于保存邮件发送所需配置。"""
        self.config = config

    @property
    def available(self) -> bool:
        """未配置可信发件地址和安全通道时禁止签发链接。"""
        sender = self.config.PASSWORD_RESET_EMAIL_FROM.strip()
        if "@" not in sender or sender.endswith(".local"):
            return False
        if self.config.deployed and not self.config.FRONTEND_URL.startswith("https://"):
            return False
        return bool(self.config.RESEND_API_KEY.strip() or (
            self.config.PASSWORD_RESET_SMTP_HOST.strip()
            and (self.config.PASSWORD_RESET_SMTP_TLS or not self.config.deployed)
        ))

    def send_password_reset(self, *, email: str, reset_link: str) -> None:
        """禁止将重置凭据作为邮件发送失败的回退输出。"""
        if not self.available:
            raise RuntimeError("password_reset_unavailable")
        message = self._build_message(email=email, reset_link=reset_link)
        if self.config.RESEND_API_KEY.strip():
            self._send_resend(message)
            return
        self._send_message(message)

    def send_text(self, *, email: str, subject: str, text: str) -> None:
        """Deliver account or support notices with server-controlled headers."""
        if not self.available:
            raise RuntimeError("mail_unavailable")
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.config.PASSWORD_RESET_EMAIL_FROM
        message["To"] = email
        message.set_content(text)
        if self.config.RESEND_API_KEY.strip():
            self._send_resend(message)
            return
        self._send_message(message)

    def _send_resend(self, message: EmailMessage) -> None:
        """用 HTTPS 发信，拒绝重定向和没有投递编号的响应。"""
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {self.config.RESEND_API_KEY.strip()}"},
            json={"from": str(message["From"]), "to": [str(message["To"])],
                  "subject": str(message["Subject"]), "text": message.get_content()},
            timeout=10,
        )
        response.raise_for_status()
        if not response.json().get("id"):
            raise RuntimeError("password_reset_delivery_failed")

    def _build_message(self, *, email: str, reset_link: str) -> EmailMessage:
        """用于构造密码重置邮件正文。"""
        message = EmailMessage()
        message["Subject"] = "Reset your Chat Resume password"
        message["From"] = self.config.PASSWORD_RESET_EMAIL_FROM
        message["To"] = email
        message.set_content(
            "Use this link to reset your Chat Resume password. "
            f"The link expires in {self.config.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES} minutes.\n\n"
            f"{reset_link}"
        )
        return message

    def _send_message(self, message: EmailMessage) -> None:
        """用于通过SMTP发送已构造好的邮件。"""
        with smtplib.SMTP(
            self.config.PASSWORD_RESET_SMTP_HOST,
            self.config.PASSWORD_RESET_SMTP_PORT,
            timeout=10,
        ) as smtp:
            if self.config.PASSWORD_RESET_SMTP_TLS:
                smtp.starttls(context=ssl.create_default_context())
            if self.config.PASSWORD_RESET_SMTP_USERNAME:
                smtp.login(
                    self.config.PASSWORD_RESET_SMTP_USERNAME,
                    self.config.PASSWORD_RESET_SMTP_PASSWORD,
                )
            smtp.send_message(message)
