"""阶段 3 验收测试（C1–C4）：时区/DST 推算、多进程防重与补跑、故障与事件去重、通知中心与撤权拦截。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from daily_agent.automation_executor import AutomationExecutor, ExecutionOutcome
from daily_agent.automation_models import (
    AutomationTemplate,
    CATCHUP_LATEST_ONLY,
    NOTIFY_CHANGE_ONLY,
    PLAN_STATUS_ENABLED,
    PLAN_STATUS_PAUSED,
    ScheduleRule,
    TRIGGER_DAILY,
    TRIGGER_EVENT,
    TRIGGER_MONTHLY,
    TRIGGER_WEEKLY,
)
from daily_agent.automation_routes import register_automation_routes
from daily_agent.automation_store import AutomationStore
from daily_agent.automation_time import (
    compute_next_trigger_utc,
    parse_natural_language_schedule,
    preview_next_triggers,
    resolve_local_datetime_to_utc,
)
from daily_agent.task_store import TaskStore


def test_c1_timezone_dst_cross_month_and_preview_matches_actual():
    """C1：固定时钟覆盖上海时区、跨月、夏令时跳时顺延与重复时段单次触发，预览与实际一致。"""
    # 1) 上海时区：2026-01-31 10:00 +08:00 跨月每月 31 日 -> 2月28日、3月31日、4月30日
    monthly_rule = ScheduleRule(kind=TRIGGER_MONTHLY, timezone="Asia/Shanghai", day_of_month=31, hour=10, minute=0)
    base = datetime(2026, 1, 31, 2, 0, tzinfo=timezone.utc)  # 刚好等于 2026-01-31 10:00 Asia/Shanghai
    previews = preview_next_triggers(monthly_rule, now_utc=base, count=3)
    assert [p["local"][:10] for p in previews] == ["2026-02-28", "2026-03-31", "2026-04-30"]
    # 逐步调用 compute_next_trigger_utc 必须与 preview 完全一致
    cursor = base
    for p in previews:
        nxt = compute_next_trigger_utc(monthly_rule, after_utc=cursor)
        assert nxt is not None and nxt.isoformat() == p["utc"]
        cursor = nxt

    # 2) 夏令时跳时（2026-03-08 America/New_York 02:00 跳至 03:00，02:30 不存在 -> 顺延到 03:00 EDT = 07:00 UTC）
    dst_rule = ScheduleRule(kind=TRIGGER_DAILY, timezone="America/New_York", hour=2, minute=30)
    before_spring = datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)  # 00:00 EST
    spring_utc = compute_next_trigger_utc(dst_rule, after_utc=before_spring)
    assert spring_utc is not None
    spring_ny = spring_utc.astimezone(ZoneInfo("America/New_York"))
    assert (spring_ny.year, spring_ny.month, spring_ny.day, spring_ny.hour, spring_ny.minute) == (2026, 3, 8, 3, 0)

    # 3) 夏令时回拨（2026-11-01 America/New_York 01:30 出现两次 -> 仅在 fold=0 触发一次，下一次应是 11-02）
    fall_rule = ScheduleRule(kind=TRIGGER_DAILY, timezone="America/New_York", hour=1, minute=30)
    before_fall = datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc)  # 00:00 EDT
    first_fall = compute_next_trigger_utc(fall_rule, after_utc=before_fall)
    assert first_fall is not None
    assert first_fall == datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)  # fold=0 (EDT, UTC-4)
    second_fall = compute_next_trigger_utc(fall_rule, after_utc=first_fall)
    assert second_fall is not None
    # 不能在 06:30 UTC (fold=1) 重复触发，必须直接跳到 11 月 2 日 01:30 EST (06:30 UTC 次日)
    assert second_fall.astimezone(ZoneInfo("America/New_York")).day == 2

    # 4) 自然语言解析“每周五 18 点汇总本周提交”输出时区与最近三次触发
    nl = parse_natural_language_schedule(
        "每周五 18 点汇总本周提交",
        timezone_name="Asia/Shanghai",
        now_utc=datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc),  # 周一
    )
    assert nl["rule"]["kind"] == TRIGGER_WEEKLY
    assert nl["rule"]["weekday"] == 4
    assert nl["rule"]["hour"] == 18
    assert len(nl["next_runs"]) == 3
    assert nl["next_runs"][0]["local"].startswith("2026-12-25T18:00:00+08:00")


def test_c2_concurrent_scan_dedupe_catchup_latest_only_manual_preserves_schedule_and_pause(tmp_path: Path):
    """C2：双进程并发扫描仅生成 1 个任务；停机错过 3 次仅补最近 1 次；手动执行不改下次计划；暂停后不触发。"""
    store_root = tmp_path / "automations"
    task_root = tmp_path / "tasks"
    store1 = AutomationStore(root=store_root)
    store2 = AutomationStore(root=store_root)

    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)  # 08:00 Asia/Shanghai
    plan = store1.create_plan(
        user_id="u1",
        name="每日巡检汇总",
        template=AutomationTemplate(template_id="check", name="巡检汇总", goal="汇总异常项"),
        rule=ScheduleRule(kind=TRIGGER_DAILY, timezone="Asia/Shanghai", hour=9, minute=0, catchup_policy=CATCHUP_LATEST_ONLY),
        status=PLAN_STATUS_ENABLED,
        now_utc=t0,
    )
    assert plan.next_run_at_utc == "2026-12-01T01:00:00+00:00"

    # 1) 双扫描器并发领取同一到期计划（12-01 09:05 上海 = 01:05 UTC）
    scan_t1 = datetime(2026, 12, 1, 1, 5, tzinfo=timezone.utc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(store1.claim_due_triggers, now_utc=scan_t1)
        f2 = pool.submit(store2.claim_due_triggers, now_utc=scan_t1)
        res_all = f1.result() + f2.result()
    assert len(res_all) == 1

    # 2) 手动执行一次（显式注入测试 runner），不改变原计划的 next_run_at_utc（仍应为 12-02 01:00 UTC）
    before_manual = store1.get_plan(plan.plan_id, user_id="u1").next_run_at_utc
    assert before_manual == "2026-12-02T01:00:00+00:00"
    exec_svc = AutomationExecutor(
        automation_store=store1,
        task_store=TaskStore(root=task_root),
        runner_callback=lambda pl, dlv, tid: ExecutionOutcome(
            status="completed",
            summary="显式测试执行器巡检完成",
            content_hash="manual-check-ok",
        ),
    )
    manual_res = exec_svc.trigger_manual(plan.plan_id, user_id="u1", now_utc=datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc))
    assert manual_res["status"] == "completed"
    after_manual = store1.get_plan(plan.plan_id, user_id="u1").next_run_at_utc
    assert after_manual == before_manual

    # 3) 模拟停机错过 12-02、12-03、12-04 共三次，恢复于 12-04 02:00 UTC -> 仅补跑最近一次（12-04 01:00 UTC）
    after_outage = datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc)
    caught = store1.claim_due_triggers(now_utc=after_outage)
    assert len(caught) == 1
    assert caught[0][1].trigger_source == "catchup"
    assert caught[0][1].scheduled_for_utc == "2026-12-04T01:00:00+00:00"
    assert store1.get_plan(plan.plan_id, user_id="u1").next_run_at_utc == "2026-12-05T01:00:00+00:00"

    # 4) 暂停后到 12-06 不再自动触发
    store1.set_plan_status(plan.plan_id, user_id="u1", status=PLAN_STATUS_PAUSED, now_utc=after_outage)
    assert store1.claim_due_triggers(now_utc=datetime(2026, 12, 6, 5, 0, tzinfo=timezone.utc)) == []


def test_c3_timeout_retry_permission_revoked_confirmation_and_duplicate_upload_event(tmp_path: Path):
    """C3：工具超时有限重试、权限撤销停止、等待确认挂起、重复上传事件单次处理。"""
    store = AutomationStore(root=tmp_path / "automations")
    tasks = TaskStore(root=tmp_path / "tasks")
    now = datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc)

    # 1) 工具短暂超时：第 1 次 timeout，第 2 次重试成功
    calls = {"n": 0}

    def flaky_runner(plan, delivery, task_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return ExecutionOutcome(status="timeout", error_message="上游接口超时")
        return ExecutionOutcome(status="completed", summary="重试后生成成功", artifact_id="art-retry-1", content_hash="h-retry")

    p_retry = store.create_plan(
        user_id="u1",
        name="超时重试测试",
        template=AutomationTemplate(template_id="t1", name="月报", goal="对比月报"),
        rule=ScheduleRule(kind=TRIGGER_DAILY, timezone="Asia/Shanghai", hour=9, minute=0),
        status=PLAN_STATUS_ENABLED,
        now_utc=now,
    )
    exec_retry = AutomationExecutor(automation_store=store, task_store=tasks, runner_callback=flaky_runner, max_transient_retries=1)
    r1 = exec_retry.trigger_manual(p_retry.plan_id, user_id="u1", now_utc=now)
    assert r1["status"] == "completed" and r1["attempts"] == 2

    # 2) 权限撤销：执行前实时复检拦截，不调用 runner
    runner_called = {"v": False}
    exec_denied = AutomationExecutor(
        automation_store=store,
        task_store=tasks,
        permission_checker=lambda uid, pl: (False, "项目读权限已被管理员撤销"),
        runner_callback=lambda *a: runner_called.update(v=True) or ExecutionOutcome(status="completed"),
    )
    r2 = exec_denied.trigger_manual(p_retry.plan_id, user_id="u1", now_utc=now)
    assert r2["status"] == "denied"
    assert runner_called["v"] is False
    assert "撤销" in r2["error_message"]

    # 3) 需要确认：挂起至 waiting_confirmation
    p_cfm = store.create_plan(
        user_id="u1",
        name="需确认外发任务",
        template=AutomationTemplate(template_id="t2", name="外发", goal="发送汇总", requires_confirmation=True),
        rule=ScheduleRule(kind=TRIGGER_DAILY, timezone="Asia/Shanghai", hour=9, minute=0),
        status=PLAN_STATUS_ENABLED,
        now_utc=now,
    )
    r3 = exec_retry.trigger_manual(p_cfm.plan_id, user_id="u1", now_utc=now)
    assert r3["status"] == "waiting_confirmation"
    assert r3["confirmation_id"].startswith("cfm-")

    # 4) 重复上传事件（相同 event_id）：只执行一次
    p_evt = store.create_plan(
        user_id="u1",
        name="上传文件自动核对",
        template=AutomationTemplate(template_id="t3", name="上传核对", goal="校验新上传月报"),
        rule=ScheduleRule(kind=TRIGGER_EVENT, event_type="file_uploaded"),
        status=PLAN_STATUS_ENABLED,
        now_utc=now,
    )
    ev_calls = {"n": 0}
    exec_evt = AutomationExecutor(
        automation_store=store,
        task_store=tasks,
        runner_callback=lambda *a: ev_calls.update(n=ev_calls["n"] + 1)
        or ExecutionOutcome(status="completed", summary="已核对上传文件", artifact_id="art-ev-1", content_hash="hev1"),
    )
    first_ev = exec_evt.handle_event(user_id="u1", event_type="file_uploaded", event_id="upload-9981", now_utc=now)
    dup_ev = exec_evt.handle_event(user_id="u1", event_type="file_uploaded", event_id="upload-9981", now_utc=now)
    assert len(first_ev) == 1 and len(dup_ev) == 0 and ev_calls["n"] == 1


def test_c4_weekly_delivery_diff_silent_unchanged_and_revoked_artifact_blocked_via_api(tmp_path: Path):
    """C4：每周交付定位本次与上次结果、无变化按规则静默、撤销访问权后无法通过旧通知打开文件（含 REST 路由校验）。"""
    store = AutomationStore(root=tmp_path / "automations")
    tasks = TaskStore(root=tmp_path / "tasks")
    revoked_artifacts: set[str] = set()
    seq = {"i": 0}
    payloads = [
        ExecutionOutcome(status="completed", summary="第 1 周月报对比完成", artifact_id="art-week-1", content_hash="hash-w1"),
        ExecutionOutcome(status="completed", summary="第 2 周结果无变化", artifact_id="art-week-2", content_hash="hash-w1"),
        ExecutionOutcome(status="completed", summary="第 3 周华东增长 +15%", artifact_id="art-week-3", content_hash="hash-w3"),
    ]

    def scripted_runner(plan, delivery, task_id):
        res = payloads[seq["i"]]
        seq["i"] += 1
        return res

    executor = AutomationExecutor(
        automation_store=store,
        task_store=tasks,
        artifact_access_checker=lambda uid, aid: aid not in revoked_artifacts,
        runner_callback=scripted_runner,
    )
    app = FastAPI()
    register_automation_routes(
        app,
        require_user_dep=lambda: SimpleNamespace(id="u1", username="alice"),
        automation_store_factory=lambda: store,
        executor_factory=lambda: executor,
    )
    client = TestClient(app)

    # 通过 API 预览 + 创建每周月报对比计划（仅变化时通知）
    prev = client.post("/automations/preview", json={"prompt": "每周五 18 点对比两份月报", "timezone": "Asia/Shanghai"})
    assert prev.status_code == 200
    assert len(prev.json()["next_runs"]) == 3

    created = client.post(
        "/automations",
        json={
            "name": "每周月报对比",
            "goal": "每周对比两份月报并输出 Excel",
            "rule": prev.json()["rule"],
            "enabled": True,
            "notify_policy": NOTIFY_CHANGE_ONLY,
        },
    )
    assert created.status_code == 200
    plan_id = created.json()["plan_id"]

    # 第 1 次运行 -> 首次产出，产生通知 1
    r1 = client.post(f"/automations/{plan_id}/run-now").json()
    assert r1["notified"] is True and r1["artifact_id"] == "art-week-1"

    # 第 2 次运行 -> 指纹与上次相同，按 change_only 规则静默不发通知
    r2 = client.post(f"/automations/{plan_id}/run-now").json()
    assert r2["changed"] is False and r2["notified"] is False and r2["notification_id"] is None

    # 第 3 次运行 -> 有变化，发出通知并携带 current=art-week-3 与 previous=art-week-2
    r3 = client.post(f"/automations/{plan_id}/run-now").json()
    assert r3["changed"] is True and r3["notified"] is True
    notif_id = r3["notification_id"]

    notifs = client.get("/automations/notifications").json()["items"]
    assert len(notifs) == 2
    latest = notifs[0]
    assert latest["current_artifact_id"] == "art-week-3"
    assert latest["previous_artifact_id"] == "art-week-2"
    assert "更新" in latest["diff_summary"]

    # 正常可打开本次与上次产物
    assert client.get(f"/automations/notifications/{notif_id}/artifact?which=current").status_code == 200
    assert client.get(f"/automations/notifications/{notif_id}/artifact?which=previous").status_code == 200

    # 撤销 art-week-3 访问权 -> 旧通知打开立即 403 拒绝（C4）
    revoked_artifacts.add("art-week-3")
    blocked = client.get(f"/automations/notifications/{notif_id}/artifact?which=current")
    assert blocked.status_code == 403

    # 健康排障快照接口
    health = client.get("/automations/health").json()
    assert health["enabled_plans"] == 1
    assert health["worker_heartbeat"] == "unknown"
