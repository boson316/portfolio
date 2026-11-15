"""接案詢問表單：欄位驗證、聯絡方式遮罩、以 Resend 寄通知信。

詢問內容不寫入資料庫或檔案，只寄信給站主；日誌只記遮罩後的聯絡方式。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

RESEND_ENDPOINT = "https://api.resend.com/emails"
DEFAULT_FROM_EMAIL = "Boson 接案詢問 <onboarding@resend.dev>"
SEND_TIMEOUT_SECONDS = 10.0
TAIWAN_TZ = timezone(timedelta(hours=8))

MAX_NAME_CHARS = 50
MAX_ORG_CHARS = 100
MAX_CONTACT_CHARS = 100
MAX_PROBLEM_CHARS = 5000

CONTACT_TYPES = {"phone": "電話", "email": "Email", "line": "LINE ID"}
BUDGETS = {
    "under_10k": "1 萬以下",
    "10k_30k": "1～3 萬",
    "30k_60k": "3～6 萬",
    "over_60k": "6 萬以上",
    "unsure": "還不確定",
}

# 誘捕欄位：畫面上看不到，只有機器人會填。
HONEYPOT_FIELD = "website"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_PHONE_ALLOWED_RE = re.compile(r"^\+?[\d\s()\-]+$")
_LINE_RE = re.compile(r"^[A-Za-z0-9._\-@]{1,50}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_SINGLE_LINE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass
class Inquiry:
    name: str
    contact_type: str
    contact: str
    organization: str
    problem: str
    budget: str
    deadline: str


class SendError(Exception):
    """寄信失敗；訊息只寫進日誌，不回傳給訪客。"""


def is_honeypot_filled(data: dict) -> bool:
    value = data.get(HONEYPOT_FIELD)
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() != ""
    return True


def _text(data: dict, key: str) -> str | None:
    """字串欄位取值並去頭尾空白；型別不是字串回傳 None。"""
    value = data.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    return value.strip()


def _single_line(value: str | None, label: str, max_chars: int, required: bool, errors: dict, key: str) -> str:
    if value is None:
        errors[key] = f"{label}格式不正確"
        return ""
    if not value:
        if required:
            errors[key] = f"請填寫{label}"
        return ""
    if len(value) > max_chars:
        errors[key] = f"{label}最多 {max_chars} 字"
    elif _SINGLE_LINE_CONTROL_RE.search(value):
        errors[key] = f"{label}不可包含換行或特殊字元"
    return value


def _valid_contact(contact_type: str, contact: str) -> bool:
    if contact_type == "email":
        return bool(_EMAIL_RE.match(contact))
    if contact_type == "phone":
        digits = re.sub(r"\D", "", contact)
        return bool(_PHONE_ALLOWED_RE.match(contact)) and 8 <= len(digits) <= 15
    return bool(_LINE_RE.match(contact))


def taiwan_today() -> date:
    """「今天」以台灣時間為準（UTC+8，無日光節約）；Render 主機時區是 UTC。"""
    return datetime.now(TAIWAN_TZ).date()


def _is_iso_date(value: str) -> bool:
    """只接受 <input type="date"> 送出的 YYYY-MM-DD。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def validate_inquiry(data: dict, today: date | None = None) -> tuple[Inquiry | None, dict[str, str]]:
    """回傳 (Inquiry, {})，或 (None, {欄位: 中文錯誤訊息})。today 預設為台灣今天。"""
    errors: dict[str, str] = {}

    name = _single_line(_text(data, "name"), "稱呼", MAX_NAME_CHARS, True, errors, "name")
    organization = _single_line(_text(data, "organization"), "單位", MAX_ORG_CHARS, False, errors, "organization")

    contact_type = _text(data, "contactType") or ""
    if contact_type not in CONTACT_TYPES:
        errors["contactType"] = "請選擇聯絡方式（電話、Email 或 LINE ID）"
    contact = _single_line(_text(data, "contact"), "聯絡方式", MAX_CONTACT_CHARS, True, errors, "contact")
    if contact and "contact" not in errors and contact_type in CONTACT_TYPES and not _valid_contact(contact_type, contact):
        errors["contact"] = f"{CONTACT_TYPES[contact_type]}格式不正確"

    problem = _text(data, "problem")
    if problem is None:
        errors["problem"] = "想解決的問題格式不正確"
        problem = ""
    elif not problem:
        errors["problem"] = "請填寫想解決的問題"
    elif len(problem) > MAX_PROBLEM_CHARS:
        errors["problem"] = f"想解決的問題最多 {MAX_PROBLEM_CHARS} 字"
    elif _CONTROL_RE.search(problem):
        errors["problem"] = "想解決的問題包含無法辨識的字元"

    budget = _text(data, "budget") or ""
    if budget not in BUDGETS:
        errors["budget"] = "請選擇預算區間"

    deadline = _text(data, "deadline")
    if deadline is None:
        errors["deadline"] = "希望完成日期格式不正確"
        deadline = ""
    elif deadline and not _is_iso_date(deadline):
        errors["deadline"] = "希望完成日期格式不正確"
    elif deadline and date.fromisoformat(deadline) < (today or taiwan_today()):
        errors["deadline"] = "希望完成日期不能早於今天"

    if data.get("consent") is not True:
        errors["consent"] = "請先閱讀並同意個資蒐集告知"

    if errors:
        return None, errors
    return Inquiry(name, contact_type, contact, organization, problem, budget, deadline), {}


