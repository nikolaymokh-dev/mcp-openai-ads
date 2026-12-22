"""Account registry: picks the account for a call and caches its basic info."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .client import AdsClient
from .config import AccountConfig, Config
from .errors import AdsAPIError, AdsResponseError, GuardError

NO_ACCOUNTS_HINT = (
    "no accounts configured: set OPENAI_ADS_API_KEY (one account) or "
    "OPENAI_ADS_API_KEY__<ALIAS> per account, or OPENAI_ADS_PARTNER_KEY + "
    "OPENAI_ADS_PARTNER_ACCOUNTS"
)


@dataclass(frozen=True)
class AccountInfo:
    alias: str
    account_id: str
    name: str | None
    currency: str
    timezone: str | None
    status: str | None
    review_status: str | None


class AccountRegistry:
    def __init__(self, config: Config, client: AdsClient) -> None:
        self._config = config
        self._client = client
        self._info: dict[str, AccountInfo] = {}

    async def pick(self, account: str | None, *, mutation: bool = False) -> AccountConfig:
        """Resolve `account` (alias or adacct_…) to a configured account.

        With several accounts configured, mutations never fall back to the default.
        """
        accounts = self._config.accounts
        if not accounts:
            raise GuardError(
                "no ad accounts configured: set OPENAI_ADS_API_KEY, "
                "OPENAI_ADS_API_KEY__<ALIAS> or OPENAI_ADS_PARTNER_KEY + "
                "OPENAI_ADS_PARTNER_ACCOUNTS"
            )
        wanted = (account or "").strip()
        if not wanted:
            if mutation and len(accounts) > 1:
                raise GuardError(
                    "several ad accounts are configured: pass account (alias or adacct_…) "
                    "explicitly for changes"
                )
            default = self._config.default_alias
            if default is None:
                raise GuardError(
                    "several ad accounts are configured: pass account or set "
                    "OPENAI_ADS_DEFAULT_ACCOUNT"
                )
            wanted = default
        for acc in accounts:
            if acc.alias == wanted.lower() or (acc.account_id and acc.account_id == wanted):
                if acc.partner:
                    await self.info(acc)  # verifies the partner header is honoured
                return acc
        failure = ""
        if wanted.startswith("adacct_"):
            for acc in accounts:
                if acc.account_id is not None:
                    continue
                try:
                    info = await self.info(acc)
                except AdsAPIError as exc:
                    failure = f" (account lookup failed: HTTP {exc.status})"
                    continue
                except (GuardError, AdsResponseError):
                    continue
                if info.account_id == wanted:
                    return acc
        known = ", ".join(a.alias for a in accounts)
        raise GuardError(f"unknown account {wanted!r}; configured aliases: {known}{failure}")

    async def info(self, acc: AccountConfig, *, refresh: bool = False) -> AccountInfo:
        if refresh or acc.alias not in self._info:
            self.remember(acc, await self._client.get(acc, "/ad_account"))
        return self._info[acc.alias]

    def remember(self, acc: AccountConfig, raw: dict[str, Any]) -> AccountInfo:
        """Cache account info from a GET /ad_account response."""
        account_id = str(raw.get("id") or "")
        if acc.partner and acc.account_id and not account_id:
            raise AdsResponseError(
                f"partner key returned no account id for alias {acc.alias!r}: the "
                "OpenAI-Ad-Account header seems unsupported; use "
                "OPENAI_ADS_API_KEY__<ALIAS> keys instead"
            )
        if acc.partner and acc.account_id and account_id != acc.account_id:
            raise GuardError(
                f"partner key returned {account_id or 'no account id'} for alias "
                f"{acc.alias!r} (expected {acc.account_id}): the OpenAI-Ad-Account "
                "header seems unsupported; use OPENAI_ADS_API_KEY__<ALIAS> keys instead"
            )
        review = raw.get("review")
        info = AccountInfo(
            alias=acc.alias,
            account_id=account_id if acc.partner else (account_id or acc.account_id or ""),
            name=raw.get("name"),
            currency=str(raw.get("currency_code") or ""),
            timezone=raw.get("timezone"),
            status=raw.get("status"),
            review_status=review.get("status") if isinstance(review, dict) else None,
        )
        self._info[acc.alias] = info
        return info
