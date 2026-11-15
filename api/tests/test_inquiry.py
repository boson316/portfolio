"""意圖：接案詢問只收作品集網域、擋機器人與濫用、驗證欄位，寄信失敗回 502，日誌不含完整聯絡方式。"""
import importlib.util
import json
import logging
import os
import sys
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import inquiry as inquiry_module  # noqa: E402
from inquiry import (  # noqa: E402
    MAX_PROBLEM_CHARS,
    SendError,
    build_email,
    is_honeypot_filled,
    mask_contact,
    send_via_resend,
    taiwan_today,
    validate_inquiry,
)

FUTURE_DATE = (taiwan_today() + timedelta(days=30)).isoformat()
ORIGIN = "https://boson316.github.io"
HEADERS = {"Origin": ORIGIN}
FAKE_KEY = "re_test_fake_key_0123456789"
FAKE_TO = "owner@example.com"


def valid_payload(**overrides):
    payload = {
        "name": "王老闆",
        "contactType": "email",
        "contact": "customer@example.com",
        "organization": "宜蘭小吃店",
        "problem": "想要一個可以放菜單和公告的網站。",
        "budget": "10k_30k",
        "deadline": FUTURE_DATE,
        "consent": True,
        "website": "",
    }
    payload.update(overrides)
    return payload


