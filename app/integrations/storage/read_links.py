"""Short-lived, read-only links to single files in a private storage container.

For content the browser fetches straight from storage -- the training videos
(``app.api.training``) -- so the bytes never pass through the app. The link is
a user-delegation SAS: signed with a key the app's managed identity asks the
storage account for, never with the account key, and good for one file, read
only, for ``minutes``.

The delegation key is cached and renewed well before it runs out, so a request
normally signs locally without calling Azure. Needs the identity to hold
Storage Blob Data Reader (or Contributor) on the account; the App Service
identities have Contributor.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

from app.core.logging import get_logger

logger = get_logger(__name__)

# How long one delegation key is asked for. Azure allows up to 7 days.
KEY_HOURS = 24

# Margin for clocks: a link starts a few minutes in the past.
CLOCK_SKEW = timedelta(minutes=5)


def account_from_storage_url(url: str) -> str:
    """'abfss://landing@stvziaicomprod.dfs.core.windows.net/x' -> 'stvziaicomprod'; '' when not one."""
    host = urlparse(url or "").netloc.rpartition("@")[2]
    return host.split(".", 1)[0] if host.endswith(".core.windows.net") else ""


class ReadLinkSigner:
    """Signs read-only links to files in one container of one account."""

    def __init__(
        self,
        account: str,
        container: str,
        *,
        account_key: str = "",
        service_client: object | None = None,
    ) -> None:
        if not account or not container:
            raise ValueError("a storage account and a container are both needed")
        self.account = account
        self.container = container
        self._account_key = account_key
        self._service = service_client
        self._key = None
        self._key_expires: datetime | None = None
        self._lock = threading.Lock()

    # --- Wiring --------------------------------------------------------------

    def _service_client(self):  # noqa: ANN202 - SDK type, imported lazily
        if self._service is None:
            from azure.identity import DefaultAzureCredential
            from azure.storage.filedatalake import DataLakeServiceClient

            # The dfs endpoint, as the Data Lake adapter uses -- the one the
            # app is known to reach.
            self._service = DataLakeServiceClient(
                account_url=f"https://{self.account}.dfs.core.windows.net",
                credential=DefaultAzureCredential(),
            )
        return self._service

    def _credential(self, now: datetime, minutes: int):  # noqa: ANN202
        """The account key when one is configured, else a delegation key that
        outlives this link."""
        if self._account_key:
            return self._account_key
        with self._lock:
            needed = now + timedelta(minutes=minutes) + CLOCK_SKEW
            if self._key is None or self._key_expires is None or self._key_expires <= needed:
                start = now - CLOCK_SKEW
                expires = now + timedelta(hours=max(KEY_HOURS, minutes // 60 + 1))
                self._key = self._service_client().get_user_delegation_key(start, expires)
                self._key_expires = expires
                logger.info("storage: new delegation key for %s, valid until %s", self.account, expires.isoformat())
            return self._key

    # --- The link ------------------------------------------------------------

    def link(self, name: str, *, minutes: int, now: datetime | None = None) -> tuple[str, datetime]:
        """A read-only https link to ``name`` and when it stops working."""
        from azure.storage.filedatalake import generate_file_sas

        now = now or datetime.now(timezone.utc)
        minutes = max(minutes, 5)
        expires = now + timedelta(minutes=minutes)
        token = generate_file_sas(
            account_name=self.account,
            file_system_name=self.container,
            directory_name="",
            file_name=name,
            credential=self._credential(now, minutes),
            permission="r",
            expiry=expires,
            start=now - CLOCK_SKEW,
            protocol="https",
        )
        # The blob endpoint: what a browser's video element reads with Range
        # requests. The same token is valid on it.
        url = f"https://{self.account}.blob.core.windows.net/{quote(self.container)}/{quote(name)}?{token}"
        return url, expires
