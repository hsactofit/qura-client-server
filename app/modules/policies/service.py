"""Policy queries and operations, always scoped to the authenticated user.

Ownership is enforced in every query by filtering on ``user_id``; a policy that
does not exist or belongs to another user returns 404 (no existence disclosure,
IDOR-safe). Document storage goes through the private storage backend and is
referenced via ``stored_files``; downloads are authorized and streamed, never
exposed through a public URL.

Field precedence for uploads (documented): user-supplied form values WIN over
AI-extracted values. Extraction only fills a field the user left blank. Nothing
is ever fabricated — a field unknown to both the user and the model stays null.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import storage
from app.core.config import Settings
from app.core.errors import ApiError
from app.core.uploads import DetectedFile
from app.db.models.files import StoredFile
from app.db.models.policies import Policy
from app.db.models.support import SupportTicket, TicketMessage
from app.modules.crm_sync import client as crm_client
from app.modules.crm_sync.service import CRM_STORAGE_PREFIX
from app.modules.policies import coverage, extraction
from app.modules.policies.schemas import (
    ConfirmPolicyRequest,
    PolicyRequest,
    PolicyStatusRequest,
    TrackPolicyRequest,
)

logger = logging.getLogger("qura.policies")


# --- Reads -----------------------------------------------------------------


async def list_policies(
    session: AsyncSession, user_id: str, *, status: str | None = None
) -> list[Policy]:
    stmt = select(Policy).where(Policy.user_id == user_id)
    if status and status != "all":
        stmt = stmt.where(Policy.status == status)
    stmt = stmt.order_by(Policy.created_at.desc())
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_policy(session: AsyncSession, user_id: str, policy_id: str) -> Policy:
    """Fetch one policy owned by the user, or 404 (no existence disclosure)."""
    result = await session.execute(
        select(Policy).where(Policy.id == policy_id, Policy.user_id == user_id)
    )
    policy = result.scalar_one_or_none()
    if policy is None:
        raise ApiError("Policy not found", status_code=404)
    return policy


# --- Coercion helpers ------------------------------------------------------


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _to_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _clean_str(value: Any, max_len: int | None = None) -> str | None:
    """Trimmed text, or None; cut to ``max_len`` so it always fits its column
    (AI extraction can return longer values than the database accepts)."""
    if value is None:
        return None
    text = str(value).strip()
    if max_len is not None:
        text = text[:max_len].strip()
    return text or None


# --- Extraction (review only; no persistence) ------------------------------


@dataclass
class ExtractionOutcome:
    """Result of an extract-only request for the review UI."""

    extracted: dict[str, Any]
    extraction_available: bool
    message: str


async def extract_only(
    settings: Settings, *, data: bytes, detected: DetectedFile
) -> ExtractionOutcome:
    """Run extraction for review. Does NOT create any policy record.

    When extraction is unavailable or fails, returns an all-null field set with
    an honest message instead of raising — the UI lets the user fill fields
    manually either way. Document bytes are not persisted here.
    """
    if not extraction.is_configured(settings):
        return ExtractionOutcome(
            extracted=extraction.empty_result(),
            extraction_available=False,
            message=(
                "Automatic extraction is not configured. "
                "Enter the policy details manually."
            ),
        )
    try:
        fields = await extraction.extract_policy(settings, data=data, detected=detected)
    except extraction.ExtractionError as exc:
        return ExtractionOutcome(
            extracted=extraction.empty_result(),
            extraction_available=True,
            message=str(exc),
        )
    return ExtractionOutcome(
        extracted=fields,
        extraction_available=True,
        message="Details extracted. Review and correct before saving.",
    )


# --- Upload (extract + merge + persist) ------------------------------------


def _reviewed_extraction(reviewed: dict[str, Any]) -> dict[str, Any]:
    """Sanitise the extraction the client sends back after reviewing it."""
    out: dict[str, Any] = {
        field: reviewed.get(field) for field in extraction.EXTRACTION_FIELDS
    }
    out["benefits"] = coverage._str_list(
        reviewed.get("benefits"), extraction.MAX_POINTS
    )
    out["exclusions"] = coverage._str_list(
        reviewed.get("exclusions"), extraction.MAX_POINTS
    )
    out["details"] = coverage.normalize_details(reviewed.get("details"))
    return out


# Documented precedence: user form value first, then extracted value.
def _merge_field(manual: Any, extracted: Any) -> Any:
    manual_clean = manual if manual not in (None, "") else None
    return manual_clean if manual_clean is not None else extracted


async def _find_duplicate(
    session: AsyncSession, user_id: str, *, sha256: str | None, policy_number: str | None
) -> Policy | None:
    """Detect an existing owned policy for idempotency.

    Two signals, strongest first: the same stored document (sha256) already
    linked to one of the user's policies, or the same policy_number owned by
    the user. Prevents accidental duplicate records on resubmission.
    """
    if sha256:
        # Find the user's stored policy documents with this content hash, then
        # the policy that references one of them. Two scoped lookups instead of
        # a join keeps this compatible with the row-level ownership model.
        files = await session.execute(
            select(StoredFile).where(
                StoredFile.owner_user_id == user_id,
                StoredFile.sha256 == sha256,
                StoredFile.purpose == "policy",
            )
        )
        for stored in files.scalars().all():
            match = await session.execute(
                select(Policy).where(
                    Policy.user_id == user_id,
                    Policy.document_file_id == stored.id,
                )
            )
            existing = match.scalar_one_or_none()
            if existing is not None:
                return existing
    if policy_number:
        result = await session.execute(
            select(Policy).where(
                Policy.user_id == user_id, Policy.policy_number == policy_number
            )
            # A renewal rewrites this row: two uploads at once take turns.
            .with_for_update()
        )
        return result.scalar_one_or_none()
    return None


_INSURER_FILLER = frozenset({
    "the", "general", "insurance", "assurance", "company", "co", "limited", "ltd",
    "pvt", "private", "corporation", "of", "and", "india",
})


def _insurer_words(name: str | None) -> set[str]:
    words = set(re.findall(r"[a-z0-9]+", (name or "").lower()))
    return (words - _INSURER_FILLER) or words


def _same_insurer(on_file: str | None, uploaded: str | None) -> bool:
    """"ICICI Lombard" and "ICICI Lombard General Insurance Co. Ltd." are one company."""
    a, b = _insurer_words(on_file), _insurer_words(uploaded)
    # The CRM's name for a company it has no code for says nothing either way.
    if not a or on_file == coverage.INSURER_NAMES["OTHER"]:
        return True
    return a <= b or b <= a


def _is_renewal(
    on_file: Policy,
    *,
    policy_number: str | None,
    insurer_name: str | None,
    start_date: date | None,
    end_date: date | None,
) -> bool:
    """True when an upload is the next term of a policy already on file."""
    if not policy_number or on_file.policy_number != policy_number:
        return False
    if not coverage.is_later_term(end_date, on_file.end_date):
        return False
    if start_date and on_file.start_date and start_date <= on_file.start_date:
        return False
    return _same_insurer(on_file.insurer_name, insurer_name)


def _term_record(policy: Policy) -> dict[str, Any]:
    """The term now on a policy row, as kept in ``details.previous_terms``."""

    def number(value: Any) -> float | None:
        return float(value) if value is not None else None

    return {
        "insurer_name": policy.insurer_name,
        "policy_type": policy.policy_type,
        "start_date": policy.start_date.isoformat() if policy.start_date else None,
        "end_date": policy.end_date.isoformat() if policy.end_date else None,
        "coverage_amount": number(policy.coverage_amount),
        "premium_amount": number(policy.premium_amount),
        "premium_frequency": policy.premium_frequency,
        "nominee_name": policy.nominee_name,
        "nominee_relationship": policy.nominee_relationship,
        "benefits": policy.benefits or [],
        "exclusions": policy.exclusions or [],
        "details": coverage.normalize_details(policy.details),
        "status": policy.status,
        "verification_status": policy.verification_status,
        "document_file_id": str(policy.document_file_id) if policy.document_file_id else None,
        "document_original_name": policy.document_original_name,
        "replaced_at": datetime.now(UTC).isoformat(),
    }


def renew_policy(policy: Policy, values: dict[str, Any]) -> None:
    """Put a new term on the client's existing policy row.

    One row per policy number is the rule on both sides (the unique index here,
    DUPLICATE_POLICY in the CRM), and claims, assets and requests point at the
    row. So the row moves on to the new term and the old one, with its dates and
    document, goes to the front of ``details.previous_terms``.
    """
    history = [_term_record(policy), *coverage.previous_terms(policy.details)]
    for key, value in values.items():
        setattr(policy, key, value)
    policy.details = {**values["details"], "previous_terms": history}


async def _is_document_of(session: AsyncSession, policy: Policy, sha256: str | None) -> bool:
    """True when this file is already on the policy, for this or an earlier term."""
    ids = {str(policy.document_file_id)} | {
        str(term.get("document_file_id")) for term in coverage.previous_terms(policy.details)
    }
    files = await session.execute(
        select(StoredFile).where(
            StoredFile.owner_user_id == policy.user_id,
            StoredFile.sha256 == sha256,
            StoredFile.purpose == "policy",
        )
    )
    return any(str(stored.id) in ids for stored in files.scalars().all())


@dataclass
class UploadOutcome:
    policy: Policy
    extraction_used: bool
    duplicate: bool
    message: str
    # Set when the upload was the next term of a policy already on file: the
    # day the term it replaced ends.
    renewed_from: date | None = None


async def upload_policy(
    session: AsyncSession,
    settings: Settings,
    user_id: str,
    *,
    manual: dict[str, Any],
    document: bytes | None,
    detected: DetectedFile | None,
    original_name: str | None,
    reviewed: dict[str, Any] | None = None,
) -> UploadOutcome:
    """Extract (if a document is present), merge, validate and persist.

    Storage and the DB row are kept consistent: if persistence fails after the
    document is written, the stored file is removed (compensation). Duplicate
    resubmissions return the existing record instead of creating another; the
    next term of a policy on file renews that record (see ``renew_policy``).

    A manually uploaded document is explicitly NOT treated as insurer proof: the
    record is saved as ``verification_status = self_reported``.
    """
    extracted: dict[str, Any] = extraction.empty_result()
    extraction_used = False

    if reviewed:
        # The client already ran /extract and reviewed the result in the UI;
        # reuse it instead of paying for a second AI read of the same file.
        extracted = {**extracted, **_reviewed_extraction(reviewed)}
        extraction_used = extraction.has_values(extracted)
    elif (
        document is not None
        and detected is not None
        and extraction.is_configured(settings)
    ):
        try:
            extracted = await extraction.extract_policy(
                settings, data=document, detected=detected
            )
            extraction_used = extraction.has_values(extracted)
        except extraction.ExtractionError as exc:
            # Honest degradation: proceed with the user's fields only.
            logger.info("Upload extraction skipped: %s", type(exc).__name__)

    # Merge with user precedence.
    merged = {
        field: _merge_field(manual.get(field), extracted.get(field))
        for field in extraction.EXTRACTION_FIELDS
    }

    policy_number = _clean_str(merged.get("policy_number"), 100)
    coverage_amount = _to_decimal(merged.get("coverage_amount"))
    premium_amount = _to_decimal(merged.get("premium_amount"))
    start_date = _to_date(merged.get("start_date"))
    end_date = _to_date(merged.get("end_date"))

    # Validate required fields and date sanity before any write.
    policy_type = _clean_str(merged.get("policy_type"), 50)
    insurer_name = _clean_str(merged.get("insurer_name"), 200)
    if not policy_type:
        raise ApiError("Policy type is required", status_code=422)
    if not insurer_name:
        raise ApiError("Insurer name is required", status_code=422)
    if start_date and end_date and end_date < start_date:
        raise ApiError("End date cannot be before start date", status_code=422)

    # Store the document first so we can compute its sha256 for dedup.
    stored_file: StoredFile | None = None
    storage_key: str | None = None
    sha256: str | None = None
    if document is not None:
        try:
            storage_key, sha256, size = storage.save_bytes(
                settings, purpose="policy", original_name=original_name, data=document
            )
        except storage.StorageError as exc:
            logger.error("Policy document could not be stored: %s", exc)
            raise ApiError(
                "We couldn't save your document right now. Please try again shortly.",
                status_code=503,
            ) from exc

    try:
        duplicate = await _find_duplicate(
            session, user_id, sha256=sha256, policy_number=policy_number
        )
        renews = (
            document is not None
            and duplicate is not None
            and _is_renewal(
                duplicate,
                policy_number=policy_number,
                insurer_name=insurer_name,
                start_date=start_date,
                end_date=end_date,
            )
            # The very same file is never a new term, whatever dates came with it.
            and not await _is_document_of(session, duplicate, sha256)
        )
        if duplicate is not None and not renews:
            # Idempotent: don't create a second record; drop the just-written file.
            if storage_key is not None:
                storage.delete_quietly(settings, storage_key)
            return UploadOutcome(
                policy=duplicate,
                extraction_used=extraction_used,
                duplicate=True,
                message="This policy document was already uploaded.",
            )

        if document is not None and storage_key is not None:
            stored_file = StoredFile(
                owner_user_id=user_id,
                purpose="policy",
                storage_key=storage_key,
                original_name=original_name,
                content_type=detected.content_type if detected else None,
                size_bytes=size,
                sha256=sha256,
            )
            session.add(stored_file)
            await session.flush()

        values: dict[str, Any] = {
            "policy_number": policy_number,
            "policy_type": policy_type,
            "insurer_name": insurer_name,
            "coverage_amount": coverage_amount,
            "premium_amount": premium_amount,
            "premium_frequency": _clean_str(merged.get("premium_frequency"), 20),
            "start_date": start_date,
            "end_date": end_date,
            "status": "active",
            "nominee_name": _clean_str(merged.get("nominee_name"), 200),
            "nominee_relationship": _clean_str(merged.get("nominee_relationship"), 50),
            "verification_status": "self_reported",
            "benefits": extracted.get("benefits") or [],
            "exclusions": extracted.get("exclusions") or [],
            "details": coverage.normalize_details(extracted.get("details")),
            "document_original_name": original_name,
            "document_file_id": stored_file.id if stored_file is not None else None,
        }
        renewed_from: date | None = None
        if duplicate is not None:
            renewed_from = duplicate.end_date
            renew_policy(duplicate, values)
            policy = duplicate
        else:
            policy = Policy(user_id=user_id, policy_source="uploaded", **values)
            session.add(policy)
        try:
            await session.flush()
        except IntegrityError as exc:
            # A constraint the duplicate check above didn't foresee: answer with
            # a message the client can act on instead of a server error.
            logger.warning("Policy upload conflict: %s", type(exc.orig).__name__)
            raise ApiError(
                "This policy is already on your account. Check My Policies.",
                status_code=409,
            ) from exc
    except Exception:
        # Compensation: the request will roll back the transaction, but the
        # written file lives outside it — remove it so storage doesn't leak.
        if storage_key is not None:
            storage.delete_quietly(settings, storage_key)
        raise

    return UploadOutcome(
        policy=policy,
        extraction_used=extraction_used,
        duplicate=False,
        message="Policy renewed" if renewed_from else "Policy saved",
        renewed_from=renewed_from,
    )


# --- Track / confirm / status ----------------------------------------------


async def track_policy(
    session: AsyncSession, user_id: str, body: TrackPolicyRequest
) -> Policy:
    """Create a local tracking record for a platform-originated proposal."""
    existing = await session.execute(
        select(Policy).where(
            Policy.user_id == user_id, Policy.proposal_id == body.proposal_id
        )
    )
    found = existing.scalar_one_or_none()
    if found is not None:
        return found  # idempotent on proposal_id per user

    policy = Policy(
        user_id=user_id,
        proposal_id=body.proposal_id,
        product_enum=body.product_enum,
        policy_type=body.policy_type,
        insurer_name=body.insurer_name,
        premium_amount=_to_decimal(body.premium_amount),
        nominee_name=body.nominee_name,
        nominee_relationship=body.nominee_relationship,
        policy_source="platform",
        status="pending",
        verification_status="self_reported",
    )
    session.add(policy)
    await session.flush()
    return policy


async def confirm_policy(
    session: AsyncSession, user_id: str, body: ConfirmPolicyRequest
) -> Policy:
    """Confirm user-reviewed details for a tracked policy (ownership enforced).

    This marks the policy ``user_confirmed`` — a record that the USER reviewed
    the fields. It never sets ``insurer_verified`` and never invents a status;
    ``status`` only changes to a value the caller explicitly supplies.
    """
    result = await session.execute(
        select(Policy).where(
            Policy.user_id == user_id, Policy.proposal_id == body.proposal_id
        )
    )
    policy = result.scalar_one_or_none()
    if policy is None:
        raise ApiError("No tracked policy found for that proposal", status_code=404)

    if body.policy_number is not None:
        policy.policy_number = body.policy_number
    if body.status is not None:
        policy.status = body.status
    # Confirmation is a user action, not an insurer attestation.
    if policy.verification_status == "self_reported":
        policy.verification_status = "user_confirmed"
    await session.flush()
    return policy


async def sync_policy_status(
    session: AsyncSession, user_id: str, body: PolicyStatusRequest
) -> None:
    """Live insurer status sync.

    Qura has no configured insurer integration, so synchronising a policy's
    status from an authoritative upstream source is not possible here. We refuse
    honestly rather than inventing a status or faking success. Local status is
    still readable via GET /policies and GET /policies/{id}.
    """
    # Verify ownership so this cannot be used to probe other users' proposals.
    result = await session.execute(
        select(Policy).where(
            Policy.user_id == user_id, Policy.proposal_id == body.proposal_id
        )
    )
    if result.scalar_one_or_none() is None:
        raise ApiError("No tracked policy found for that proposal", status_code=404)
    raise ApiError(
        "Live insurer status sync is not available in this deployment.",
        status_code=501,
    )


# --- Download --------------------------------------------------------------


@dataclass
class PolicyDocument:
    """A policy's stored document, resolved and ownership-verified."""

    path: Any  # pathlib.Path, or None when ``data`` holds the bytes
    filename: str
    content_type: str
    size_bytes: int
    # Set instead of ``path`` for documents an advisor uploaded in the CRM.
    data: bytes | None = None