def load_app(**env):
    os.environ["PERXONA_API_KEY"] = "inquiry-test-key-0123456789"
    os.environ["PERXONA_ALLOWED_ORIGINS"] = "https://boson316.github.io,http://localhost"
    os.environ["INQUIRY_ALLOWED_ORIGINS"] = ORIGIN
    os.environ["RESEND_API_KEY"] = FAKE_KEY
    os.environ["INQUIRY_TO_EMAIL"] = FAKE_TO
    for key in ("INQUIRY_RATE_LIMIT_PER_HOUR", "INQUIRY_FROM_EMAIL"):
        os.environ.pop(key, None)
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location("portfolio_app_inquiry", ROOT / "app.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def app_and_sent():
    module = load_app()
    sent = []

    def fake_send(api_key, from_email, to_email, subject, text, reply_to=None):
        sent.append({"api_key": api_key, "from": from_email, "to": to_email,
                     "subject": subject, "text": text, "reply_to": reply_to})

    module.send_via_resend = fake_send
    return module, sent


# ---------- 端點：正常流程 ----------

def test_valid_inquiry_sends_mail_and_returns_ok(app_and_sent):
    module, sent = app_and_sent
    res = module.app.test_client().post("/api/inquiry", json=valid_payload(), headers=HEADERS)
    assert res.status_code == 200
    assert res.get_json() == {"ok": True}
    assert len(sent) == 1
    mail = sent[0]
    assert mail["to"] == FAKE_TO and mail["api_key"] == FAKE_KEY
    assert mail["reply_to"] == "customer@example.com"
    assert "王老闆" in mail["subject"] and "1～3 萬" in mail["subject"]
    assert "customer@example.com" in mail["text"] and "宜蘭小吃店" in mail["text"]


def test_optional_fields_may_be_omitted(app_and_sent):
    module, sent = app_and_sent
    payload = valid_payload(contactType="line", contact="boss_line.01")
    del payload["organization"], payload["deadline"], payload["website"]
    res = module.app.test_client().post("/api/inquiry", json=payload, headers=HEADERS)
    assert res.status_code == 200
    assert sent[0]["reply_to"] is None
    assert "（未填）" in sent[0]["text"]


def test_default_from_email_used_when_not_set(app_and_sent):
    module, _ = app_and_sent
    assert module.INQUIRY_FROM_EMAIL == inquiry_module.DEFAULT_FROM_EMAIL
    custom = load_app(INQUIRY_FROM_EMAIL="Boson <hi@example.com>")
    assert custom.INQUIRY_FROM_EMAIL == "Boson <hi@example.com>"


# ---------- 端點：缺欄位、過長、格式錯 ----------

@pytest.mark.parametrize("field", ["name", "contact", "problem"])
def test_missing_required_text_field_returns_400_with_chinese_message(app_and_sent, field):
    module, sent = app_and_sent
    res = module.app.test_client().post("/api/inquiry", json=valid_payload(**{field: "  "}), headers=HEADERS)
    assert res.status_code == 400
    body = res.get_json()
    assert field in body["fields"] and body["fields"][field].startswith("請填寫")
    assert sent == []


def test_missing_select_fields_and_consent(app_and_sent):
    module, sent = app_and_sent
    payload = valid_payload()
    for key in ("contactType", "budget", "consent"):
        del payload[key]
    body = module.app.test_client().post("/api/inquiry", json=payload, headers=HEADERS).get_json()
    assert set(body["fields"]) == {"contactType", "budget", "consent"}
    assert sent == []


def test_problem_over_5000_chars_rejected(app_and_sent):
    module, sent = app_and_sent
    client = module.app.test_client()
    ok = client.post("/api/inquiry", json=valid_payload(problem="字" * MAX_PROBLEM_CHARS), headers=HEADERS)
    assert ok.status_code == 200
    too_long = client.post("/api/inquiry", json=valid_payload(problem="字" * (MAX_PROBLEM_CHARS + 1)), headers=HEADERS)
    assert too_long.status_code == 400
    assert "5000" in too_long.get_json()["fields"]["problem"]
    assert len(sent) == 1


def test_non_object_json_rejected(app_and_sent):
    module, sent = app_and_sent
    client = module.app.test_client()
    assert client.post("/api/inquiry", json=["x"], headers=HEADERS).status_code == 400
    assert client.post("/api/inquiry", data="not json", content_type="text/plain", headers=HEADERS).status_code == 400
    assert sent == []


# ---------- 端點：誘捕欄位、速率限制、來源 ----------

def test_honeypot_filled_returns_fake_success_without_sending(app_and_sent, caplog):
    module, sent = app_and_sent
    with caplog.at_level(logging.INFO):
        res = module.app.test_client().post(
            "/api/inquiry", json=valid_payload(website="http://spam.example"), headers=HEADERS)
    assert res.status_code == 200 and res.get_json() == {"ok": True}
    assert sent == []
    assert "customer@example.com" not in caplog.text


def test_sixth_request_in_an_hour_returns_429():
    module = load_app()
    module.send_via_resend = lambda *a, **k: None
    client = module.app.test_client()
    for _ in range(5):
        assert client.post("/api/inquiry", json=valid_payload(), headers=HEADERS).status_code == 200
    limited = client.post("/api/inquiry", json=valid_payload(), headers=HEADERS)
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "3600"
    assert "一小時" in limited.get_json()["error"]
    assert module.INQUIRY_LIMITER.window == 3600


def test_other_origins_rejected_and_no_cors_header(app_and_sent):
    module, sent = app_and_sent
    client = module.app.test_client()
    for origin in ("https://evil.example", "https://boson316.github.io.evil.example", "http://localhost:8000"):
        res = client.post("/api/inquiry", json=valid_payload(), headers={"Origin": origin})
        assert res.status_code == 403
        assert "Access-Control-Allow-Origin" not in res.headers
    assert client.post("/api/inquiry", json=valid_payload()).status_code == 403
    assert sent == []


def test_cors_preflight_only_for_portfolio_origin(app_and_sent):
    module, _ = app_and_sent
    client = module.app.test_client()
    pre = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "Content-Type"}
    good = client.options("/api/inquiry", headers={"Origin": ORIGIN, **pre})
    assert good.headers.get("Access-Control-Allow-Origin") == ORIGIN
    # localhost 在 Perxona 白名單裡，但不在詢問白名單裡。
    bad = client.options("/api/inquiry", headers={"Origin": "http://localhost", **pre})
    assert "Access-Control-Allow-Origin" not in bad.headers
    # 既有端點仍沿用 Perxona 白名單。
    health = client.get("/api/health", headers={"Origin": "http://localhost"})
    assert health.headers.get("Access-Control-Allow-Origin") == "http://localhost"


# ---------- 端點：寄信失敗與日誌遮罩 ----------

