"""
KadaiGPT - MSG91 delivery (email + SMS, for OTP / transactional messages)

Used to deliver one-time passwords by email and/or SMS. The OTP itself is
generated and verified by the app (see app.services.auth_state); MSG91 is only
the transport.

Email activates automatically when these env vars are set (otherwise the email
`enabled` property is False and callers fall back to SMTP / logging):

  MSG91_AUTH_KEY          - your MSG91 auth key
  MSG91_EMAIL_FROM        - verified sender email, e.g. no-reply@yourdomain.com
  MSG91_EMAIL_DOMAIN      - the domain verified in MSG91, e.g. yourdomain.com
  MSG91_EMAIL_TEMPLATE_ID - an MSG91 email template containing an {{otp}} variable

SMS activates independently (see `sms_enabled`) when these are set:

  MSG91_AUTH_KEY          - shared account auth key
  MSG91_SMS_TEMPLATE_ID   - a DLT-approved SMS template carrying the OTP variable
  MSG91_SMS_OTP_VAR       - template variable name that holds the OTP (default "var1")
  MSG91_SMS_SENDER_ID     - optional; sent only when set (some accounts use it)

MSG91 email requires a template (you create it in the MSG91 panel). The template
should reference the variables we send: otp, company_name.

MSG91 SMS uses the v5 Flow API (https://control.msg91.com/api/v5/flow) and is
template-based — India's TRAI/DLT rules require a registered sender + template,
so free-form SMS text is not possible. The OTP is substituted into the template
variable; there is no separate "message" body.
"""

import os
import logging

import httpx

logger = logging.getLogger("KadaiGPT.MSG91")

MSG91_EMAIL_ENDPOINT = "https://control.msg91.com/api/v5/email/send"
# MSG91 SMS "Flow" API — DLT-approved template send (different shape from email).
MSG91_SMS_ENDPOINT = "https://control.msg91.com/api/v5/flow"


class MSG91Service:
    def __init__(self):
        self.auth_key = os.getenv("MSG91_AUTH_KEY", "")
        # Email
        self.email_from = os.getenv("MSG91_EMAIL_FROM", "")
        self.email_domain = os.getenv("MSG91_EMAIL_DOMAIN", "")
        self.email_template_id = os.getenv("MSG91_EMAIL_TEMPLATE_ID", "")
        self.from_name = os.getenv("MSG91_EMAIL_FROM_NAME", "KadaiGPT")
        # SMS (v5 Flow API)
        self.sms_template_id = os.getenv("MSG91_SMS_TEMPLATE_ID", "")
        self.sms_sender_id = os.getenv("MSG91_SMS_SENDER_ID", "")
        self.sms_otp_var = os.getenv("MSG91_SMS_OTP_VAR", "var1")

    @property
    def enabled(self) -> bool:
        """True only when everything needed to send MSG91 *email* is configured."""
        return bool(
            self.auth_key
            and self.email_from
            and self.email_domain
            and self.email_template_id
        )

    @property
    def sms_enabled(self) -> bool:
        """True only when everything needed to send MSG91 *SMS* is configured.

        Deliberately independent of the email config: a fully configured
        email-OTP setup must NOT make SMS report as enabled (they use different
        endpoints, templates and DLT registration).
        """
        return bool(self.auth_key and self.sms_template_id)

    @staticmethod
    def _normalize_mobile(phone: str) -> str:
        """Normalise an Indian number to MSG91's expected `91XXXXXXXXXX` form."""
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        if digits.startswith("0"):
            digits = digits.lstrip("0")
        if len(digits) == 10:
            digits = "91" + digits
        return digits

    async def send_email_otp(self, to_email: str, otp: str, name: str = "") -> bool:
        """Send an OTP email via MSG91. Returns True on success, False otherwise."""
        if not self.enabled:
            return False

        payload = {
            "recipients": [
                {
                    "to": [{"email": to_email, "name": name or to_email}],
                    "variables": {
                        "otp": otp,
                        "company_name": self.from_name,
                        "name": name or "there",
                    },
                }
            ],
            "from": {"email": self.email_from, "name": self.from_name},
            "domain": self.email_domain,
            "template_id": self.email_template_id,
        }
        headers = {
            "authkey": self.auth_key,
            "accept": "application/json",
            "content-type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(MSG91_EMAIL_ENDPOINT, json=payload, headers=headers)
            if resp.status_code // 100 == 2:
                logger.info(f"[MSG91] OTP email sent to {to_email}")
                return True
            logger.warning(f"[MSG91] send failed ({resp.status_code}): {resp.text[:200]}")
            return False
        except Exception as e:
            logger.warning(f"[MSG91] send error: {type(e).__name__}: {e}")
            return False

    async def send_sms_otp(self, to_phone: str, otp: str) -> bool:
        """Send an OTP SMS via the MSG91 v5 Flow API. Returns True on success.

        Template-based by design (DLT compliance): the OTP is substituted into a
        DLT-approved template referenced by `MSG91_SMS_TEMPLATE_ID`. Never raises —
        callers get False and are expected to keep their response generic.
        """
        if not self.sms_enabled:
            return False

        mobile = self._normalize_mobile(to_phone)
        if not mobile:
            logger.warning("[MSG91] SMS send skipped — empty phone number")
            return False

        payload = {
            "template_id": self.sms_template_id,
            "short_url": "0",
            "recipients": [
                {
                    "mobiles": mobile,
                    self.sms_otp_var: otp,
                }
            ],
        }
        # Some accounts accept/require an explicit sender; only send it when set.
        if self.sms_sender_id:
            payload["sender"] = self.sms_sender_id

        headers = {
            "authkey": self.auth_key,
            "accept": "application/json",
            "content-type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(MSG91_SMS_ENDPOINT, json=payload, headers=headers)
            if resp.status_code // 100 != 2:
                logger.warning(f"[MSG91] SMS send failed ({resp.status_code}): {resp.text[:200]}")
                return False
            # MSG91 can return HTTP 200 with a body of {"type": "error", ...}.
            try:
                body = resp.json()
                if str(body.get("type", "")).lower() == "error":
                    logger.warning(f"[MSG91] SMS send failed: {str(body.get('message'))[:200]}")
                    return False
            except Exception:
                pass  # non-JSON 2xx body — treat as success
            logger.info(f"[MSG91] OTP SMS sent to {mobile}")
            return True
        except Exception as e:
            logger.warning(f"[MSG91] SMS send error: {type(e).__name__}: {e}")
            return False


# Singleton
msg91_service = MSG91Service()
