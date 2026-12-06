"""Hard spend cap for hosted inference.

Every hosted call reserves its worst-case cost first, under a lock, and is
refused when the committed total would pass the configured cap. Reservations
settle to actual token cost when the provider reports usage; otherwise the
worst case stays recorded, so the ledger never under-counts.
"""

import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from uuid import UUID, uuid4

from .db import database
from .settings import Settings

# Advisory lock key serialising every reservation against the shared cap.
SPEND_LOCK = 7350282
# Conservative characters-per-token for worst-case input estimates (English is ~4).
CHARS_PER_TOKEN = 3
MICRO = Decimal("0.000001")


class BudgetExhausted(RuntimeError):
    """The configured hosted-inference cap would be exceeded."""


@dataclass(frozen=True)
class Reservation:
    id: UUID
    reserved_usd: Decimal


def cost(settings: Settings, input_tokens: int, output_tokens: int, cache_write_tokens: int = 0, cache_read_tokens: int = 0) -> Decimal:
    input_price = Decimal(str(settings.input_price_per_mtok))
    billed_input = (
        Decimal(input_tokens) * input_price
        + Decimal(cache_write_tokens) * input_price * Decimal(str(settings.cache_write_price_multiplier))
        + Decimal(cache_read_tokens) * input_price * Decimal(str(settings.cache_read_price_multiplier))
    )
    raw = (billed_input + Decimal(output_tokens) * Decimal(str(settings.output_price_per_mtok))) / Decimal(1_000_000)
    return raw.quantize(MICRO, rounding=ROUND_CEILING)


def worst_case(settings: Settings, prompt_chars: int, calls: int, output_tokens: int | None = None) -> Decimal:
    """Upper bound: every allowed model call resends the whole prompt and fills its output allowance."""
    input_tokens = math.ceil(prompt_chars / CHARS_PER_TOKEN) + settings.inference_prompt_overhead_tokens
    per_call_output = settings.max_model_tokens if output_tokens is None else output_tokens
    # Price every input token as a cache write: the most expensive way it can be billed.
    return cost(settings, 0, per_call_output * calls, cache_write_tokens=input_tokens * calls)


def committed(connection) -> Decimal:
    row = connection.execute(
        "SELECT COALESCE(sum(CASE WHEN status='settled' THEN actual_usd ELSE reserved_usd END),0) AS total FROM inference_spend"
    ).fetchone()
    return Decimal(row["total"]) if row else Decimal(0)


def reserve(settings: Settings, *, purpose: str, model: str, profile: str, amount: Decimal, task_id: UUID | None = None) -> Reservation:
    cap = Decimal(str(settings.inference_budget_usd))
    with database() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (SPEND_LOCK,))
        if committed(connection) + amount > cap:
            raise BudgetExhausted("Hosted inference spend cap reached")
        reservation = Reservation(uuid4(), amount)
        connection.execute(
            "INSERT INTO inference_spend(id,task_id,purpose,profile,model,reserved_usd,status) VALUES(%s,%s,%s,%s,%s,%s,'reserved')",
            (reservation.id, task_id, purpose, profile, model, amount),
        )
    return reservation


def settle(settings: Settings, reservation: Reservation, usage: dict | None) -> Decimal:
    """Record actual cost when usage is reported; keep the reserved worst case when it is not."""
    actual = reservation.reserved_usd
    usage = usage or {}
    counts = {name: usage.get(name) for name in ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens", "reasoning_tokens")}
    known = counts["input_tokens"] is not None and counts["output_tokens"] is not None
    if known and all(value is None or (isinstance(value, int) and value >= 0) for value in counts.values()):
        actual = cost(
            settings,
            counts["input_tokens"] or 0,
            # Reasoning is billed as output; adding it may double count, which only over-states spend.
            (counts["output_tokens"] or 0) + (counts["reasoning_tokens"] or 0),
            counts["cache_write_tokens"] or 0,
            counts["cache_read_tokens"] or 0,
        )
        # Second opinion: the runtime's own estimate. Record whichever is higher.
        estimate = usage.get("estimated_cost_usd")
        if isinstance(estimate, (int, float)) and estimate > 0:
            actual = max(actual, Decimal(str(estimate)).quantize(MICRO, rounding=ROUND_CEILING))
    with database() as connection:
        connection.execute(
            "UPDATE inference_spend SET status='settled',actual_usd=%s,input_tokens=%s,output_tokens=%s,settled_at=now() WHERE id=%s AND status='reserved'",
            (
                actual,
                None if not known else (counts["input_tokens"] or 0) + (counts["cache_write_tokens"] or 0) + (counts["cache_read_tokens"] or 0),
                None if not known else (counts["output_tokens"] or 0) + (counts["reasoning_tokens"] or 0),
                reservation.id,
            ),
        )
    return actual


def summary(settings: Settings) -> dict[str, str]:
    with database() as connection:
        total = committed(connection)
    cap = Decimal(str(settings.inference_budget_usd))
    return {"committed_usd": str(total), "cap_usd": str(cap), "remaining_usd": str(max(cap - total, Decimal(0)))}
