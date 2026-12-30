"""运行列表只抽取摘要字段，避免把完整 Trace / Prompt JSON 拉进分页查询。"""

from __future__ import annotations

import json
from typing import Any

# 列表查询共用的 metadata 投影。完整 metadata 仍只在详情接口读取。
TASK_HISTORY_LIST_METADATA_SQL = """
       th.run_id AS summary_run_id,
       th.session_id AS summary_session_id,
       JSON_UNQUOTE(JSON_EXTRACT(th.metadata_json, '$.response_text')) AS summary_response_text,
       JSON_CONTAINS_PATH(th.metadata_json, 'one', '$.response_text') AS has_response_text,
       JSON_CONTAINS_PATH(th.metadata_json, 'one', '$.plan') AS has_plan,
       JSON_UNQUOTE(JSON_EXTRACT(th.metadata_json, '$.started_at')) AS summary_started_at,
       JSON_CONTAINS_PATH(th.metadata_json, 'one', '$.started_at') AS has_started_at,
       JSON_UNQUOTE(JSON_EXTRACT(th.metadata_json, '$.finished_at')) AS summary_finished_at,
       JSON_CONTAINS_PATH(th.metadata_json, 'one', '$.finished_at') AS has_finished_at,
       JSON_EXTRACT(th.metadata_json, '$.duration_ms') AS summary_duration_ms,
       JSON_CONTAINS_PATH(th.metadata_json, 'one', '$.duration_ms') AS has_duration_ms,
       JSON_UNQUOTE(JSON_EXTRACT(th.metadata_json, '$.execution_source')) AS summary_execution_source,
       COALESCE(
         JSON_UNQUOTE(JSON_EXTRACT(th.metadata_json, '$.model_id')),
         JSON_UNQUOTE(JSON_EXTRACT(th.metadata_json, '$.prompt_snapshot.model_id'))
       ) AS summary_model_id,
       JSON_UNQUOTE(JSON_EXTRACT(th.metadata_json, '$.error_stage')) AS summary_error_stage,
       JSON_EXTRACT(th.metadata_json, '$.usage') AS summary_usage,
       th.metadata_json IS NOT NULL AS has_metadata
"""

AGENT_RUN_LIST_METADATA_SQL = """
       ar.run_id AS summary_run_id,
       ar.session_id AS summary_session_id,
       COALESCE(
         ar.response_text,
         JSON_UNQUOTE(JSON_EXTRACT(ar.metadata_json, '$.response_text'))
       ) AS summary_response_text,
       (
         ar.response_text IS NOT NULL
         OR JSON_CONTAINS_PATH(ar.metadata_json, 'one', '$.response_text')
       ) AS has_response_text,
       JSON_CONTAINS_PATH(ar.metadata_json, 'one', '$.plan') AS has_plan,
       JSON_UNQUOTE(JSON_EXTRACT(ar.metadata_json, '$.started_at')) AS summary_started_at,
       (
         ar.started_at IS NOT NULL
         OR JSON_CONTAINS_PATH(ar.metadata_json, 'one', '$.started_at')
       ) AS has_started_at,
       JSON_UNQUOTE(JSON_EXTRACT(ar.metadata_json, '$.finished_at')) AS summary_finished_at,
       (
         ar.finished_at IS NOT NULL
         OR JSON_CONTAINS_PATH(ar.metadata_json, 'one', '$.finished_at')
       ) AS has_finished_at,
       COALESCE(ar.duration_ms, JSON_EXTRACT(ar.metadata_json, '$.duration_ms')) AS summary_duration_ms,
       (
         ar.duration_ms IS NOT NULL
         OR JSON_CONTAINS_PATH(ar.metadata_json, 'one', '$.duration_ms')
       ) AS has_duration_ms,
       COALESCE(
         ar.execution_source,
         JSON_UNQUOTE(JSON_EXTRACT(ar.metadata_json, '$.execution_source'))
       ) AS summary_execution_source,
       COALESCE(
         ar.model_id,
         JSON_UNQUOTE(JSON_EXTRACT(ar.metadata_json, '$.model_id')),
         JSON_UNQUOTE(JSON_EXTRACT(ar.metadata_json, '$.prompt_snapshot.model_id'))
       ) AS summary_model_id,
       COALESCE(
         ar.error_stage,
         JSON_UNQUOTE(JSON_EXTRACT(ar.metadata_json, '$.error_stage'))
       ) AS summary_error_stage,
       JSON_EXTRACT(ar.metadata_json, '$.usage') AS summary_usage,
       ar.metadata_json IS NOT NULL AS has_metadata
"""


def compact_list_metadata(row: dict[str, Any]) -> dict[str, Any] | None:
    """把列表查询的摘要列收成 _to_summary 能识别的轻量 metadata。"""
    if "has_metadata" not in row and "has_plan" not in row:
        return row.get("metadata_json")
    if not _as_bool(row.get("has_metadata")):
        return None

    metadata: dict[str, Any] = {}
    _put_text(metadata, "run_id", row.get("summary_run_id"))
    _put_text(metadata, "session_id", row.get("summary_session_id"))
    if _as_bool(row.get("has_response_text")):
        metadata["response_text"] = _as_text(row.get("summary_response_text")) or ""
    if _as_bool(row.get("has_plan")):
        metadata["plan"] = {}
    if _as_bool(row.get("has_started_at")):
        started_at = _as_text(row.get("summary_started_at"))
        if started_at:
            metadata["started_at"] = started_at
        elif row.get("started_at") is not None:
            metadata["started_at"] = _datetime_text(row.get("started_at"))
        else:
            metadata["started_at"] = ""
    if _as_bool(row.get("has_finished_at")):
        finished_at = _as_text(row.get("summary_finished_at"))
        if finished_at:
            metadata["finished_at"] = finished_at
        elif row.get("finished_at") is not None:
            metadata["finished_at"] = _datetime_text(row.get("finished_at"))
        else:
            metadata["finished_at"] = ""
    if _as_bool(row.get("has_duration_ms")):
        metadata["duration_ms"] = _as_json_value(row.get("summary_duration_ms"))
    _put_text(metadata, "execution_source", row.get("summary_execution_source"))
    _put_text(metadata, "model_id", row.get("summary_model_id"))
    _put_text(metadata, "error_stage", row.get("summary_error_stage"))
    usage = _as_json_value(row.get("summary_usage"))
    if isinstance(usage, dict):
        metadata["usage"] = usage
    return metadata


def _put_text(metadata: dict[str, Any], key: str, value: Any) -> None:
    text = _as_text(value)
    if text:
        metadata[key] = text


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value in (None, "", 0, "0"):
        return False
    return True


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() == "null":
        return None
    return text


def _as_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text.lower() == "null":
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return value


def _datetime_text(value: Any) -> str:
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    return str(value)