def test_send_failure_returns_502_without_internal_details(caplog):
    module = load_app()

    def boom(*args, **kwargs):
        raise SendError("resend http 401")

    module.send_via_resend = boom
    with caplog.at_level(logging.INFO):
        res = module.app.test_client().post("/api/inquiry", json=valid_payload(), headers=HEADERS)
    assert res.status_code == 502
    body = json.dumps(res.get_json(), ensure_ascii=False)
    assert "resend" not in body.lower() and "401" not in body and FAKE_KEY not in body
    assert "resend http 401" in caplog.text
    assert "customer@example.com" not in caplog.text
    assert "c***@e***" in caplog.text


@pytest.mark.parametrize("contact_type,contact,masked", [
    ("email", "customer@example.com", "c***@e***"),
    ("phone", "0912-345-678", "***678"),
    ("line", "boss_line.01", "bo***"),
])
def test_success_log_only_contains_masked_contact(caplog, contact_type, contact, masked):
    module = load_app()
    module.send_via_resend = lambda *a, **k: None
    with caplog.at_level(logging.INFO):
        res = module.app.test_client().post(
            "/api/inquiry", json=valid_payload(contactType=contact_type, contact=contact), headers=HEADERS)
    assert res.status_code == 200
    assert contact not in caplog.text
    assert masked in caplog.text
    assert "想要一個可以放菜單" not in caplog.text


def test_missing_mail_config_returns_502():
    module = load_app(RESEND_API_KEY="", INQUIRY_TO_EMAIL="")
    res = module.app.test_client().post("/api/inquiry", json=valid_payload(), headers=HEADERS)
    assert res.status_code == 502


# ---------- validate_inquiry 細節 ----------

def test_validate_accepts_valid_payload():
    item, errors = validate_inquiry(valid_payload())
    assert errors == {}
    assert item.name == "王老闆" and item.deadline == FUTURE_DATE


@pytest.mark.parametrize("overrides,field", [
    ({"name": "名" * 51}, "name"),
    ({"name": "王\n老闆"}, "name"),
    ({"name": 123}, "name"),
    ({"organization": "單" * 101}, "organization"),
    ({"contact": "x" * 101}, "contact"),
    ({"contactType": "fax"}, "contactType"),
    ({"contact": "not-an-email"}, "contact"),
    ({"contactType": "phone", "contact": "12345"}, "contact"),
    ({"contactType": "phone", "contact": "0912abc678"}, "contact"),
    ({"contactType": "line", "contact": "有 空 白"}, "contact"),
    ({"problem": 42}, "problem"),
    ({"problem": "壞\x00字元"}, "problem"),
    ({"budget": "1 億"}, "budget"),
    ({"deadline": "2026/12/31"}, "deadline"),
    ({"deadline": "2026-02-30"}, "deadline"),
    ({"deadline": 20261231}, "deadline"),
    ({"consent": "true"}, "consent"),
    ({"consent": False}, "consent"),
])
def test_validate_rejects_bad_fields(overrides, field):
    item, errors = validate_inquiry(valid_payload(**overrides))
    assert item is None
    assert field in errors
    assert all(isinstance(msg, str) and msg for msg in errors.values())


def test_validate_accepts_phone_formats_and_multiline_problem():
    for phone in ("0912-345-678", "+886 912 345 678", "(03) 935-7400"):
        item, errors = validate_inquiry(valid_payload(contactType="phone", contact=phone))
        assert errors == {}, phone
    item, errors = validate_inquiry(valid_payload(problem="第一行\n第二行\t縮排"))
    assert errors == {}


def test_deadline_today_ok_but_yesterday_rejected():
    today = date(2026, 11, 15)
    _, errors = validate_inquiry(valid_payload(deadline="2026-11-15"), today=today)
    assert errors == {}
    _, errors = validate_inquiry(valid_payload(deadline="2026-11-14"), today=today)
    assert errors == {"deadline": "希望完成日期不能早於今天"}


def test_past_deadline_rejected_by_endpoint(app_and_sent):
    module, sent = app_and_sent
    yesterday = (taiwan_today() - timedelta(days=1)).isoformat()
    res = module.app.test_client().post("/api/inquiry", json=valid_payload(deadline=yesterday), headers=HEADERS)
    assert res.status_code == 400
    assert res.get_json()["fields"]["deadline"] == "希望完成日期不能早於今天"
    assert sent == []


