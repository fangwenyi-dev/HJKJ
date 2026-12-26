"""慧尖日志脱敏（上游 vivohomebridge 的日志安全补丁，不改业务逻辑）。

vivo 上游会在日志里打印 bind_code、二维码 base64、user_code、mac、host_list
以及含 user_code 的 VBridgeDevice repr。本模块只做日志文本的脱敏，不参与任何
业务分支：调用方仍拿到原值，只有写进日志的文本经过 ``redact_text``。

注意：这里不是通用的秘密扫描器，只是把上游已知会出现在日志里的字段名/数据
形态收敛掉；调用点本身也已改成摘要日志，本模块是第二道防线。
"""

from __future__ import annotations

import re
from typing import Any

# 字段名匹配（大小写不敏感）。覆盖上游 JSON/dict/repr 中出现的敏感键。
_SENSITIVE_KEY = (
    r"bind[_-]?code|ha_bind_code|bindCode|bcode|user[_-]?code|userCode|"
    r"tmp_bind_code|qr[_-]?code|qrcode(?:[_-]?str|[_-]?base64)?|"
    r"img[_-]?base64|image[_-]?base64|token|access_token|refresh_token|"
    r"password|passwd|secret|client_secret|api[_-]?key|apikey|authorization|"
    r"cookie|credential|mac|host[_-]?list|ip"
)
_KEY = rf"(?:{_SENSITIVE_KEY})"

_QUOTED_KV_RE = re.compile(
    rf"(?P<q>[\"'])(?P<key>{_KEY})(?P=q)\s*:\s*(?P<vq>[\"'])(?:\\.|[^\"'\\])*(?P=vq)",
    re.IGNORECASE,
)
_QUOTED_KEY_LIST_RE = re.compile(
    rf"(?P<q>[\"'])(?P<key>{_KEY})(?P=q)\s*:\s*\[[^\]]*\]",
    re.IGNORECASE | re.DOTALL,
)
_KV_QUOTED_RE = re.compile(
    rf"\b(?P<key>{_KEY})\b\s*[:=]\s*(?P<q>[\"'])(?:\\.|[^\"'\\])*(?P=q)",
    re.IGNORECASE,
)
_KV_LIST_RE = re.compile(
    rf"\b(?P<key>{_KEY})\b\s*[:=]\s*\[[^\]]*\]",
    re.IGNORECASE | re.DOTALL,
)
_UNQUOTED_KV_RE = re.compile(
    rf"\b(?P<key>{_KEY})\b\s*[:=]\s*(?P<value>[^\s,;\]\)}}]+)",
    re.IGNORECASE,
)
_DATA_URL_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+")
_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{80,}={0,2}(?![A-Za-z0-9+/=])")


def _replace_quoted(match: re.Match[str]) -> str:
    quote = match.group("q")
    value_quote = match.group("vq")
    return f"{quote}{match.group('key')}{quote}: {value_quote}[redacted]{value_quote}"


def _replace_quoted_key_list(match: re.Match[str]) -> str:
    quote = match.group("q")
    return f"{quote}{match.group('key')}{quote}: [redacted]"


def _replace_kv_quoted(match: re.Match[str]) -> str:
    return f"{match.group('key')}=[redacted]"


def _replace_kv_list(match: re.Match[str]) -> str:
    return f"{match.group('key')}=[redacted]"


def _replace_unquoted(match: re.Match[str]) -> str:
    return f"{match.group('key')}=[redacted]"


def redact_text(value: Any) -> str:
    """Return a log-safe string with known secret fields and long base64 removed."""

    try:
        text = str(value)
    except Exception:  # pragma: no cover - defensive: hostile __str__
        return "[unprintable]"
    text = _DATA_URL_RE.sub("data:image/png;base64,[redacted]", text)
    text = _QUOTED_KV_RE.sub(_replace_quoted, text)
    text = _QUOTED_KEY_LIST_RE.sub(_replace_quoted_key_list, text)
    text = _KV_QUOTED_RE.sub(_replace_kv_quoted, text)
    text = _KV_LIST_RE.sub(_replace_kv_list, text)
    text = _UNQUOTED_KV_RE.sub(_replace_unquoted, text)
    text = _BASE64_RE.sub(lambda m: f"[redacted-base64:{len(m.group(0))}]", text)
    return text


def safe_summary(value: Any, max_len: int = 400) -> str:
    """Short, redacted representation for log lines that need diagnostics."""

    text = redact_text(value)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text
