import base64
import hashlib
import json
import time
from datetime import timedelta
from urllib.parse import quote

import httpx

from .endpoint_validation import build_identity_token_url, validate_data_api_url
from .errors import error_result
from .tool_models import DataApiTokenModel, success_result

ORDS_API_DATE = "20250531"
ORDS_CREDENTIAL_NAMES = (
    "OCI_IOT_ORDS_CLIENT_ID", "OCI_IOT_ORDS_CLIENT_SECRET", "OCI_IOT_ORDS_USERNAME", "OCI_IOT_ORDS_PASSWORD",
)
_DATA_API_TOKEN_CACHE: dict[tuple[str, ...], DataApiTokenModel] = {}


class DataApiTokenError(RuntimeError):
    def __init__(self, *, code: str, message: str, retry_hint: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.retry_hint = retry_hint
        self.details = details or {}


def _data_api_token_cache_key(*, domain_context: dict, env: dict) -> tuple[str, ...]:
    secret_fingerprint = hashlib.sha256(
        json.dumps([env["OCI_IOT_ORDS_CLIENT_SECRET"], env["OCI_IOT_ORDS_PASSWORD"]]).encode()
    ).hexdigest()
    return (
        *(str(domain_context.get(key) or "") for key in (
            "iot_domain_id", "iot_domain_group_id", "region", "data_host", "db_token_scope")),
        domain_context["domain_group_short_id"],
        domain_context["domain_short_id"],
        domain_context.get("db_allowed_identity_domain_host") or "",
        env["OCI_IOT_ORDS_CLIENT_ID"],
        env["OCI_IOT_ORDS_USERNAME"],
        secret_fingerprint,
    )


def require_operator_trust(*, domain_context: dict, env: dict) -> dict:
    host = domain_context.get("db_allowed_identity_domain_host")
    if not host:
        return error_result(code="missing_ords_configuration",
                            message="IoT domain has no ORDS identity host.",
                            details={"missing": ["db_allowed_identity_domain_host"]})
    try:
        build_identity_token_url(host)
    except ValueError:
        return error_result(code="invalid_ords_configuration", message="Invalid ORDS identity host.")
    allowed = env.get("OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS")
    if not allowed or allowed != host:
        return error_result(
            code="ords_operator_trust_required",
            message="The ORDS issuer differs from the operator-approved host." if allowed else "ORDS operator approval is missing.",
            retry_hint="Have the operator verify the issuer with the ORDS setup module and restart.",
            details={"state": "issuer_mismatch" if allowed else "missing_operator_trust"},
        )
    return success_result({"identity_host": host})


def _enforce_operator_trust(domain_context, env):
    result = require_operator_trust(domain_context=domain_context, env=env)
    if not result["ok"]:
        error = result["error"]
        raise DataApiTokenError(code=error["code"], message=error["message"],
                                retry_hint=error.get("retry_hint"), details=error.get("details"))


def clear_data_api_token_cache() -> None:
    _DATA_API_TOKEN_CACHE.clear()


def get_cached_data_api_token(*, domain_context: dict, env: dict, now) -> DataApiTokenModel:
    _enforce_operator_trust(domain_context, env)
    current_time = now()
    cache_key = _data_api_token_cache_key(domain_context=domain_context, env=env)
    cached_token = _DATA_API_TOKEN_CACHE.get(cache_key)
    if cached_token is not None and cached_token.expires_at > current_time:
        return cached_token.model_copy(update={"cache_hit": True})

    token = mint_data_api_token(
        domain_context=domain_context,
        env=env,
        now=lambda: current_time,
    )
    _DATA_API_TOKEN_CACHE[cache_key] = token
    return token.model_copy(update={"cache_hit": False})


def build_ords_base_url(domain_context: dict) -> str:
    return f"https://{domain_context['data_host']}/ords/{domain_context['domain_short_id']}/{ORDS_API_DATE}"


def build_twin_filter(digital_twin_instance_id: str) -> dict:
    return {"$and": [{"digital_twin_instance_id": digital_twin_instance_id}]}


def encode_q(filter_payload: dict) -> str:
    return json.dumps(filter_payload, separators=(",", ":"))


def require_token_credentials(env: dict) -> dict:
    required = list(ORDS_CREDENTIAL_NAMES)
    missing = [name for name in required if not env.get(name)]
    if missing:
        return error_result(
            code="missing_token_credentials",
            message="Missing one or more OCI IoT ORDS credential environment variables.",
            retry_hint="Set the missing OCI_IOT_ORDS_* environment variables and retry.",
            details={"missing": missing},
        )

    return success_result({"present": required, "missing": []})


def mint_data_api_token(*, domain_context: dict, env: dict, now) -> DataApiTokenModel:
    _enforce_operator_trust(domain_context, env)
    token_url = build_identity_token_url(domain_context["db_allowed_identity_domain_host"])
    scope = (
        f"/{domain_context['domain_group_short_id']}/iot/"
        f"{domain_context['domain_short_id']}"
    )
    auth = base64.b64encode(
        f"{env['OCI_IOT_ORDS_CLIENT_ID']}:{env['OCI_IOT_ORDS_CLIENT_SECRET']}".encode()
    ).decode()

    try:
        response = httpx.post(
            token_url,
            headers={
                "Authorization": f"Basic {auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "password",
                "username": env["OCI_IOT_ORDS_USERNAME"],
                "password": env["OCI_IOT_ORDS_PASSWORD"],
                "scope": scope,
            },
            timeout=30.0,
            follow_redirects=False,
        )
        response.raise_for_status()
        payload = response.json()
        access_token = payload["access_token"]
        token_type = payload["token_type"]
        expires_in = payload["expires_in"]
        if (not isinstance(access_token, str) or not access_token
                or any(ord(c) <= 32 or ord(c) >= 127 for c in access_token)
                or token_type != "Bearer" or type(expires_in) is not int or expires_in <= 0):
            raise ValueError("Invalid token fields")
        expires_at = now() + timedelta(seconds=expires_in)
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        raise DataApiTokenError(
            code="data_plane_error",
            message="Failed to mint an IoT Data API bearer token.",
            retry_hint="Verify the ORDS credentials and domain access, then retry.",
            details={"status_code": status_code},
        ) from None
    except httpx.RequestError:
        raise DataApiTokenError(
            code="data_plane_error",
            message="Failed to mint an IoT Data API bearer token.",
            retry_hint="Verify the ORDS credentials and domain access, then retry.",
            details={},
        ) from None
    except (KeyError, TypeError, ValueError, OverflowError):
        raise DataApiTokenError(
            code="data_plane_error",
            message="IoT Data API token endpoint returned an invalid response.",
            retry_hint="Verify the ORDS credentials and domain access, then retry.",
            details={},
        ) from None

    return DataApiTokenModel(
        access_token=access_token,
        token_type=token_type,
        expires_in=expires_in,
        expires_at=expires_at,
    )


def _get_json(*, url: str, token: str, params: dict, timeout: float = 30.0) -> dict:
    validate_data_api_url(url)
    if not isinstance(token, str) or not token or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
        raise ValueError("Invalid bearer token.")
    try:
        response = httpx.get(
            url, headers={"Authorization": f"Bearer {token}"}, params=params,
            timeout=timeout, follow_redirects=False,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Expected an object")
        return payload
    except httpx.TimeoutException:
        raise TimeoutError("IoT Data API read timed out.") from None
    except (httpx.HTTPError, ValueError) as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        raise DataApiTokenError(code="data_plane_error", message="IoT Data API read failed.",
                                details={"status_code": status}) from None


def _remaining_timeout(timeout, deadline):
    remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError("IoT Data API wait budget expired.")
    return remaining


def get_collection_record(*, base_url: str, path: str, token: str, record_id: str, timeout: float = 30.0, deadline: float | None = None) -> dict:
    if not record_id or record_id in (".", "..") or any(c in record_id for c in "/\\%?#"):
        raise ValueError("record_id must be one opaque path segment.")
    kwargs = {} if timeout == 30.0 and deadline is None else {"timeout": _remaining_timeout(timeout, deadline)}
    return _get_json(url=f"{base_url}{path}/{quote(record_id, safe='')}", token=token, params={}, **kwargs)


class CollectionRecords(list):
    """Legacy rows with explicit sampling completeness."""
    incomplete = False


def list_collection_records(
    *,
    base_url: str,
    path: str,
    token: str,
    params: dict,
    target_count: int,
    timeout: float = 30.0,
    deadline: float | None = None,
) -> list[dict]:
    records = []
    offset = 0
    scanned = 0
    incomplete = False
    exhausted = False
    while len(records) < target_count and scanned < 500:
        kwargs = {} if timeout == 30.0 and deadline is None else {"timeout": _remaining_timeout(timeout, deadline)}
        page = _get_json(
            url=f"{base_url}{path}",
            token=token,
            params={**params, "limit": min(100, target_count), "offset": offset},
            **kwargs,
        )
        items = page.get("items")
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise DataApiTokenError(code="data_plane_error", message="Malformed IoT Data API collection.")
        continuation = page.get("hasMore", page.get("has_more"))
        if continuation is not None and type(continuation) is not bool:
            incomplete = True
        if not items:
            incomplete = incomplete or continuation is True
            exhausted = not incomplete
            break
        records.extend(items)
        offset += len(items)
        scanned += len(items)
        if continuation is False:
            exhausted = True
            break

    result = CollectionRecords(records[:target_count])
    result.incomplete = incomplete or len(records) > target_count or (not exhausted and (len(records) >= target_count or scanned >= 500))
    return result


def get_raw_command_record(*, base_url: str, token: str, request_id: str, timeout: float = 30.0, deadline: float | None = None) -> dict:
    return get_collection_record(
        base_url=base_url,
        path="/rawCommandData",
        token=token,
        record_id=request_id,
        timeout=timeout, deadline=deadline,
    )


def list_raw_command_records(
    *,
    base_url: str,
    token: str,
    digital_twin_instance_id: str,
    target_count: int,
    timeout: float = 30.0,
    deadline: float | None = None,
) -> list[dict]:
    return list_collection_records(
        base_url=base_url,
        path="/rawCommandData",
        token=token,
        params={"q": encode_q(build_twin_filter(digital_twin_instance_id))},
        target_count=target_count,
        timeout=timeout, deadline=deadline,
    )


def list_snapshot_records(
    *,
    base_url: str,
    token: str,
    digital_twin_instance_id: str,
    target_count: int,
    timeout: float = 30.0,
    deadline: float | None = None,
) -> list[dict]:
    return list_collection_records(
        base_url=base_url,
        path="/snapshotData",
        token=token,
        params={"q": encode_q(build_twin_filter(digital_twin_instance_id))},
        target_count=target_count,
        timeout=timeout, deadline=deadline,
    )


def list_historized_records(
    *,
    base_url: str,
    token: str,
    digital_twin_instance_id: str,
    target_count: int,
    timeout: float = 30.0,
    deadline: float | None = None,
) -> list[dict]:
    return list_collection_records(
        base_url=base_url,
        path="/historizedData",
        token=token,
        params={"q": encode_q(build_twin_filter(digital_twin_instance_id))},
        target_count=target_count,
        timeout=timeout, deadline=deadline,
    )


def list_rejected_data_records(
    *,
    base_url: str,
    token: str,
    digital_twin_instance_id: str,
    target_count: int,
    timeout: float = 30.0,
    deadline: float | None = None,
) -> list[dict]:
    return list_collection_records(
        base_url=base_url,
        path="/rejectedData",
        token=token,
        params={"q": encode_q(build_twin_filter(digital_twin_instance_id))},
        target_count=target_count,
        timeout=timeout, deadline=deadline,
    )
