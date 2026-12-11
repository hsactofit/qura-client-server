"""Account deletion (Google Play requires it for apps that create accounts)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from app.core.config import Settings
from app.db.models.assets import Asset
from app.db.models.engagement import Notification
from app.db.models.family import FamilyMember
from app.db.models.files import StoredFile
from app.db.models.identity import User, UserProfile
from app.db.models.kyc import KycDocument
from app.db.models.policies import Policy

from tests.conftest import build_settings
from tests.phase4_helpers import seed_user, signin


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(storage_dir=str(tmp_path))


def _file(store, settings, user, purpose, name):  # type: ignore[no-untyped-def]
    key = f"{purpose}/{name}"
    path = Path(settings.storage_dir) / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    stored = StoredFile(owner_user_id=user.id, purpose=purpose, storage_key=key, original_name=name)
    store.seed(stored)
    return stored, path


def _rows(store, model):  # type: ignore[no-untyped-def]
    return list(store.data.get(model, []))


def test_delete_requires_sign_in(db_client) -> None:
    assert db_client.post("/api/client/auth/delete-account").status_code == 401


def test_delete_requires_csrf(db_client, store) -> None:
    seed_user(store, "a@quramail.io")
    signin(db_client, "a@quramail.io")
    resp = db_client.post("/api/client/auth/delete-account", headers={"X-CSRF-Token": ""})
    assert resp.status_code == 403
    user = _rows(store, User)[0]
    assert not user.is_deleted


def test_delete_erases_personal_details_and_keeps_records(db_client, store, settings) -> None:
    a = seed_user(store, "a@quramail.io")
    b = seed_user(store, "b@quramail.io")
    a.phone = "+919000000001"
    a.address = "12 Road"
    # seed_user's profile is built before the user has an id, so link one here.
    profile = UserProfile(
        user_id=a.id,
        pan_number="ABCDE1234F",
        aadhaar_number="123412341234",
        date_of_birth=date(1990, 1, 1),
        annual_income=Decimal("1200000"),
    )
    store.data[UserProfile] = [p for p in _rows(store, UserProfile) if p.user_id is not None]
    store.seed(
        profile,
        FamilyMember(user_id=a.id, name="Kid", relation="CHILD"),
        FamilyMember(user_id=b.id, name="B kid", relation="CHILD"),
        Asset(user_id=a.id, asset_type="car", name="Car"),
        Notification(user_id=a.id, title="Hi", message="m", type="info", is_read=False),
        KycDocument(
            user_id=a.id,
            doc_type="pan",
            original_name="pan.pdf",
            content_type="application/pdf",
            status="pending",
        ),
        Policy(
            user_id=a.id,
            policy_number="A-1",
            policy_type="health",
            insurer_name="Acme",
            coverage_amount=Decimal("1000000"),
            premium_amount=Decimal("12000"),
            status="active",
            benefits=[],
            exclusions=[],
            policy_source="uploaded",
        ),
    )
    _, kyc_path = _file(store, settings, a, "kyc", "pan.pdf")
    _, avatar_path = _file(store, settings, a, "avatar", "me.png")
    _, policy_path = _file(store, settings, a, "policy", "policy.pdf")

    csrf = signin(db_client, "a@quramail.io")
    resp = db_client.post("/api/client/auth/delete-account", headers={"X-CSRF-Token": csrf})
    assert resp.status_code == 200, resp.text
    assert resp.json()["message"] == "Your account has been deleted"

    assert a.is_deleted is True and a.status == "INACTIVE"
    assert a.deleted_at is not None and a.token_invalidated_at is not None
    assert a.email == f"deleted-{a.id}@deleted.invalid"
    assert (a.full_name, a.phone, a.address, a.password_hash, a.photo_url) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert (
        profile.pan_number,
        profile.aadhaar_number,
        profile.date_of_birth,
        profile.annual_income,
    ) == (None, None, None, None)

    # Personal items are gone; another person's are untouched.
    assert [m.user_id for m in _rows(store, FamilyMember)] == [b.id]
    assert (
        _rows(store, Asset) == []
        and _rows(store, Notification) == []
        and _rows(store, KycDocument) == []
    )
    assert [f.purpose for f in _rows(store, StoredFile)] == ["policy"]
    assert not kyc_path.exists() and not avatar_path.exists()
    # Policy records and their documents are kept.
    assert len(_rows(store, Policy)) == 1 and policy_path.exists()
    assert not b.is_deleted and b.email == "b@quramail.io"


def test_deleted_account_is_signed_out_and_email_is_free_again(db_client, store) -> None:
    seed_user(store, "a@quramail.io")
    csrf = signin(db_client, "a@quramail.io")
    assert (
        db_client.post(
            "/api/client/auth/delete-account", headers={"X-CSRF-Token": csrf}
        ).status_code
        == 200
    )
    # The session cookie no longer works, even if a copy was kept.
    assert db_client.get("/api/client/auth/session").status_code == 401
    # The old password no longer signs in.
    resp = db_client.post(
        "/api/client/auth/signin", json={"email": "a@quramail.io", "password": "Password123"}
    )
    assert resp.status_code == 401
    # The address can start a new account.
    seed_user(store, "a@quramail.io")
    signin(db_client, "a@quramail.io")