async def get_policy_document(
    session: AsyncSession, settings: Settings, user_id: str, policy_id: str
) -> PolicyDocument:
    """Resolve the owned policy's document for secure streaming.

    Enforces ownership (404 for not-owned/not-found), requires a linked stored
    file (404 when none), and resolves the private path with a traversal guard.
    The returned path is always inside the configured storage root.
    """
    policy = await get_policy(session, user_id, policy_id)
    if policy.document_file_id is None:
        raise ApiError("No document is available for this policy", status_code=404)

    result = await session.execute(
        select(StoredFile).where(
            StoredFile.id == policy.document_file_id,
            StoredFile.owner_user_id == user_id,
        )
    )
    stored = result.scalar_one_or_none()
    if stored is None:
        raise ApiError("No document is available for this policy", status_code=404)

    if stored.storage_key.startswith(CRM_STORAGE_PREFIX):
        data, content_type = await crm_client.fetch_document(
            settings, stored.storage_key[len(CRM_STORAGE_PREFIX) :]
        )
        return PolicyDocument(
            path=None,
            filename=stored.original_name or f"policy-{policy_id}.pdf",
            content_type=stored.content_type or content_type or "application/pdf",
            size_bytes=len(data),
            data=data,
        )

    try:
        path = storage.resolve_path(settings, stored.storage_key)
    except storage.StorageError as exc:
        # A traversal/escape should never happen for keys we generated; treat
        # it as missing rather than exposing any detail.
        raise ApiError(
            "No document is available for this policy", status_code=404
        ) from exc
    if not path.is_file():
        raise ApiError("No document is available for this policy", status_code=404)

    filename = stored.original_name or f"policy-{policy_id}{path.suffix}"
    return PolicyDocument(
        path=path,
        filename=filename,
        content_type=stored.content_type or "application/octet-stream",
        size_bytes=stored.size_bytes or path.stat().st_size,
    )


