from datetime import UTC, datetime

from sqlalchemy import event

from backend.app import legacy_workspace_scope  # noqa: F401
from backend.app.browser_agent_models import BrowserAgentJob
from backend.app.models import Product
from backend.app.monitoring import MonitorAttempt, MonitorTarget, SourceHealth
from backend.app.monitoring_center_api import get_monitoring_summary
from backend.app.suppliers import ProductBinding, Supplier, SupplierProduct
from backend.app.workspace_context import workspace_context


def test_monitoring_summary_keeps_live_counts_without_scanning_history(db_session):
    now = datetime.now(UTC)
    url = "https://www.ozon.kz/product/test-123/"
    for workspace_id in (1, 3):
        with workspace_context(workspace_id):
            product = Product(
                kaspi_product_id=str(workspace_id),
                merchant_sku=f"test-{workspace_id}",
                name="Test product",
            )
            supplier = Supplier(code="ozon", name="Ozon")
            db_session.add_all([product, supplier])
            db_session.flush()
            supplier_product = SupplierProduct(
                supplier_id=supplier.id,
                external_id="123",
                title="Test product",
                url=url,
            )
            db_session.add(supplier_product)
            db_session.flush()
            binding = ProductBinding(product_id=product.id, supplier_product_id=supplier_product.id)
            db_session.add(binding)
            db_session.flush()
            target = MonitorTarget(
                product_binding_id=binding.id,
                status="active" if workspace_id == 1 else "disabled",
                next_check_at=now,
                consecutive_failures=workspace_id,
            )
            db_session.add(target)
            db_session.flush()
            db_session.add(SourceHealth(
                supplier_id=supplier.id,
                access_strategy="direct_http",
                status="healthy" if workspace_id == 1 else "degraded",
            ))
            for job_status in ("queued", "leased", "failed") if workspace_id == 1 else ("leased",):
                db_session.add(BrowserAgentJob(
                    monitor_target_id=target.id,
                    supplier_product_id=supplier_product.id,
                    status=job_status,
                    url=url,
                ))
            if workspace_id == 1:
                for error_code in (None, "adapter_parse_error"):
                    db_session.add(MonitorAttempt(
                        monitor_target_id=target.id,
                        lease_token=f"lease-{error_code}",
                        outcome="success" if error_code is None else "parse_error",
                        adapter_code="ozon",
                        access_strategy="direct_http",
                        started_at=now,
                        error_code=error_code,
                    ))
            db_session.commit()

    statements = []

    def record_query(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    with workspace_context(1):
        summary = get_monitoring_summary(db_session)
        assert (summary.jobs_failed, summary.attempts_total, summary.attempts_failed) == (1, 2, 1)

        event.listen(db_session.bind, "before_cursor_execute", record_query)
        try:
            overview = get_monitoring_summary(db_session, include_history=False)
        finally:
            event.remove(db_session.bind, "before_cursor_execute", record_query)

    assert overview.model_dump(exclude_none=True) == {
        "targets_total": 1,
        "targets_active": 1,
        "targets_with_failures": 1,
        "jobs_queued": 1,
        "jobs_leased": 1,
        "unhealthy_sources": 0,
    }
    assert len(statements) == 1
    assert "monitor_attempts" not in statements[0].lower()

    with workspace_context(3):
        other = get_monitoring_summary(db_session, include_history=False)
    assert (other.targets_total, other.targets_active, other.jobs_queued, other.jobs_leased) == (1, 0, 0, 1)
    assert other.unhealthy_sources == 1
