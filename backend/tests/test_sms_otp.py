"""
KadaiGPT - Tests for SMS OTP delivery on /auth/forgot-password-phone (MSG91)

Covers:
  - SMS unconfigured -> behaviour unchanged (log only, no HTTP call).
  - SMS configured   -> correct MSG91 Flow request is built, and the OTP that is
                        sent is the one that actually verifies the reset.
  - Send failures (HTTP error, network error, MSG91 error body) -> generic
    response is unchanged and nothing leaks to the client.
  - `sms_enabled` is independent of the email-OTP config.
"""

import os
import random
import re
import sys
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app
from app.services.msg91_service import msg91_service, MSG91_SMS_ENDPOINT
from app.config import settings


@pytest.fixture
def client():
    return TestClient(app)


def _unique_phone() -> str:
    return "9" + "".join(str(random.randint(0, 9)) for _ in range(9))


def _register(client, phone: str) -> str:
    email = f"sms_otp_{datetime.now().timestamp()}_{random.randint(0, 9999)}@test.com"
    resp = client.post("/api/v1/auth/register", json={
        "email": email,
        "password": "SecurePass123!",
        "full_name": "SMS Owner",
        "store_name": "SMS Store",
        "phone": phone,
    })
    assert resp.status_code == 200, resp.text
    return email


@pytest.fixture
def mock_sms_http(monkeypatch):
    """Patch httpx.AsyncClient.post and record what MSG91 would have received."""
    recorder = {
        "calls": [],
        "status": 200,
        "json_body": {"type": "success", "message": "SMS sent"},
        "raise": None,
    }

    async def _fake_post(self, url, json=None, headers=None, **kwargs):
        recorder["calls"].append({"url": url, "json": json, "headers": headers})
        if recorder["raise"] is not None:
            raise recorder["raise"]
        return httpx.Response(recorder["status"], json=recorder["json_body"])

    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)
    return recorder


@pytest.fixture
def sms_unset(monkeypatch):
    """Ensure SMS looks unconfigured AND the demo OTP bypass is off.

    The demo OTP bypass is enabled by default whenever SMS is unconfigured, so
    it must be switched off here for this fixture to represent the genuine
    legacy "no SMS gateway" behaviour.
    """
    monkeypatch.setattr(settings, "enable_demo_otp", False)
    monkeypatch.setattr(msg91_service, "auth_key", "")
    monkeypatch.setattr(msg91_service, "sms_template_id", "")
    calls = []

    async def _spy(*args, **kwargs):
        calls.append((args, kwargs))
        return True

    monkeypatch.setattr(msg91_service, "send_sms_otp", _spy)
    return calls


@pytest.fixture
def sms_configured(monkeypatch):
    monkeypatch.setattr(msg91_service, "auth_key", "test_authkey")
    monkeypatch.setattr(msg91_service, "sms_template_id", "TPL_123")
    monkeypatch.setattr(msg91_service, "sms_sender_id", "")
    monkeypatch.setattr(msg91_service, "sms_otp_var", "var1")
    return msg91_service


_GENERIC_KEYS = {"message", "success", "expires_in"}


class TestEnabledFlag:
    def test_sms_disabled_when_only_email_configured(self, monkeypatch):
        monkeypatch.setattr(msg91_service, "auth_key", "key")
        monkeypatch.setattr(msg91_service, "email_from", "no-reply@example.com")
        monkeypatch.setattr(msg91_service, "email_domain", "example.com")
        monkeypatch.setattr(msg91_service, "email_template_id", "EMAIL_TPL")
        monkeypatch.setattr(msg91_service, "sms_template_id", "")
        assert msg91_service.enabled is True
        assert msg91_service.sms_enabled is False

    def test_sms_enabled_without_email_config(self, monkeypatch):
        monkeypatch.setattr(msg91_service, "auth_key", "key")
        monkeypatch.setattr(msg91_service, "email_from", "")
        monkeypatch.setattr(msg91_service, "email_domain", "")
        monkeypatch.setattr(msg91_service, "email_template_id", "")
        monkeypatch.setattr(msg91_service, "sms_template_id", "SMS_TPL")
        assert msg91_service.enabled is False
        assert msg91_service.sms_enabled is True

    def test_normalize_mobile(self):
        assert msg91_service._normalize_mobile("9876543210") == "919876543210"
        assert msg91_service._normalize_mobile("+91 98765 43210") == "919876543210"
        assert msg91_service._normalize_mobile("09876543210") == "919876543210"


