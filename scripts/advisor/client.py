from contextlib import contextmanager
import base64
import hashlib
import hmac
from datetime import datetime, timezone
from urllib.parse import urlencode
import time

import httpx

from .config import Config

CONFIG = "/api/v5/account/config"
BALANCE = "/api/v5/account/balance"
FUNDING = "/api/v5/asset/balances"
POSITIONS = "/api/v5/account/positions"
VALUATION = "/api/v5/asset/asset-valuation"
ALLOWED = frozenset({CONFIG, BALANCE, FUNDING, POSITIONS, VALUATION})


class OKXError(RuntimeError):
    """Sanitized error without request or credential details."""


def signature(secret: str, timestamp: str, path: str) -> str:
    message = (timestamp + "GET" + path).encode()
    return base64.b64encode(hmac.digest(secret.encode(), message, hashlib.sha256)).decode()


class Client:
    def __init__(self, config: Config, transport: httpx.BaseTransport | None = None):
        self.config = config
        self._time_offset = 0.0
        self._synced = False
        self._sync_attempted = False
        self._capture_active = False
        self._read_only_verified = False
        self.http = httpx.Client(
            timeout=15, follow_redirects=False, trust_env=False, transport=transport,
            headers={"User-Agent": "crypto-investment-advisor-readonly/2.1"}
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.http.close()

    def _timestamp(self):
        # Public time endpoint: never sends authentication headers.
        if not self._synced and not (self._capture_active and self._sync_attempted):
            self._sync_attempted = True
            try:
                before = time.time()
                response = self.http.get("https://" + self.config.host + "/api/v5/public/time")
                after = time.time()
                if response.is_success:
                    payload = response.json()
                    if payload.get("code") == "0":
                        self._time_offset = int(payload["data"][0]["ts"]) / 1000 - (before + after) / 2
                        self._synced = True
            except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, AttributeError):
                pass  # Fall back to UTC system clock; OKX rejects stale signatures.
        return datetime.fromtimestamp(time.time() + self._time_offset, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _get(self, endpoint: str, params: dict[str, str] | None = None) -> list[dict]:
        if endpoint not in ALLOWED:
            raise OKXError("Endpoint blocked by read-only allowlist.")
        # Restrict the only supported query parameter.
        if params and not (endpoint == VALUATION and params == {"ccy": "USD"}):
            raise OKXError("Unsupported query parameters.")
        path = endpoint + ("?" + urlencode(params) if params else "")
        ts = self._timestamp()
        conf = self.config
        headers = {
            "OK-ACCESS-KEY": conf.api_key,
            "OK-ACCESS-SIGN": signature(conf.secret_key, ts, path),
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": conf.passphrase,
            "Accept": "application/json",
        }
        if conf.demo:
            headers["x-simulated-trading"] = "1"
        try:
            response = self.http.get("https://" + conf.host + path, headers=headers)
            if not response.is_success:
                raise OKXError(f"OKX HTTP status {response.status_code}. Check regional host, IP and access.")
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise OKXError("OKX request failed. Check network, host and system clock.") from None
        if not isinstance(payload, dict):
            raise OKXError("Unexpected OKX response.")
        code = payload.get("code")
        if code != "0":
            safe_code = code if isinstance(code, str) and code.isascii() and code.isdecimal() and len(code) <= 8 else "unknown"
            raise OKXError(f"OKX API error {safe_code}. Check read permission, region, IP and clock.")
        data = payload.get("data")
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise OKXError("Unexpected OKX data format.")
        return data

    @contextmanager
    def capture(self):
        """One permission check per bounded capture; never reuse across captures."""
        if self._capture_active:
            raise OKXError("Nested capture is not supported.")
        self._capture_active = True
        self._read_only_verified = False
        self._sync_attempted = False
        try:
            self.assert_read_only()
            yield
        finally:
            self._capture_active = False
            self._read_only_verified = False

    def assert_read_only(self):
        if self._capture_active and self._read_only_verified:
            return
        rows = self._get(CONFIG)
        raw = rows[0].get("perm") if len(rows) == 1 else None
        if not isinstance(raw, str) or {p.strip() for p in raw.split(",")} != {"read_only"}:
            raise OKXError("API permissions could not be verified as Read-only. Access refused.")
        if self._capture_active:
            self._read_only_verified = True

    def balances(self):
        self.assert_read_only()
        return self._get(BALANCE)

    def funding(self):
        self.assert_read_only()
        return self._get(FUNDING)

    def positions(self):
        self.assert_read_only()
        return self._get(POSITIONS)

    def valuation(self):
        self.assert_read_only()
        return self._get(VALUATION, {"ccy": "USD"})