def test_taiwan_today_uses_utc_plus_8(monkeypatch):
    """UTC 11/14 17:00 已是台灣 11/15 01:00，「今天」要算 11/15。"""
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 14, 17, 0, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(inquiry_module, "datetime", FakeDatetime)
    assert taiwan_today() == date(2026, 11, 15)


def test_validate_treats_null_optional_fields_as_empty():
    item, errors = validate_inquiry(valid_payload(organization=None, deadline=None))
    assert errors == {}
    assert item.organization == "" and item.deadline == ""


def test_honeypot_detection():
    assert not is_honeypot_filled({})
    assert not is_honeypot_filled({"website": None})
    assert not is_honeypot_filled({"website": "   "})
    assert is_honeypot_filled({"website": "x"})
    assert is_honeypot_filled({"website": 1})


@pytest.mark.parametrize("contact_type,contact,expected", [
    ("email", "a@b.com", "a***@b***"),
    ("phone", "12", "***"),
    ("line", "ab", "***"),
    ("line", "abcdef", "ab***"),
])
def test_mask_contact(contact_type, contact, expected):
    assert mask_contact(contact_type, contact) == expected


def test_build_email_contains_all_fields():
    item, _ = validate_inquiry(valid_payload())
    subject, text = build_email(item)
    assert subject.startswith("[接案詢問]")
    for piece in ("王老闆", "Email", "customer@example.com", "宜蘭小吃店", "1～3 萬", FUTURE_DATE, "菜單"):
        assert piece in text


# ---------- send_via_resend（以假的 urlopen 測試，不連網） ----------

class FakeResponse:
    def __init__(self, status):
        self.status = status

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_send_via_resend_posts_expected_request(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout):
        captured["req"], captured["timeout"] = req, timeout
        return FakeResponse(200)

    monkeypatch.setattr(inquiry_module.urllib.request, "urlopen", fake_urlopen)
    send_via_resend(FAKE_KEY, "From <f@example.com>", FAKE_TO, "主旨", "內文", reply_to="c@example.com")
    req = captured["req"]
    assert req.full_url == inquiry_module.RESEND_ENDPOINT
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == f"Bearer {FAKE_KEY}"
    assert "python" not in req.get_header("User-agent").lower()
    body = json.loads(req.data.decode("utf-8"))
    assert body == {"from": "From <f@example.com>", "to": [FAKE_TO], "subject": "主旨",
                    "text": "內文", "reply_to": "c@example.com"}
    assert captured["timeout"] == inquiry_module.SEND_TIMEOUT_SECONDS


def test_send_via_resend_omits_reply_to_when_absent(monkeypatch):
    captured = {}
    monkeypatch.setattr(inquiry_module.urllib.request, "urlopen",
                        lambda req, timeout: captured.setdefault("req", req) and FakeResponse(202))
    send_via_resend(FAKE_KEY, "f@example.com", FAKE_TO, "s", "t")
    assert "reply_to" not in json.loads(captured["req"].data.decode("utf-8"))


@pytest.mark.parametrize("error", [
    urllib.error.HTTPError(inquiry_module.RESEND_ENDPOINT, 422, "bad", {}, None),
    urllib.error.URLError("timeout"),
    OSError("reset"),
], ids=["http-error", "url-error", "os-error"])
def test_send_via_resend_wraps_network_errors(monkeypatch, error):
    def raise_error(req, timeout):
        raise error

    monkeypatch.setattr(inquiry_module.urllib.request, "urlopen", raise_error)
    with pytest.raises(SendError) as exc:
        send_via_resend(FAKE_KEY, "f@example.com", FAKE_TO, "s", "t")
    assert FAKE_KEY not in str(exc.value)


def test_send_via_resend_rejects_non_2xx(monkeypatch):
    monkeypatch.setattr(inquiry_module.urllib.request, "urlopen", lambda req, timeout: FakeResponse(301))
    with pytest.raises(SendError):
        send_via_resend(FAKE_KEY, "f@example.com", FAKE_TO, "s", "t")


@pytest.mark.parametrize("key,to", [("", FAKE_TO), (FAKE_KEY, "")])
def test_send_via_resend_requires_config(key, to):
    with pytest.raises(SendError):
        send_via_resend(key, "f@example.com", to, "s", "t")
