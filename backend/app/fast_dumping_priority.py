"""Plan periodic Fast scans from accounting demand, within one store's budget."""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import ceil

from sqlalchemy import and_, case, distinct, func, or_, select, update
from sqlalchemy.orm import Session

from .fast_dumping_models import FastDumpingPolicy, FastDumpingState
from .models import MarketplaceOrder, MarketplaceOrderLine, MarketplaceOrderStatus, Product
from .workspace_models import Workspace

REFRESH_INTERVAL = timedelta(minutes=30)
SCAN_CLAIM_SPACING = timedelta(seconds=20)
# Below the claim ceiling to absorb the Windows agent's idle polling and retries.
PERIODIC_BUDGET_PER_MINUTE = 2.4
PRIORITY_ORDER = {"A": 0, "B": 1, "C": 2}
SalesByProduct = dict[int, tuple[int, int, int, Decimal]]


def _sales_by_product(db: Session, workspace_id: int, product_ids: list[int], now: datetime) -> SalesByProduct:
    orders, lines = MarketplaceOrder, MarketplaceOrderLine
    issued = orders.status == MarketplaceOrderStatus.DELIVERED.value
    issued_month = and_(issued, orders.delivered_at.between(now - timedelta(days=28), now))
    issued_week = and_(issued, orders.delivered_at.between(now - timedelta(days=7), now))
    recent = and_(
        orders.ordered_at.between(now - timedelta(hours=48), now),
        orders.status.notin_((MarketplaceOrderStatus.CANCELLED.value,
                              MarketplaceOrderStatus.CANCELLING.value,
                              MarketplaceOrderStatus.RETURNED.value)),
    )
    rows = db.execute(
        select(
            lines.product_id,
            func.count(distinct(orders.id)).filter(issued_week),
            func.count(distinct(orders.id)).filter(recent),
            func.count(distinct(orders.id)).filter(issued_month),
            func.coalesce(func.sum(lines.line_total).filter(issued_month), 0),
        )
        .join(orders, orders.id == lines.marketplace_order_id)
        .where(lines.workspace_id == workspace_id, orders.workspace_id == workspace_id,
               lines.product_id.in_(product_ids), or_(issued_month, recent))
        .group_by(lines.product_id)
    )
    return {product_id: (week, recent, month, turnover)
            for product_id, week, recent, month, turnover in rows}


def priority_intervals(
    periodic_ids: set[int], in_stock_ids: set[int], sales: SalesByProduct,
) -> dict[int, tuple[str, int]]:
    ranked = sorted(
        (product_id for product_id in in_stock_ids & periodic_ids
         if any(sales.get(product_id, ()))),
        key=lambda product_id: (*(-value for value in sales[product_id]), product_id),
    )
    first, second = ranked[:6], ranked[6:24]
    a_seconds, b_seconds = 600, 1800
    available = PERIODIC_BUDGET_PER_MINUTE - 60 * len(first) / a_seconds - 60 * len(second) / b_seconds
    rest = periodic_ids - set(first) - set(second)
    # Round up to the next five minutes so growth never spends the urgent reserve.
    c_seconds = max(7200, 300 * ceil(len(rest) * 60 / (available * 300)))
    return {**dict.fromkeys(first, ("A", a_seconds)), **dict.fromkeys(second, ("B", b_seconds)),
            **dict.fromkeys(rest, ("C", c_seconds))}


def refresh_scan_priorities(db: Session, workspace_id: int, now: datetime) -> None:
    refreshed = db.scalar(select(Workspace.fast_scan_priority_refreshed_at).where(Workspace.id == workspace_id))
    if refreshed is not None and now - refreshed < REFRESH_INTERVAL:
        return
    rows = db.execute(
        select(FastDumpingState.id, Product.id, Product.sale_enabled, Product.sale_state_overridden,
               FastDumpingPolicy.enabled, FastDumpingState.automatic_writes_paused,
               FastDumpingState.inventory_on_hand, FastDumpingState.scan_priority,
               FastDumpingState.priority_scan_interval_seconds)
        .join(FastDumpingPolicy, FastDumpingPolicy.id == FastDumpingState.policy_id)
        .join(Product, Product.id == FastDumpingState.product_id)
        .where(FastDumpingState.workspace_id == workspace_id,
               FastDumpingPolicy.workspace_id == workspace_id, Product.workspace_id == workspace_id)
    ).all()
    periodic = set()
    in_stock = set()
    for _, product_id, sale_enabled, overridden, enabled, paused, stock, _, _ in rows:
        if enabled and not paused and (sale_enabled or not overridden):
            periodic.add(product_id)
            if sale_enabled and stock > 0:
                in_stock.add(product_id)
    # New or paused products remain on the normal inventory/recovery path.
    sales = _sales_by_product(db, workspace_id, sorted(in_stock), now) if in_stock else {}
    plan = priority_intervals(periodic, in_stock, sales)
    assignments = {state_id: plan.get(product_id, (None, None))
                   for state_id, product_id, *_, priority, interval in rows
                   if plan.get(product_id, (None, None)) != (priority, interval)}
    if assignments:
        state = FastDumpingState
        locked = db.execute(
            select(state.id, state.priority_scan_interval_seconds, state.active_job_id,
                   state.last_scanned_at, state.next_scan_at)
            .where(state.workspace_id == workspace_id, state.id.in_(assignments))
            .order_by(state.id)
            .with_for_update()
        ).all()
        state_ids_by_priority = defaultdict(list)
        promotions = {}
        for state_id, old_interval, job_id, last_scan, scheduled in locked:
            priority, interval = assignments[state_id]
            state_ids_by_priority[priority, interval].append(state_id)
            # Only bring a promoted periodic scan forward. Retry/verify deadlines
            # and jobs already in flight retain their own recovery schedule.
            if not (interval and old_interval and interval < old_interval
                    and job_id is None and last_scan and scheduled):
                continue
            if last_scan.tzinfo is None:
                last_scan = last_scan.replace(tzinfo=UTC)
            if scheduled.tzinfo is None:
                scheduled = scheduled.replace(tzinfo=UTC)
            if scheduled == last_scan + timedelta(seconds=old_interval):
                promotions[state_id] = last_scan + timedelta(seconds=interval)
        # Bound the time rows are locked on a remote DB even when the C interval
        # changes for the whole catalog. This is at most four grouped updates.
        for (priority, interval), state_ids in state_ids_by_priority.items():
            db.execute(update(state)
                       .where(state.workspace_id == workspace_id, state.id.in_(state_ids))
                       .values(scan_priority=priority, priority_scan_interval_seconds=interval)
                       .execution_options(synchronize_session=False))
        if promotions:
            db.execute(update(state)
                       .where(state.workspace_id == workspace_id, state.id.in_(promotions))
                       .values(next_scan_at=case(promotions, value=state.id))
                       .execution_options(synchronize_session=False))
    db.execute(update(Workspace).where(Workspace.id == workspace_id)
               .values(fast_scan_priority_refreshed_at=now))


def reserve_scan_claim(db: Session, workspace_id: int, previous: datetime | None, now: datetime) -> bool:
    """Persist the permit in the same transaction as its scan lease."""
    if previous is not None and previous > now:
        return False
    return bool(db.execute(
        update(Workspace)
        .where(Workspace.id == workspace_id,
               or_(Workspace.fast_next_scan_claim_at.is_(None), Workspace.fast_next_scan_claim_at <= now))
        .values(fast_next_scan_claim_at=now + SCAN_CLAIM_SPACING)
        .returning(Workspace.id)
    ).scalar_one_or_none())
