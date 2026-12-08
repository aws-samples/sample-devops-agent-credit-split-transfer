"""Pure allocation types and helpers for the Ops Agent credit split.

No AWS or network imports, so tests can import this module directly.
Money is ``decimal.Decimal`` at the edges and integer cents inside the
allocation code.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, localcontext

PORTION_LIMIT = 99
MIN_PORTION = Decimal("100.00")

_CENT = Decimal("0.01")
_MICRO = Decimal("0.000001")
_MAX_DECIMALS = 6

logger = logging.getLogger(__name__)


class InvalidBalanceError(ValueError):
    """The balance cannot be represented in split-credit amounts."""


@dataclass(frozen=True)
class Portion:
    account_id: str
    amount: Decimal  # up to 6 decimal places (sub-cent residue, Requirement 4.10)
    is_remainder: bool = False  # True for the Credit_Owner's Remainder portion


@dataclass(frozen=True)
class SkippedAccount:
    account_id: str
    usage_cost: Decimal
    reason: str


@dataclass(frozen=True)
class AboveProjected:
    account_id: str
    portion: Decimal
    projected_usage: Decimal
    amount_above: Decimal
    fold_in: Decimal


@dataclass(frozen=True)
class AllocationPlan:
    kind: str  # "split" | "transfer" | "none"
    portions: tuple[Portion, ...] = ()  # for "split", ranking order, Remainder last
    transfer_to: str | None = None  # for "transfer"
    reason: str | None = None  # for "none" and the small-credit transfer
    skipped: tuple[SkippedAccount, ...] = ()
    remainder_kept: Decimal = Decimal("0.00")
    covered_usage_share: Decimal = Decimal("0")  # selected Usage_Cost / ranked Usage_Cost
    above_projected: tuple[AboveProjected, ...] = ()


def decimal_places(amount: Decimal) -> int:
    """Number of digits after the decimal point (0 for integers or exponents > 0)."""
    exponent = amount.as_tuple().exponent
    if not isinstance(exponent, int):
        raise ValueError("amount must be finite")
    return max(0, -exponent)


def to_cents(amount: Decimal) -> int:
    """Floor a non-negative amount to whole cents, as an integer."""
    with localcontext() as ctx:
        ctx.prec = 60
        return int(amount.quantize(_CENT, rounding=ROUND_DOWN) * 100)


def from_cents(cents: int) -> Decimal:
    """Convert integer cents to a Decimal with 2 decimal places."""
    return (Decimal(cents) / 100).quantize(_CENT)


def projected_usage(cost: Decimal, delta: Decimal) -> Decimal:
    """Projected_Usage: cost * (100 + delta) / 100, rounded down to 2 decimals."""
    with localcontext() as ctx:
        ctx.prec = 60
        return (cost * (Decimal(100) + delta) / Decimal(100)).quantize(
            _CENT, rounding=ROUND_DOWN
        )


def format_amount(amount: Decimal) -> str:
    """Plain decimal string with 2 to 6 decimals and no exponent.

    Matches the Billing API pattern ``[0-9]{1,25}(\\.[0-9]{1,6})?``.
    """
    with localcontext() as ctx:
        ctx.prec = 60
        value = amount.quantize(_MICRO, rounding=ROUND_HALF_UP)
        text = format(value, "f")
    whole, _, frac = text.partition(".")
    frac = frac.rstrip("0").ljust(2, "0")
    return f"{whole}.{frac}"


def format_percent(amount: Decimal, balance: Decimal) -> str:
    """amount / balance * 100 with 2 decimals, round half up, no '%' sign."""
    with localcontext() as ctx:
        ctx.prec = 60
        pct = (amount / balance * 100).quantize(_CENT, rounding=ROUND_HALF_UP)
        return format(pct, "f")


_REASON_CAP = "account cap"
_REASON_BALANCE = "insufficient balance for the minimum portion"
_REASON_SHARE = "share below minimum portion"
_REASON_SMALL = "balance below twice the minimum portion"
_REASON_NO_ACCOUNT = "no ranked account"


def compute_allocation(
    balance: Decimal,
    owner_id: str,
    usage: dict[str, Decimal],
    usage_delta: Decimal,
    portion_limit: int,
    max_accounts: int,
    min_portion: Decimal,
) -> AllocationPlan:
    """Compute the Allocation_Plan for one credit (Requirement 4).

    Pure: no AWS calls and no I/O. Every amount is integer cents internally.
    Portions are returned in ranking order, with the owner's Remainder last.
    """
    if decimal_places(balance) > _MAX_DECIMALS:
        raise InvalidBalanceError(
            "balance has more than 6 decimal places and cannot be represented "
            "in split-credit amounts"
        )

    bal = to_cents(balance)  # B, whole cents
    residue = balance - from_cents(bal)  # 0 <= residue < 0.01
    minimum = to_cents(min_portion)  # M

    # Criterion 1: ranking.
    cost: dict[str, int] = {}
    for account, value in usage.items():
        cents = to_cents(value)
        if cents > 0 and account != owner_id:
            cost[account] = cents
    ranked = sorted(cost, key=lambda a: (-cost[a], a))
    rank_index = {a: i for i, a in enumerate(ranked)}

    logger.debug(
        "ranking: %d ranked accounts, total usage %s, owner had usage=%s",
        len(ranked), from_cents(sum(cost.values())), owner_id in usage,
    )

    # Criterion 2: no ranked account.
    if not ranked:
        logger.info("allocation: no ranked account, no change")
        return AllocationPlan(kind="none", reason=_REASON_NO_ACCOUNT)

    total_ranked_cost = sum(cost.values())

    def covered(accounts: list[str]) -> Decimal:
        return Decimal(sum(cost[a] for a in accounts)) / Decimal(total_ranked_cost)

    def skipped_for(selected: list[str], reasons: dict[str, str]) -> tuple[SkippedAccount, ...]:
        chosen = set(selected)
        return tuple(
            SkippedAccount(a, from_cents(cost[a]), reasons[a])
            for a in ranked
            if a not in chosen
        )

    # Criterion 3: small credit goes whole to the top account.
    if bal < 2 * minimum:
        top = ranked[0]
        logger.info("allocation: balance %s below twice the minimum portion, whole transfer to %s", balance, top)
        reasons = {a: _REASON_BALANCE for a in ranked[1:]}
        return AllocationPlan(
            kind="transfer",
            transfer_to=top,
            reason=_REASON_SMALL,
            skipped=skipped_for([top], reasons),
            covered_usage_share=covered([top]),
        )

    # Criterion 4: how many accounts.
    funded = bal // minimum  # F
    cap = min(max_accounts, portion_limit)
    k = min(cap, funded)
    selected = ranked[:k]
    reasons: dict[str, str] = {}
    for i, a in enumerate(ranked[k:], start=k):
        reasons[a] = _REASON_CAP if i >= cap else _REASON_BALANCE

    proj = {a: to_cents(projected_usage(from_cents(cost[a]), usage_delta)) for a in ranked}

    def proj_sum() -> int:
        return sum(proj[a] for a in selected)

    mode = "surplus" if bal >= proj_sum() else "shortage"
    logger.info(
        "allocation: balance %s, %d ranked, %d selected (funded %d, cap %d), projected %s, %s case",
        from_cents(bal), len(ranked), len(selected), funded, cap, from_cents(proj_sum()), mode,
    )
    target: dict[str, int] = {}
    limit: dict[str, int] = {}
    remainder = 0

    # Criterion 6: shortage case.
    if mode == "shortage":
        while True:
            total_cost = sum(cost[a] for a in selected)
            if all(bal * cost[a] >= minimum * total_cost for a in selected):
                break
            dropped = selected.pop()
            reasons[dropped] = _REASON_SHARE
            logger.info("allocation: dropped %s (%s)", dropped, _REASON_SHARE)
            if bal >= proj_sum():  # 6(c)
                mode = "surplus"
                logger.info("allocation: switched to surplus case after drops")
                break
        if mode == "shortage":
            total_cost = sum(cost[a] for a in selected)
            for a in selected:
                target[a] = (bal * cost[a]) // total_cost
                limit[a] = proj[a]
            remainder = 0

    # Criterion 5: surplus case (also reached through 6(c)).
    if mode == "surplus":
        for a in selected:
            limit[a] = max(proj[a], minimum)
            target[a] = limit[a]
        while sum(target[a] for a in selected) > bal:
            dropped = selected.pop()
            reasons[dropped] = _REASON_BALANCE
            logger.info("allocation: dropped %s (%s)", dropped, _REASON_BALANCE)
            del target[dropped]
            del limit[dropped]
        remainder = bal - sum(target[a] for a in selected)

    # Criterion 7: cents left over, only when the Remainder is 0.
    if remainder == 0:
        left = bal - sum(target[a] for a in selected)
        while left > 0:
            gave = False
            for a in selected:
                if left > 0 and target[a] + 1 <= limit[a]:
                    target[a] += 1
                    left -= 1
                    gave = True
            if not gave:
                logger.info("allocation: %s left over after the cent pass added to %s", from_cents(left), selected[0])
                target[selected[0]] += left  # fallback
                left = 0

    # Criteria 8 and 9: Remainder.
    fold_in = {a: 0 for a in selected}
    owner_portion = 0
    if remainder > 0:
        if remainder < minimum or len(selected) == portion_limit:  # criterion 8
            logger.info("allocation: remainder %s folded into the account portions", from_cents(remainder))
            for a in selected:
                add = min(remainder, max(0, limit[a] - target[a]))
                target[a] += add
                fold_in[a] += add
                remainder -= add
            if remainder > 0:
                target[selected[0]] += remainder
                fold_in[selected[0]] += remainder
                remainder = 0
        else:  # criterion 9
            owner_portion = remainder
            logger.info("allocation: remainder %s kept by the credit owner", from_cents(remainder))

    skipped = skipped_for(selected, reasons)
    share = covered(selected)

    def above_projected(amounts: dict[str, Decimal]) -> tuple[AboveProjected, ...]:
        found = []
        for a in selected:
            p = from_cents(proj[a])
            if amounts[a] > p:
                found.append(
                    AboveProjected(a, amounts[a], p, amounts[a] - p, from_cents(fold_in[a]))
                )
        return tuple(found)

    top = selected[0]

    # Criterion 11: single account, no Remainder portion -> whole transfer.
    if len(selected) == 1 and owner_portion == 0:
        logger.info("allocation: one account left, whole transfer to %s", top)
        return AllocationPlan(
            kind="transfer",
            transfer_to=top,
            skipped=skipped,
            covered_usage_share=share,
            above_projected=above_projected({top: balance}),
        )

    # Criterion 10: sub-cent residue is the final step.
    amounts = {a: from_cents(target[a]) for a in selected}
    owner_amount = from_cents(owner_portion)
    if residue > 0:
        if owner_portion:
            owner_amount += residue
        else:
            amounts[top] += residue

    portions = [Portion(a, amounts[a]) for a in selected]
    if owner_portion:
        portions.append(Portion(owner_id, owner_amount, True))
    logger.info(
        "allocation: split into %d portions, %d accounts skipped, remainder kept %s",
        len(portions), len(skipped), owner_amount if owner_portion else Decimal("0.00"),
    )
    for p in portions:
        logger.debug("allocation: portion %s %s%s", p.account_id, p.amount, " (remainder)" if p.is_remainder else "")

    return AllocationPlan(
        kind="split",
        portions=tuple(portions),
        skipped=skipped,
        remainder_kept=owner_amount if owner_portion else Decimal("0.00"),
        covered_usage_share=share,
        above_projected=above_projected(amounts),
    )
