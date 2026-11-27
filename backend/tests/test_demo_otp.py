"""
KadaiGPT - Tests for the temporary DEMO OTP bypass on phone password reset.

The bypass is armed ONLY when BOTH gates hold:
  1. settings.enable_demo_otp is true, AND
  2. MSG91 SMS is NOT configured (msg91_service.sms_enabled is false).

If either gate is false the demo code must be rejected and only the normal
per-user OTP path runs. The most important case is #2: SMS configured while the
demo flag is still true -> the bypass MUST NOT work.
"""

import os
import random
import re
import sys
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app
from app.config import settings
from app.services.msg91_service import msg91_service
import app.routers.auth as auth_router

DEMO_CODE = "000000"


@pytest.fixture
def client():
    return TestClient(app)


def _unique_phone() -> str:
    return "9" + "".join(str(random.randint(0, 9)) for _ in range(9))


def _register(client, phone: str, password: str = "SecurePass123!") -> str:
    email = f"demo_otp_{datetime.now().timestamp()}_{random.randint(0, 9999)}@test.com"
    resp = client.post("/api/v1/auth/register", json={
        "email": email,
        "password": password,
        "full_name": "Demo Owner",
        "store_name": "Demo Store",
        "phone": phone,
    })
    assert resp.status_code == 200, resp.text
    return email


def _forgot(client, phone: str):
    return client.post("/api/v1/auth/forgot-password-phone", json={"phone": phone})


def _verify(client, phone: str, otp: str, new_password: str = "NewPass123!"):
    return client.post("/api/v1/auth/verify-otp-reset", json={
        "phone": phone, "otp": otp, "new_password": new_password,
    })


def _login_ok(client, email: str, password: str) -> bool:
    return client.post("/api/v1/auth/login", data={
        "username": email, "password": password,
    }).status_code == 200


@pytest.fixture
def demo_on(monkeypatch):
    """Both gates armed: flag on, SMS unconfigured."""
    monkeypatch.setattr(settings, "enable_demo_otp", True)
    monkeypatch.setattr(settings, "demo_otp_code", DEMO_CODE)
    monkeypatch.setattr(msg91_service, "auth_key", "")
    monkeypatch.setattr(msg91_service, "sms_template_id", "")
    yield


@pytest.fixture
def sms_configured(monkeypatch):
    """SMS fully configured -> sms_enabled True (send is stubbed, no HTTP)."""
    monkeypatch.setattr(msg91_service, "auth_key", "test_authkey")
    monkeypatch.setattr(msg91_service, "sms_template_id", "TPL_123")

    async def _ok(to_phone, otp):
        return True

    monkeypatch.setattr(msg91_service, "send_sms_otp", _ok)
    yield


class TestDemoArmed:
    def test_forgot_response_advertises_demo_mode(self, client, demo_on):
        phone = _unique_phone()
        _register(client, phone)

        resp = _forgot(client, phone)

        assert resp.status_code == 200
        body = resp.json()
        assert body["demo_mode"] is True
        assert body["demo_otp_hint"] == DEMO_CODE

    def test_demo_code_resets_password_without_prior_request(self, client, demo_on):
        phone = _unique_phone()
        email = _register(client, phone)

        resp = _verify(client, phone, DEMO_CODE)

        assert resp.status_code == 200, resp.text
        assert _login_ok(client, email, "NewPass123!")

    def test_demo_code_after_forgot_request(self, client, demo_on):
        phone = _unique_phone()
        email = _register(client, phone)

        assert _forgot(client, phone).status_code == 200
        assert _verify(client, phone, DEMO_CODE).status_code == 200
        assert _login_ok(client, email, "NewPass123!")

    def test_missing_phone_gets_generic_invalid(self, client, demo_on):
        """No registered user -> same 'Invalid OTP' shape as a wrong code."""
        resp = _verify(client, _unique_phone(), DEMO_CODE)

        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid OTP. Please try again."

    def test_response_identical_for_existing_and_missing(self, client, demo_on):
        existing = _unique_phone()
        _register(client, existing)
        missing = _unique_phone()

        r1 = _forgot(client, existing)
        r2 = _forgot(client, missing)

        assert r1.status_code == r2.status_code == 200
        assert set(r1.json().keys()) == set(r2.json().keys())
        # Static flag + hint: identical for every number (no enumeration).
        assert r1.json()["demo_mode"] is True and r2.json()["demo_mode"] is True
        assert r1.json()["demo_otp_hint"] == r2.json()["demo_otp_hint"] == DEMO_CODE


class TestDemoGates:
    def test_rejected_when_flag_disabled(self, client, monkeypatch, demo_on):
        monkeypatch.setattr(settings, "enable_demo_otp", False)
        phone = _unique_phone()
        email = _register(client, phone)

        forgot = _forgot(client, phone)
        assert forgot.status_code == 200
        assert "demo_mode" not in forgot.json()

        resp = _verify(client, phone, DEMO_CODE)
        assert resp.status_code == 400
        # Password unchanged.
        assert _login_ok(client, email, "SecurePass123!")

    def test_rejected_when_sms_configured_even_if_flag_true(self, client, sms_configured, monkeypatch):
        """THE critical case: SMS live but the demo flag is still true."""
        monkeypatch.setattr(settings, "enable_demo_otp", True)
        monkeypatch.setattr(settings, "demo_otp_code", DEMO_CODE)
        # Sanity: the second gate is genuinely closed.
        assert msg91_service.sms_enabled is True
        assert auth_router._demo_otp_active() is False

        phone = _unique_phone()
        email = _register(client, phone)

        forgot = _forgot(client, phone)
        assert forgot.status_code == 200
        assert "demo_mode" not in forgot.json()

        resp = _verify(client, phone, DEMO_CODE)
        assert resp.status_code == 400
        # The demo code did NOT reset anything: old password still works, new one doesn't.
        assert _login_ok(client, email, "SecurePass123!")
        assert not _login_ok(client, email, "NewPass123!")

    def test_sms_response_is_generic_not_demo_hint(self, client, sms_configured, monkeypatch):
        monkeypatch.setattr(settings, "enable_demo_otp", True)
        phone = _unique_phone()
        _register(client, phone)

        body = _forgot(client, phone).json()

        assert set(body.keys()) == {"message", "success", "expires_in"}
        assert "demo_otp_hint" not in body


class TestRealOtpPath:
    def test_real_otp_verifies_while_demo_is_armed(self, client, demo_on, monkeypatch):
        # Force the generated OTP to a known non-demo value.
        monkeypatch.setattr(auth_router.secrets, "randbelow", lambda n: 123456)
        phone = _unique_phone()
        email = _register(client, phone)

        assert _forgot(client, phone).status_code == 200

        # A real per-user OTP (not the demo code) still works.
        assert _verify(client, phone, "123456").status_code == 200
        assert _login_ok(client, email, "NewPass123!")

    def test_wrong_code_still_rejected_while_demo_armed(self, client, demo_on):
        phone = _unique_phone()
        email = _register(client, phone)
        assert _forgot(client, phone).status_code == 200

        resp = _verify(client, phone, "111111")
        assert resp.status_code == 400
        assert _login_ok(client, email, "SecurePass123!")
