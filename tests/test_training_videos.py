"""The home page's training videos: GET /api/training/videos and the link signer.
No network: the storage account is a fake that hands out a delegation key."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from azure.storage.filedatalake import UserDelegationKey
from fastapi.testclient import TestClient

from app.api import training
from app.core.config import Settings
from app.integrations.storage.read_links import ReadLinkSigner, account_from_storage_url
from app.main import app

NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)


def _key() -> UserDelegationKey:
    key = UserDelegationKey()
    key.signed_oid = "00000000-0000-0000-0000-000000000001"
    key.signed_tid = "00000000-0000-0000-0000-000000000002"
    key.signed_start = "2026-12-02T07:55:00Z"
    key.signed_expiry = "2026-12-03T08:00:00Z"
    key.signed_service = "b"
    key.signed_version = "2021-08-06"
    key.value = "dGVzdC1rZXktdGVzdC1rZXktdGVzdC1rZXk="
    return key


class FakeService:
    def __init__(self) -> None:
        self.asked: list[tuple[datetime, datetime]] = []

    def get_user_delegation_key(self, start, expiry):
        self.asked.append((start, expiry))
        return _key()


# --- The signer -------------------------------------------------------------------------------


class TestSigner:
    def test_a_read_only_https_link_to_one_file_on_the_blob_endpoint(self) -> None:
        signer = ReadLinkSigner("stvziaicomprod", "training", service_client=FakeService())
        url, expires = signer.link("I08 Repairable Spares.mp4", minutes=180, now=NOW)
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        assert parsed.scheme == "https" and parsed.netloc == "stvziaicomprod.blob.core.windows.net"
        assert parsed.path == "/training/I08%20Repairable%20Spares.mp4"
        assert query["sp"] == ["r"] and query["spr"] == ["https"] and query["sr"] == ["b"]
        assert "skoid" in query, "a user-delegation link, not an account-key one"
        assert expires == NOW + timedelta(minutes=180)
        assert query["se"] == ["2026-12-02T11:00:00Z"]

    def test_the_delegation_key_is_reused_until_it_would_run_out(self) -> None:
        service = FakeService()
        signer = ReadLinkSigner("acct", "training", service_client=service)
        for minutes_later in (0, 30, 600):
            signer.link("a.mp4", minutes=180, now=NOW + timedelta(minutes=minutes_later))
        assert len(service.asked) == 1
        signer.link("a.mp4", minutes=180, now=NOW + timedelta(hours=22))   # 22 h + 3 h > 24 h
        assert len(service.asked) == 2

    def test_an_account_key_signs_without_asking_azure(self) -> None:
        signer = ReadLinkSigner("acct", "training", account_key="a2V5a2V5a2V5a2V5",
                                service_client=FakeService())
        url, _ = signer.link("a.mp4", minutes=60, now=NOW)
        assert "sig=" in url and "skoid" not in url

    def test_account_and_container_are_required(self) -> None:
        with pytest.raises(ValueError):
            ReadLinkSigner("", "training")

    @pytest.mark.parametrize("url, account", [
        ("abfss://landing@stvziaicomprod.dfs.core.windows.net/x", "stvziaicomprod"),
        ("abfss://landing@stvziaicomnonprod.dfs.core.windows.net", "stvziaicomnonprod"),
        ("", ""), ("C:/data", ""), ("abfss://c@example.com/x", ""),
    ])
    def test_the_account_comes_from_storage_url(self, url, account) -> None:
        assert account_from_storage_url(url) == account


# --- The route --------------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(app)


def _settings(monkeypatch, **overrides) -> None:
    base = dict(storage_url="abfss://landing@stvziaicomprod.dfs.core.windows.net/odata")
    base.update(overrides)
    s = Settings(_env_file=None, **base)
    monkeypatch.setattr(training, "get_settings", lambda: s)
    training._signer.cache_clear()


class TestRoute:
    def test_every_video_with_a_link_and_never_cached(self, client, monkeypatch) -> None:
        _settings(monkeypatch)
        service = FakeService()
        monkeypatch.setattr(training, "_signer", lambda account, container, key: ReadLinkSigner(
            account, container, account_key=key, service_client=service))
        response = client.get("/api/training/videos")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        body = response.json()
        assert body["unavailable_reason"] is None
        assert [v["initiative"] for v in body["videos"]] == ["I07", "I08", "I13"]
        for video in body["videos"]:
            assert video["url"].startswith("https://stvziaicomprod.blob.core.windows.net/training/")
            assert video["expires_at"] and video["duration_seconds"] > 0
        assert len(service.asked) == 1, "one delegation key for all three links"

    def test_no_storage_lists_the_videos_without_links(self, client, monkeypatch) -> None:
        _settings(monkeypatch, storage_url="")
        body = client.get("/api/training/videos").json()
        assert len(body["videos"]) == 3 and all(v["url"] is None for v in body["videos"])
        assert body["unavailable_reason"]

    def test_azure_refusing_the_key_is_not_a_500(self, client, monkeypatch) -> None:
        _settings(monkeypatch)

        class Refusing:
            def get_user_delegation_key(self, start, expiry):
                raise PermissionError("AuthorizationPermissionMismatch")

        monkeypatch.setattr(training, "_signer", lambda account, container, key: ReadLinkSigner(
            account, container, service_client=Refusing()))
        response = client.get("/api/training/videos")
        assert response.status_code == 200 and response.json()["unavailable_reason"]

    def test_a_named_account_overrides_storage_url_and_never_gets_its_key(self, monkeypatch) -> None:
        _settings(monkeypatch, training_storage_account="stother", azure_storage_account_key="secret")
        signer = training.get_signer()
        assert signer.account == "stother" and signer._account_key == ""

    def test_signed_in_users_only(self) -> None:
        from tests.test_write_roles import _routes

        found = [(path, signed_in) for path, method, _, signed_in in _routes()
                 if path == "/api/training/videos" and method == "GET"]
        assert found == [("/api/training/videos", True)]

    def test_every_video_file_is_named_once(self) -> None:
        files = [v.file for v in training.VIDEOS]
        assert len(set(files)) == len(files) and all(f.endswith(".mp4") for f in files)