# --- Requests to the advisor -------------------------------------------------

_REQUEST_SUBJECTS = {
    "renewal": "Renewal quote",
    "callback": "Call me back",
    "policy_query": "Question about my policy",
    "claim_help": "Help with a claim",
}


async def create_policy_request(
    session: AsyncSession, user_id: str, policy_id: str, body: PolicyRequest
) -> SupportTicket:
    """Open a request about one owned policy; the CRM turns it into an advisor task."""
    policy = await get_policy(session, user_id, policy_id)
    open_same = await session.execute(
        select(SupportTicket).where(
            SupportTicket.user_id == user_id,
            SupportTicket.policy_id == policy.id,
            SupportTicket.category == body.type,
            SupportTicket.status.in_(("open", "in_progress")),
        )
    )
    existing = open_same.scalars().first()
    if existing is not None:
        if body.message:
            session.add(
                TicketMessage(ticket_id=existing.id, sender_id=user_id, message=body.message)
            )
            await session.flush()
        return existing  # one open request per policy and type

    label = " ".join(
        part for part in (policy.insurer_name, policy.policy_number) if part
    )
    ticket = SupportTicket(
        user_id=user_id,
        policy_id=policy.id,
        subject=f"{_REQUEST_SUBJECTS[body.type]}: {label or 'my policy'}"[:200],
        category=body.type,
        priority="high" if body.type in ("renewal", "claim_help") else "medium",
        status="open",
    )
    session.add(ticket)
    await session.flush()
    if body.message:
        session.add(TicketMessage(ticket_id=ticket.id, sender_id=user_id, message=body.message))
        await session.flush()
    return ticket
