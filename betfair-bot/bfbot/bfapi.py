"""Minimal async client for the official Betfair Exchange API (UK, api.betfair.com).

Login uses the certificate endpoint when certs/client-2048.crt + .key exist (what Betfair recommends
for bots), otherwise the normal username/password login."""
from __future__ import annotations

import logging
import ssl
import time
from datetime import datetime, timezone

import aiohttp

log = logging.getLogger("bfbot.api")

LOGIN_URL = "https://identitysso.betfair.com/api/login"
CERT_LOGIN_URL = "https://identitysso-cert.betfair.com/api/certlogin"
KEEPALIVE_URL = "https://identitysso.betfair.com/api/keepAlive"
BETTING_URL = "https://api.betfair.com/exchange/betting/rest/v1.0/"
ACCOUNT_URL = "https://api.betfair.com/exchange/account/rest/v1.0/"

LOGIN_HELP = {
    "INVALID_USERNAME_OR_PASSWORD": "wrong username or password (run bflogin again)",
    "BETTING_RESTRICTED_LOCATION": "Betfair blocks logins from this server's country. The VPS needs to be in the UK "
                                   "(or another country Betfair allows)",
    "ACCOUNT_NOW_LOCKED": "account locked after too many failed logins; reset it on betfair.com",
    "ACCOUNT_ALREADY_LOCKED": "account locked; reset it on betfair.com",
    "PENDING_AUTH": "Betfair wants extra checks on the account: log in on betfair.com once and follow the prompts",
    "TELBET_TERMS_CONDITIONS_NA": "accept the latest terms on betfair.com first",
    "SECURITY_RESTRICTED_LOCATION": "Betfair blocks logins from this server's location",
    "CERT_AUTH_REQUIRED": "this account needs certificate login: run bfcert and upload the certificate",
    "STRONG_AUTH_CODE_REQUIRED": "2-step verification is on. Use certificate login (bfcert), "
                                 "or add the 6-digit code to the end of the password",
    "INVALID_CONNECTIVITY_TO_REGULATOR_DK": "regulator check failed",
    "KYC_SUSPEND": "Betfair needs identity documents: finish verification on betfair.com",
    "SUSPENDED": "account suspended",
    "CLOSED": "account closed",
    "SELF_EXCLUDED": "account is self-excluded",
}


class BetfairError(Exception):
    def __init__(self, code: str, msg: str = ""):
        super().__init__(f"{code}: {msg}" if msg else code)
        self.code = code


def to_ts(s: str | None) -> float:
    if not s:
        return 0.0
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class BfApi:
    def __init__(self, session: aiohttp.ClientSession, app_key: str, username: str, password: str,
                 cert_file: str = "", key_file: str = ""):
        self.s = session
        self.app_key, self.username, self.password = app_key, username, password
        self.cert_file, self.key_file = cert_file, key_file
        self.token = ""
        self.login_ts = 0.0
        self.calls = 0

    @property
    def login_kind(self) -> str:
        return "certificate" if self.cert_file else "password"

    async def login(self) -> None:
        data = {"username": self.username, "password": self.password}
        hdr = {"X-Application": self.app_key, "Accept": "application/json"}
        if self.cert_file:
            ctx = ssl.create_default_context()
            ctx.load_cert_chain(self.cert_file, self.key_file)
            async with self.s.post(CERT_LOGIN_URL, data=data, headers=hdr, ssl=ctx,
                                   timeout=aiohttp.ClientTimeout(total=20)) as r:
                j = await r.json(content_type=None)
            status, token = j.get("loginStatus"), j.get("sessionToken")
        else:
            async with self.s.post(LOGIN_URL, data=data, headers=hdr, timeout=aiohttp.ClientTimeout(total=20)) as r:
                j = await r.json(content_type=None)
            status, token = j.get("status") or j.get("loginStatus"), j.get("token") or j.get("sessionToken")
            if status == "FAIL":
                status = j.get("error") or "FAIL"
        if status != "SUCCESS" or not token:
            raise BetfairError(str(status), LOGIN_HELP.get(str(status), "login failed"))
        self.token = token
        self.login_ts = time.time()
        log.info("logged in to Betfair (%s login)", self.login_kind)

    async def keep_alive(self) -> None:
        hdr = {"X-Application": self.app_key, "X-Authentication": self.token, "Accept": "application/json"}
        async with self.s.get(KEEPALIVE_URL, headers=hdr, timeout=aiohttp.ClientTimeout(total=15)) as r:
            j = await r.json(content_type=None)
        if j.get("status") != "SUCCESS":
            log.info("keepAlive said %s; logging in again", j.get("error"))
            await self.login()

    async def _call(self, base: str, method: str, params: dict, retry: bool = True):
        if not self.token:
            await self.login()
        hdr = {"X-Application": self.app_key, "X-Authentication": self.token,
               "Content-Type": "application/json", "Accept": "application/json"}
        self.calls += 1
        async with self.s.post(base + method + "/", json=params, headers=hdr,
                               timeout=aiohttp.ClientTimeout(total=15)) as r:
            j = await r.json(content_type=None)
            if r.status == 200:
                return j
        detail = (j or {}).get("detail", {}) if isinstance(j, dict) else {}
        exc = next(iter(detail.values()), {}) if isinstance(detail, dict) else {}
        code = exc.get("errorCode") or (j or {}).get("faultstring") or f"HTTP {r.status}"
        if retry and code in ("INVALID_SESSION_INFORMATION", "NO_SESSION"):
            await self.login()
            return await self._call(base, method, params, retry=False)
        raise BetfairError(str(code), str(exc.get("errorDetails", "")))

    # ---------------------------------------------------------------- betting
    async def list_market_catalogue(self, event_type_id: str, countries: list[str], market_types: list[str],
                                    hours: float = 2.0, max_results: int = 40) -> list[dict]:
        now = time.time()
        return await self._call(BETTING_URL, "listMarketCatalogue", {
            "filter": {"eventTypeIds": [event_type_id], "marketCountries": countries, "marketTypeCodes": market_types,
                       "marketStartTime": {"from": iso(now - 300), "to": iso(now + hours * 3600)}, "inPlayOnly": False},
            "marketProjection": ["MARKET_START_TIME", "RUNNER_DESCRIPTION", "EVENT"],
            "sort": "FIRST_TO_START", "maxResults": max_results})

    async def list_market_book(self, market_ids: list[str], depth: int = 3) -> list[dict]:
        if not market_ids:
            return []
        return await self._call(BETTING_URL, "listMarketBook", {
            "marketIds": market_ids,
            "priceProjection": {"priceData": ["EX_BEST_OFFERS"], "exBestOffersOverrides": {"bestPricesDepth": depth}}})

    async def place_orders(self, market_id: str, instructions: list[dict], ref: str = "") -> dict:
        p = {"marketId": market_id, "instructions": instructions}
        if ref:
            p["customerRef"] = ref[:32]
        return await self._call(BETTING_URL, "placeOrders", p)

    async def cancel_orders(self, market_id: str, bet_ids: list[str]) -> dict:
        return await self._call(BETTING_URL, "cancelOrders", {
            "marketId": market_id, "instructions": [{"betId": b} for b in bet_ids]})

    async def list_current_orders(self, bet_ids: list[str]) -> list[dict]:
        if not bet_ids:
            return []
        j = await self._call(BETTING_URL, "listCurrentOrders", {"betIds": bet_ids[:250]})
        return j.get("currentOrders", [])

    # ---------------------------------------------------------------- account
    async def get_account_funds(self) -> dict:
        return await self._call(ACCOUNT_URL, "getAccountFunds", {})
