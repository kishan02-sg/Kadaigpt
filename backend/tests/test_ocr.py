"""
KadaiGPT - Tests for OCR endpoints (/ocr/*)

Focus: a scan processed without a configured Gemini model runs the simulated
demo path and MUST be labelled `is_demo: true` so the UI can warn the user
instead of presenting fake items as a real extraction.
"""

import base64
import io
import os
import sys
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def auth_headers(client):
    register_data = {
        "email": f"ocr_test_{datetime.now().timestamp()}@test.com",
        "password": "testpass123",
        "full_name": "OCR Test Owner",
        "store_name": "OCR Test Store",
    }
    response = client.post("/api/v1/auth/register", json=register_data)
    assert response.status_code == 200, response.text
    token = response.json().get("access_token")
    return {"Authorization": f"Bearer {token}"}


class TestOCRDemoLabeling:
    def test_process_requires_auth(self, client):
        response = client.post(
            "/api/v1/ocr/process",
            files={"file": ("bill.png", _png_bytes(), "image/png")},
        )
        assert response.status_code == 401

    def test_process_is_labeled_demo_without_gemini_key(self, client, auth_headers):
        """No GOOGLE_API_KEY configured -> demo path -> is_demo must be true."""
        response = client.post(
            "/api/v1/ocr/process",
            files={"file": ("bill.png", _png_bytes(), "image/png")},
            data={"language": "en"},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["is_demo"] is True
        assert isinstance(data.get("demo_note"), str) and data["demo_note"]
        # The demo path still returns simulated items, so the UI has to label them.
        assert isinstance(data["items"], list) and len(data["items"]) > 0

    def test_process_base64_is_labeled_demo_without_gemini_key(self, client, auth_headers):
        encoded = base64.b64encode(_png_bytes()).decode()
        response = client.post(
            "/api/v1/ocr/process-base64",
            data={"image_base64": encoded, "language": "en"},
            headers=auth_headers,
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["is_demo"] is True
        assert isinstance(data.get("demo_note"), str) and data["demo_note"]