class TestForgotPasswordPhoneSMS:
    def test_unconfigured_keeps_old_log_only_behaviour(self, client, sms_unset, mock_sms_http):
        phone = _unique_phone()
        _register(client, phone)

        resp = client.post("/api/v1/auth/forgot-password-phone", json={"phone": phone})

        assert resp.status_code == 200
        assert set(resp.json().keys()) == _GENERIC_KEYS
        assert resp.json()["success"] is True
        # No SMS HTTP call and the service method was never invoked.
        assert mock_sms_http["calls"] == []
        assert sms_unset == []

    def test_sends_otp_via_msg91_and_it_verifies(self, client, sms_configured, mock_sms_http):
        phone = _unique_phone()
        email = _register(client, phone)

        resp = client.post("/api/v1/auth/forgot-password-phone", json={"phone": phone})
        assert resp.status_code == 200
        assert set(resp.json().keys()) == _GENERIC_KEYS

        # Exactly one SMS request, correctly constructed.
        assert len(mock_sms_http["calls"]) == 1
        call = mock_sms_http["calls"][0]
        assert call["url"] == MSG91_SMS_ENDPOINT
        assert call["headers"]["authkey"] == "test_authkey"
        payload = call["json"]
        assert payload["template_id"] == "TPL_123"
        recipient = payload["recipients"][0]
        assert recipient["mobiles"] == "91" + phone
        otp = recipient["var1"]
        assert re.fullmatch(r"\d{6}", otp)

        # The OTP actually sent is the one that verifies & resets the password.
        verify = client.post("/api/v1/auth/verify-otp-reset", json={
            "phone": phone, "otp": otp, "new_password": "NewPass123!",
        })
        assert verify.status_code == 200, verify.text
        login = client.post("/api/v1/auth/login", data={
            "username": email, "password": "NewPass123!",
        })
        assert login.status_code == 200, login.text

    def test_http_failure_does_not_change_response_or_leak(self, client, sms_configured, mock_sms_http):
        mock_sms_http["status"] = 500
        mock_sms_http["json_body"] = {"type": "error", "message": "Invalid authkey"}
        phone = _unique_phone()
        _register(client, phone)

        resp = client.post("/api/v1/auth/forgot-password-phone", json={"phone": phone})

        assert resp.status_code == 200
        assert set(resp.json().keys()) == _GENERIC_KEYS
        assert "authkey" not in resp.text.lower()

    def test_network_error_is_swallowed(self, client, sms_configured, mock_sms_http):
        mock_sms_http["raise"] = httpx.ConnectError("boom")
        phone = _unique_phone()
        _register(client, phone)

        resp = client.post("/api/v1/auth/forgot-password-phone", json={"phone": phone})

        assert resp.status_code == 200
        assert set(resp.json().keys()) == _GENERIC_KEYS

    def test_msg91_error_body_treated_as_failure_but_still_generic(self, client, sms_configured, mock_sms_http):
        mock_sms_http["json_body"] = {"type": "error", "message": "DLT template not approved"}
        phone = _unique_phone()
        _register(client, phone)

        resp = client.post("/api/v1/auth/forgot-password-phone", json={"phone": phone})

        assert resp.status_code == 200
        assert set(resp.json().keys()) == _GENERIC_KEYS
        assert "DLT" not in resp.text