def mask_contact(contact_type: str, contact: str) -> str:
    """日誌用：只留足以辨識類型的少量字元。"""
    if contact_type == "email" and "@" in contact:
        local, _, domain = contact.partition("@")
        return f"{local[:1]}***@{domain[:1]}***"
    if contact_type == "phone":
        digits = re.sub(r"\D", "", contact)
        return f"***{digits[-3:]}" if len(digits) >= 3 else "***"
    return f"{contact[:2]}***" if len(contact) > 2 else "***"


def build_email(inquiry: Inquiry) -> tuple[str, str]:
    subject = f"[接案詢問] {inquiry.name}｜{BUDGETS[inquiry.budget]}"
    lines = [
        f"稱呼：{inquiry.name}",
        f"聯絡方式（{CONTACT_TYPES[inquiry.contact_type]}）：{inquiry.contact}",
        f"單位：{inquiry.organization or '（未填）'}",
        f"預算區間：{BUDGETS[inquiry.budget]}",
        f"希望完成日期：{inquiry.deadline or '（未填）'}",
        "",
        "想解決的問題：",
        inquiry.problem,
        "",
        "—— 由作品集接案服務頁送出。請在兩個工作天內回覆；回覆完成後 90 天內刪除此信。",
    ]
    return subject, "\n".join(lines)


def send_via_resend(
    api_key: str,
    from_email: str,
    to_email: str,
    subject: str,
    text: str,
    reply_to: str | None = None,
    timeout: float = SEND_TIMEOUT_SECONDS,
) -> None:
    """呼叫 Resend API；任何失敗都拋 SendError（不含金鑰）。"""
    if not api_key or not to_email:
        raise SendError("mail service not configured")
    payload: dict[str, object] = {"from": from_email, "to": [to_email], "subject": subject, "text": text}
    if reply_to:
        payload["reply_to"] = reply_to
    req = urllib.request.Request(
        RESEND_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            # Resend 前面的防護會擋 Python 預設 User-Agent。
            "User-Agent": "boson-portfolio-inquiry/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.getcode() or 0)
    except urllib.error.HTTPError as err:
        raise SendError(f"resend http {err.code}") from None
    except (urllib.error.URLError, OSError) as err:
        raise SendError(f"resend unreachable: {type(err).__name__}") from None
    if not 200 <= status < 300:
        raise SendError(f"resend http {status}")
