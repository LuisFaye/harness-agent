"""阶段 2.4 `/tasks` HTTP 路由契约与跨用户隔离验证。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from daily_agent.api import create_app
from daily_agent.auth_models import AuthenticatedUser
from daily_agent.auth_service import SESSION_COOKIE_NAME
from daily_agent.task_store import TaskStore


def test_tasks_api_crud_dedupe_amend_queue_retry_and_isolation(tmp_path):
    store = TaskStore(root=tmp_path / "tasks")
    users = {
        "tok-u1": AuthenticatedUser(id="u1", email="u1@example.com", display_name="U1", role="member", status="active"),
        "tok-u2": AuthenticatedUser(id="u2", email="u2@example.com", display_name="U2", role="member", status="active"),
    }
    auth_stub = SimpleNamespace(store=SimpleNamespace(), init_schema=lambda: None, authenticate=lambda t: users.get(t))
    app = create_app(auth_service=auth_stub, task_store=store)
    client = TestClient(app)
    h1 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u1"}
    h2 = {"Cookie": f"{SESSION_COOKIE_NAME}=tok-u2"}

    # 未登录拦截
    assert client.get("/tasks").status_code == 401

    # 创建任务 + 幂等去重 + 冲突 409
    body = {
        "session_id": "s1",
        "original_goal": "对比两份月报并输出 Excel",
        "client_request_id": "req-api-1",
        "steps": [
            {"step_id": "read_reports", "title": "读取两份月报", "depends_on": []},
            {"step_id": "compute_diff", "title": "计算差额", "depends_on": ["read_reports"]},
        ],
    }
    r1 = client.post("/tasks", json=body, headers=h1)
    assert r1.status_code == 200 and r1.json()["created"] is True
    task_id = r1.json()["task"]["task_id"]

    r2 = client.post("/tasks", json=body, headers=h1)
    assert r2.status_code == 200 and r2.json()["created"] is False
    assert r2.json()["task"]["task_id"] == task_id

    r_conflict = client.post("/tasks", json={**body, "original_goal": "完全不同的目标"}, headers=h1)
    assert r_conflict.status_code == 409

    # 跨用户隔离
    assert client.get(f"/tasks/{task_id}", headers=h2).status_code == 404

    # 立即补充要求 & 排队问题
    r_amend = client.post(
        f"/tasks/{task_id}/instructions",
        json={
            "client_request_id": "inst-amend-1",
            "kind": "amend",
            "content": "只算华东区",
            "invalidated_step_ids": ["compute_diff"],
        },
        headers=h1,
    )
    assert r_amend.status_code == 200
    assert r_amend.json()["task"]["plan_version"] == 2
    assert "只算华东区" in r_amend.json()["task"]["active_requirements"]

    r_queue = client.post(
        f"/tasks/{task_id}/instructions",
        json={"client_request_id": "inst-queue-1", "kind": "queue", "content": "后续帮我查天气"},
        headers=h1,
    )
    assert r_queue.status_code == 200
    q_id = r_queue.json()["instruction"]["instruction_id"]
    assert client.delete(f"/tasks/{task_id}/instructions/{q_id}", headers=h1).status_code == 200

    # 非失败步骤禁止重试（R05），失败步骤才允许重试；取消后再次重试必须保持 cancelled 并返回 409
    assert client.post(f"/tasks/{task_id}/steps/compute_diff/retry", headers=h1).status_code == 409
    _, tok = store.claim_task(task_id, user_id="u1", worker_id="w-fail-sim")
    store.update_step(task_id, user_id="u1", step_id="compute_diff", lease_token=tok, status="failed", error_message="模拟失败")
    store.finish_task(task_id, user_id="u1", lease_token=tok, status="failed", blocker="步骤失败")
    assert client.post(f"/tasks/{task_id}/steps/compute_diff/retry", headers=h1).status_code == 200
    r_cancel = client.post(f"/tasks/{task_id}/cancel", json={"reason": "暂停核对"}, headers=h1)
    assert r_cancel.status_code == 200 and r_cancel.json()["task"]["status"] == "cancelled"
    assert client.post(f"/tasks/{task_id}/steps/compute_diff/retry", headers=h1).status_code == 409
    assert client.get(f"/tasks/{task_id}", headers=h1).json()["task"]["status"] == "cancelled"
