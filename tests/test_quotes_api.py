"""Quotes shared by the advisor: list, add-on fit, and choosing one.

The service reads the CRM schema with raw SQL, which the in-memory fake cannot
run, so the service is tested with a scripted session and the routes with the
service patched out (auth, CSRF and validation are what the routes add).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from app.core.errors import ApiError
from app.db.models.quotes import QuoteChoice
from app.modules.quotes import service

from tests.phase4_helpers import seed_user, signin

URL = "/api/client/quotes"
USER = uuid.uuid4()
REQ = uuid.uuid4()
TATA = uuid.uuid4()
BAJAJ = uuid.uuid4()


class _Result:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def scalar_one(self) -> Any:
        return self._scalar

    def mappings(self) -> _Result:
        return self

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _Session:
    """Answers each execute() with the next scripted result."""

    def __init__(self, *results: _Result) -> None:
        self.results = list(results)
        self.added: list[Any] = []

    async def execute(self, *_args: Any, **_kwargs: Any) -> _Result:
        return self.results.pop(0)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None


def _request(status: str = "SHARED") -> dict[str, Any]:
    return {
        "id": REQ,
        "number": 7,
        "status": status,
        "category_id": "MOTOR",
        "policy_type": "PACKAGE",
        "vehicle_make": "Hyundai",
        "vehicle_model": "Creta",
        "vehicle_variant": None,
        "registration_number": "GJ01AB1234",
        "policy_expiry_date": date(2027, 1, 10),
        "required_coverages": ["Zero Depreciation", "Engine Protector"],
        "recommended_offer_id": TATA,
        "shared_at": datetime(2026, 12, 23, 10, 0, tzinfo=UTC),
        "final_insurer": None,
    }


def _offers() -> list[dict[str, Any]]:
    return [
        {
            "id": BAJAJ,
            "quote_request_id": REQ,
            "insurer_id": "BAJAJ_ALLIANZ",
            "premium": 17200,
            "idv": 880000,
            "ncb": "25%",
            "add_ons": ["Zero Depreciation"],
            "add_on_premiums": None,
            "valid_until": None,
        },
        {
            "id": TATA,
            "quote_request_id": REQ,
            "insurer_id": "TATA_AIG",
            "premium": 18500,
            "idv": 900000,
            "ncb": None,
            "add_ons": ["zero depreciation", "Engine Protector", "Key Cover"],
            "add_on_premiums": {"zero depreciation": 2400},
            "valid_until": datetime(2027, 1, 15, 0, 0, tzinfo=UTC),
        },
    ]


async def test_list_returns_nothing_before_crm_tables_exist() -> None:
    assert await service.list_quotes(_Session(_Result(scalar=0)), str(USER)) == []


async def test_list_shows_add_on_fit_recommended_and_latest_pick() -> None:
    pick = QuoteChoice(user_id=USER, quote_request_id=REQ, offer_id=BAJAJ, note="cheaper")
    pick.created_at = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    session = _Session(
        _Result(scalar=2), _Result([_request()]), _Result(_offers()), _Result([pick])
    )
    [q] = await service.list_quotes(session, str(USER))
    assert q["ref"] == "QR-0007" and q["open"] is True and q["vehicle"] == "Hyundai Creta"
    assert q["expiry_date"] == "2027-01-10"
    bajaj, tata = q["quotes"]
    assert bajaj["missing"] == ["Engine Protector"] and not bajaj["recommended"]
    assert tata["missing"] == [] and tata["recommended"] and tata["valid_until"] == "2027-01-15"
    assert {"name": "zero depreciation", "premium": 2400, "wanted": True} in tata["add_ons"]
    assert {"name": "Key Cover", "premium": None, "wanted": False} in tata["add_ons"]
    assert q["chosen"]["offer_id"] == str(BAJAJ) and q["chosen"]["note"] == "cheaper"


async def test_choose_stores_the_pick() -> None:
    session = _Session(_Result(scalar=2), _Result([("SHARED",)]))
    choice = await service.choose(session, str(USER), str(REQ), str(TATA), "  call me  ")
    assert session.added == [choice]
    assert choice.offer_id == TATA and choice.quote_request_id == REQ and choice.note == "call me"


@pytest.mark.parametrize(
    ("request_id", "results"),
    [
        ("not-a-uuid", []),  # bad id: refused before any query
        (str(REQ), [_Result(scalar=0)]),  # CRM tables not there yet
        (str(REQ), [_Result(scalar=2), _Result([])]),  # not theirs, not shared, or no such quote
    ],
)
async def test_choose_unknown_quote_is_404(request_id: str, results: list[_Result]) -> None:
    with pytest.raises(ApiError) as err:
        await service.choose(_Session(*results), str(USER), request_id, str(TATA), None)
    assert err.value.status_code == 404


async def test_choose_on_closed_request_is_409() -> None:
    session = _Session(_Result(scalar=2), _Result([("CONVERTED",)]))
    with pytest.raises(ApiError) as err:
        await service.choose(session, str(USER), str(REQ), str(TATA), None)
    assert err.value.status_code == 409 and session.added == []


# --- routes -------------------------------------------------------------------


@pytest.fixture
def patched(monkeypatch):  # type: ignore[no-untyped-def]
    calls: list[tuple] = []

    async def fake_list(_session, user_id):  # type: ignore[no-untyped-def]
        calls.append(("list", user_id))
        return [{"id": str(REQ)}]

    async def fake_choose(_session, user_id, request_id, offer_id, note):  # type: ignore[no-untyped-def]
        calls.append(("choose", user_id, request_id, offer_id, note))

    monkeypatch.setattr(service, "list_quotes", fake_list)
    monkeypatch.setattr(service, "choose", fake_choose)
    return calls


def test_routes_need_sign_in(db_client, patched) -> None:  # type: ignore[no-untyped-def]
    assert db_client.get(URL).status_code == 401
    assert db_client.post(f"{URL}/{REQ}/choose", json={"offer_id": str(TATA)}).status_code in (
        401,
        403,
    )
    assert patched == []


def test_list_and_choose_for_signed_in_client(db_client, store, patched) -> None:  # type: ignore[no-untyped-def]
    user = seed_user(store, "buyer@example.com")
    csrf = signin(db_client, "buyer@example.com")

    resp = db_client.get(URL)
    assert resp.status_code == 200 and resp.json()["data"] == [{"id": str(REQ)}]

    no_token = db_client.post(f"{URL}/{REQ}/choose", json={"offer_id": str(TATA)})
    assert no_token.status_code == 403

    bad = db_client.post(f"{URL}/{REQ}/choose", json={}, headers={"X-CSRF-Token": csrf})
    assert bad.status_code == 422

    ok = db_client.post(
        f"{URL}/{REQ}/choose",
        json={"offer_id": str(TATA), "note": "ok"},
        headers={"X-CSRF-Token": csrf},
    )
    assert ok.status_code == 200, ok.text
    assert ("choose", str(user.id), str(REQ), str(TATA), "ok") in [
        tuple(str(x) if isinstance(x, uuid.UUID) else x for x in c) for c in patched
    ]


@pytest.mark.asyncio
async def test_a_quotation_deleted_in_the_crm_is_left_out() -> None:
    """Both queries, read as text: the scripted session above does not run SQL."""
    seen: list[str] = []

    class _Recorder(_Session):
        async def execute(self, *args: Any, **_kwargs: Any) -> _Result:
            seen.append(str(args[0]))
            return self.results.pop(0)

    assert await service.list_quotes(_Recorder(_Result(scalar=2), _Result()), str(USER)) == []
    with pytest.raises(ApiError) as gone:
        await service.choose(
            _Recorder(_Result(scalar=2), _Result()), str(USER), str(REQ), str(TATA), None
        )
    assert gone.value.status_code == 404
    queries = [q for q in seen if "FROM crm.quote_requests" in q]
    assert len(queries) == 2
    assert all("->> 'deleted_at' IS NULL" in q for q in queries)
