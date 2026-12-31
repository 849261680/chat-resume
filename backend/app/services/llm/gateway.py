"""服务端统一选择 Vercel AI Gateway，禁止继承其他供应商的地址或凭据。"""

import re

from app.infra.config import settings

BASE_URL = "https://ai-gateway.vercel.sh/v1"


def enabled() -> bool:
    """统一切换所有文本和视觉请求。"""
    return settings.OPENAI_AGENTS_PROVIDER.strip().lower() == "gateway"


def api_key() -> str:
    """禁止 SDK 在缺少密钥时读取普通 OpenAI 凭据。"""
    key = settings.AI_GATEWAY_API_KEY.get_secret_value().strip()
    if not key:
        raise ValueError("AI_GATEWAY_API_KEY 未配置")
    if not re.fullmatch(r"[!-~]+", key):
        raise ValueError("AI_GATEWAY_API_KEY 格式错误")
    return key


def model_id(override: str = "") -> str:
    """只接受服务端设置的 provider/model ID。"""
    model = override.strip() or settings.AI_GATEWAY_MODEL.strip()
    if len(model) > 256 or not re.fullmatch(r"[\w-]+/[\w][\w.:-]*", model, re.ASCII):
        raise ValueError("AI Gateway 需要 provider/model 格式的模型 ID")
    return model
