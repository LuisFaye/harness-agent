from __future__ import annotations

import asyncio
import json
from pathlib import Path

from PIL import Image

from daily_agent.attachment_service import AttachmentService
from daily_agent.services.agent_profiles import AgentProfileStore
from daily_agent.services.task_actions import TaskMemberRepository
from daily_agent.services.team_events import TeamEventDispatcher
from daily_agent.services.team_runner import MemberSpec, _SharedRunState, _build_scoped_member_tools
from daily_agent.task_store import TaskStore
from daily_agent.tool_governance import ToolGovernanceManager


def test_team_image_attachment_read_ignores_page_range(tmp_path: Path):
    att_service = AttachmentService(root=tmp_path / "attachments")
    image_path = tmp_path / "shot.png"
    Image.new("RGB", (32, 16), "white").save(image_path)
    record = att_service.save(
        filename=image_path.name,
        content_type="image/png",
        content=image_path.read_bytes(),
        user_id="u1",
        session_id="s1",
    )

    task_store = TaskStore(root=tmp_path / "tasks")
    task, _ = task_store.create_or_dedupe_task(
        user_id="u1",
        session_id="s1",
        original_goal="读取图片附件",
        attachment_ids=[record.id],
    )
    claimed = task_store.claim_task(task.task_id, user_id="u1", worker_id="tester")
    assert claimed is not None
    _, lease_token = claimed

    profile_store = AgentProfileStore(root=tmp_path / "profiles")
    state = _SharedRunState(
        task_id=task.task_id,
        user_id="u1",
        plan_version=task.plan_version,
        lease_token=lease_token,
        max_tool_calls=8,
        max_parallel=1,
        allow_parallel=False,
        task_store=task_store,
        member_repo=TaskMemberRepository(task_store),
        profile_store=profile_store,
        dispatcher=TeamEventDispatcher(run_id="run-1", task_id=task.task_id, goal_summary="读取图片附件"),
        governance_manager=ToolGovernanceManager(),
        valid_member_ids={"doc-reader"},
    )
    spec = MemberSpec(
        member_instance_id="doc-reader",
        display_name="文档核对员",
        step_id="step-1",
        role="document",
        profile_id="document",
        profile_revision=1,
        scope_summary="读取图片",
        bound_file_ids=(record.id,),
        bound_filenames=(record.filename,),
        allowed_tools=("attachment_outline", "attachment_read"),
        dispatch_allowed_tools=("attachment_outline", "attachment_read"),
    )
    tools = {
        getattr(tool, "__name__", getattr(tool, "name", "")): tool
        for tool in _build_scoped_member_tools(
            spec=spec,
            state=state,
            attachment_service=att_service,
            user_id="u1",
            session_id="s1",
        )
    }

    outline = json.loads(asyncio.run(tools["attachment_outline"](record.id)))
    payload = json.loads(
        asyncio.run(tools["attachment_read"](record.id, outline["file_version"], 0, 0))
    )

    assert payload["kind"] == "image"
    assert payload["width"] == 32
    assert payload["evidence_id"] == "ev-01"
