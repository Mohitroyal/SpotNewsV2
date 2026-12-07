import httpx
import logging
from django.conf import settings

logger = logging.getLogger(__name__)

class MSG91Service:
    # Match the exact FastAPI endpoint & payload format that delivered SMS reliably
    API_URL = "https://control.msg91.com/api/v5/flow/"

    @classmethod
    def send_otp(cls, mobile: str, otp: str) -> dict:
        if settings.DEBUG and not settings.MSG91_AUTHKEY:
            logger.info(f"[MSG91-MOCK] Would send OTP {otp} to {mobile}")
            return {"success": True, "request_id": "mock_req_123", "message": "Mock OTP sent"}

        if not settings.MSG91_AUTHKEY:
            return {"success": False, "error": "SMS service authentication is not configured."}
        if not settings.MSG91_TEMPLATE_ID:
            return {"success": False, "error": "SMS template is not configured."}

        sender_id = (getattr(settings, "MSG91_SENDER_ID", None) or "FOUZIA").strip()
        var_name = (getattr(settings, "MSG91_OTP_VARIABLE", None) or "otp").strip() or "otp"

        headers = {
            "authkey": settings.MSG91_AUTHKEY,
            "Content-Type": "application/json",
            "accept": "application/json",
        }

        payload = {
            "template_id": settings.MSG91_TEMPLATE_ID,
            "sender": sender_id,
            "short_url": "0",
            "mobiles": mobile,
            "otp": str(otp),
        }
        if var_name != "otp":
            payload[var_name] = str(otp)

        masked_mobile = mobile[:4] + "******" + mobile[-2:] if len(mobile) >= 6 else "****"
        print(
            f"[MSG91] Sending OTP -> url={cls.API_URL} template_id={settings.MSG91_TEMPLATE_ID} "
            f"sender={sender_id} mobile={masked_mobile} var={var_name}",
            flush=True,
        )

        try:
            with httpx.Client(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
                response = client.post(cls.API_URL, json=payload, headers=headers)

            print(f"[MSG91] Response status={response.status_code} body={response.text[:300]}", flush=True)
            try:
                resp_data = response.json()
            except Exception:
                resp_data = {"text": response.text[:200]}

            if isinstance(resp_data, dict):
                res_type = str(resp_data.get("type", "")).lower()
                req_id = resp_data.get("request_id") or resp_data.get("message")
                if response.status_code == 200 and res_type != "error":
                    return {"success": True, "request_id": str(req_id) if req_id else None, "message": "OTP request accepted"}
                err_msg = resp_data.get("message") or resp_data.get("msg") or "MSG91 rejected request"
                logger.error(f"[MSG91] Error response: {resp_data}")
                return {"success": False, "error": str(err_msg)}

            if response.status_code == 200:
                return {"success": True, "request_id": None, "message": "OTP request accepted"}
            return {"success": False, "error": f"SMS service returned HTTP {response.status_code}"}

        except httpx.TimeoutException:
            logger.error("[MSG91] Request timed out")
            return {"success": False, "error": "SMS gateway timed out. Please try again."}
        except Exception as e:
            logger.error(f"[MSG91] Exception during request: {str(e)}")
            return {"success": False, "error": "Exception calling MSG91"}
