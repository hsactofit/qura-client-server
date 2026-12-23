"""Insurer quotes shared by the advisor, read from the CRM schema.

A quotation request in the CRM (``crm.quote_requests``) on an account linked to
this client (``crm.accounts.client_user_id``) shows here once the advisor has
shared it with the customer (``shared_at``). The client sees each insurer's
premium, IDV and add-ons next to the add-ons they asked for, and can choose one.
The choice is stored in ``client.quote_choices``; the CRM pulls it. A quotation
deleted in the CRM is hidden. The filter reads ``deleted_at`` through JSON so it
also works on a CRM database that does not have the column yet.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.db.models.quotes import QuoteChoice
from app.modules.policies.coverage import insurer_display_name

# Requests the client can still act on, and the ones they can look back at.
_OPEN = ("READY", "SHARED")
_VISIBLE = ("READY", "SHARED", "CONVERTED", "LOST")

_REQUESTS_SQL = text(
    """
    SELECT q.id, q.number, q.status, q.category_id, q.policy_type,
           q.vehicle_make, q.vehicle_model, q.vehicle_variant, q.registration_number,
           q.policy_expiry_date, q.required_coverages, q.recommended_offer_id,
           q.shared_at, q.final_insurer
    FROM crm.quote_requests q
    JOIN crm.accounts a ON a.id = q.account_id
    WHERE a.client_user_id = :uid AND q.shared_at IS NOT NULL AND q.status = ANY(:visible)
      AND to_jsonb(q) ->> 'deleted_at' IS NULL
    ORDER BY q.shared_at DESC
    LIMIT 50
    """
)

_OFFERS_SQL = text(
    """
    SELECT id, quote_request_id, insurer_id, premium, idv, ncb,
           add_ons, add_on_premiums, valid_until
    FROM crm.quote_offers
    WHERE quote_request_id = ANY(:ids) AND premium IS NOT NULL AND status <> 'DECLINED'
    ORDER BY premium
    """
)


async def crm_quotes_ready(session: AsyncSession) -> bool:
    found = await session.execute(
        text(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'crm' AND table_name IN ('quote_requests', 'quote_offers')"
        )
    )
    return found.scalar_one() == 2


def _day(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return None


def _has(add_ons: list[str], cover: str) -> bool:
    return any(a.lower() == cover.lower() for a in add_ons)


async def list_quotes(session: AsyncSession, user_id: str) -> list[dict]:
    if not await crm_quotes_ready(session):
        return []
    rows = (
        (
            await session.execute(
                _REQUESTS_SQL, {"uid": uuid.UUID(str(user_id)), "visible": list(_VISIBLE)}
            )
        )
        .mappings()
        .all()
    )
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    offers = (await session.execute(_OFFERS_SQL, {"ids": ids})).mappings().all()
    picks = (
        (
            await session.execute(
                select(QuoteChoice)
                .where(
                    QuoteChoice.user_id == uuid.UUID(str(user_id)),
                    QuoteChoice.quote_request_id.in_(ids),
                )
                .order_by(QuoteChoice.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    latest: dict[uuid.UUID, QuoteChoice] = {}
    for p in picks:
        latest.setdefault(p.quote_request_id, p)

    out = []
    for r in rows:
        wanted = list(r["required_coverages"] or [])
        mine = [o for o in offers if o["quote_request_id"] == r["id"]]
        quotes = []
        for o in mine:
            add_ons = list(o["add_ons"] or [])
            prices = o["add_on_premiums"] if isinstance(o["add_on_premiums"], dict) else {}
            quotes.append(
                {
                    "id": str(o["id"]),
                    "insurer": insurer_display_name(o["insurer_id"]),
                    "premium": float(o["premium"]),
                    "idv": float(o["idv"]) if o["idv"] is not None else None,
                    "ncb": o["ncb"],
                    "add_ons": [
                        {"name": a, "premium": prices.get(a), "wanted": _has(wanted, a)}
                        for a in add_ons
                    ],
                    "missing": [c for c in wanted if not _has(add_ons, c)],
                    "valid_until": _day(o["valid_until"]),
                    "recommended": o["id"] == r["recommended_offer_id"],
                }
            )
        pick = latest.get(r["id"])
        vehicle = " ".join(
            x for x in (r["vehicle_make"], r["vehicle_model"], r["vehicle_variant"]) if x
        )
        out.append(
            {
                "id": str(r["id"]),
                "ref": f"QR-{r['number']:04d}",
                "status": r["status"],
                "open": r["status"] in _OPEN,
                "insurance": r["category_id"],
                "policy_type": r["policy_type"],
                "vehicle": vehicle or None,
                "registration_number": r["registration_number"],
                "expiry_date": _day(r["policy_expiry_date"]),
                "wanted_add_ons": wanted,
                "shared_at": r["shared_at"].isoformat() if r["shared_at"] else None,
                "final_insurer": insurer_display_name(r["final_insurer"]),
                "quotes": quotes,
                "chosen": {
                    "offer_id": str(pick.offer_id),
                    "note": pick.note,
                    "at": pick.created_at.isoformat(),
                }
                if pick
                else None,
            }
        )
    return out


async def choose(
    session: AsyncSession, user_id: str, request_id: str, offer_id: str, note: str | None
) -> QuoteChoice:
    try:
        rid, oid, uid = uuid.UUID(request_id), uuid.UUID(offer_id), uuid.UUID(str(user_id))
    except ValueError as exc:
        raise ApiError("Quote not found", status_code=404) from exc
    if not await crm_quotes_ready(session):
        raise ApiError("Quote not found", status_code=404)
    found = (
        await session.execute(
            text(
                """
                SELECT q.status FROM crm.quote_requests q
                JOIN crm.accounts a ON a.id = q.account_id
                JOIN crm.quote_offers o ON o.quote_request_id = q.id
                WHERE q.id = :rid AND o.id = :oid AND a.client_user_id = :uid
                  AND q.shared_at IS NOT NULL AND o.premium IS NOT NULL AND o.status <> 'DECLINED'
                  AND to_jsonb(q) ->> 'deleted_at' IS NULL
                """
            ),
            {"rid": rid, "oid": oid, "uid": uid},
        )
    ).first()
    if found is None:
        raise ApiError("Quote not found", status_code=404)
    if found[0] not in _OPEN:
        raise ApiError(
            "This quotation is already closed. Please contact your advisor.", status_code=409
        )
    choice = QuoteChoice(
        user_id=uid, quote_request_id=rid, offer_id=oid, note=(note or "").strip()[:500] or None
    )
    session.add(choice)
    await session.flush()
    return choice
