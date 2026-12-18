from datetime import UTC, datetime, timedelta

from backend.app import fast_dumping_agent_api as api


def test_stalled_claim_lanes_are_reported_per_workspace(monkeypatch):
    monkeypatch.setattr(api, "_HEARTBEATS", {})
    started = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    threshold = timedelta(minutes=5)
    now = started
    monkeypatch.setattr(api, "_now", lambda: now)

    def touch(shop, role, lane="all", concurrency=2):
        actor = f"{shop}-heartbeat" if role == "heartbeat" else f"{shop}-{lane}"
        api._touch_agent(api.FastAgentIdentity(
            agent_id=actor, workspace_id=shop, merchant_uid=str(shop),
            concurrency=concurrency, queue_lane=lane,
        ), role=role)

    for interval in range(11):
        now = started + timedelta(seconds=30 * interval)
        for shop in (1, 3):
            touch(shop, "heartbeat")
        touch(1, "worker", "scan")
        touch(1, "worker", "offer")
        touch(3, "worker", "scan")
        touch(3, "photo", "scan")
        touch(4, "photo", "scan")

        expected = {3: ("offer",)} if interval == 10 else {}
        assert api.stalled_agent_workers(checked_at=now, threshold=threshold) == expected

    touch(3, "worker", "offer")
    assert api.stalled_agent_workers(checked_at=now, threshold=threshold) == {}

    now += timedelta(minutes=8)
    assert api.stalled_agent_workers(checked_at=now, threshold=threshold) == {}
    touch(3, "heartbeat")
    assert api.stalled_agent_workers(checked_at=now, threshold=threshold) == {}


def test_single_worker_receives_alert_if_only_heartbeat_remains(monkeypatch):
    monkeypatch.setattr(api, "_HEARTBEATS", {})
    now = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    monkeypatch.setattr(api, "_now", lambda: now)
    payload = api.FastAgentIdentity(agent_id="heartbeat", workspace_id=3, merchant_uid="123")
    for _ in range(11):
        api._touch_agent(payload)
        now += timedelta(seconds=30)
    assert api.stalled_agent_workers(checked_at=now, threshold=timedelta(minutes=5)) == {3: ("all",)}
