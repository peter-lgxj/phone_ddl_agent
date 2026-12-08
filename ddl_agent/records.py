"""已扫描日程的人工维护：删除、修改、确认。

维护结果单独保存在状态目录的 ``record_overrides.json``，扫描重新生成
data.json / deadlines.ics / calendar.html 时再叠加，避免人工删除的条目
在下一轮扫描后又被写回来。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

from .models import ResolvedRecord

OVERRIDES_FILENAME = "record_overrides.json"


def record_identity(record: ResolvedRecord) -> str:
    """由原始字段推导稳定 id；编辑内容后仍沿用旧 id。"""
    raw = f"{record.course or ''}|{record.task_name}|{record.deadline_iso or ''}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def load_overrides(path: str | Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "deleted": [], "edits": {}}
    if not isinstance(data, dict):
        return {"version": 1, "deleted": [], "edits": {}}
    deleted = [str(item) for item in data.get("deleted") or [] if str(item).strip()]
    edits = {
        str(key): value
        for key, value in (data.get("edits") or {}).items()
        if isinstance(value, dict)
    }
    return {"version": 1, "deleted": deleted, "edits": edits}


def save_overrides(path: str | Path, overrides: dict) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp")
    tmp.write_text(json.dumps(overrides, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def apply_overrides(records: list[ResolvedRecord], overrides: dict) -> list[ResolvedRecord]:
    """把人工删除/修改/确认叠加到本轮解析结果上。"""
    deleted = set(overrides.get("deleted") or [])
    edits = overrides.get("edits") or {}
    applied: list[ResolvedRecord] = []
    for record in records:
        rid = record_identity(record)
        if rid in deleted:
            continue
        item = replace(record, record_id=rid)
        edit = edits.get(rid)
        if edit:
            item = replace(
                item,
                task_name=str(edit.get("task_name", item.task_name)),
                course=_optional(edit.get("course", item.course)),
                deadline_iso=_optional(edit.get("deadline", item.deadline_iso)),
                status=str(edit.get("status", item.status)),
                updated_at=edit.get("updated_at") or item.updated_at,
            )
        applied.append(item)
    return applied


def record_from_payload(item: dict) -> ResolvedRecord:
    """从 data.json 的单条记录还原 ResolvedRecord，供重新导出。"""
    return ResolvedRecord(
        task_name=str(item.get("task_name") or ""),
        course=_optional(item.get("course")),
        deadline_iso=_optional(item.get("deadline")),
        status=str(item.get("status") or "uncertain"),
        source=str(item.get("source") or ""),
        evidence_ids=[str(value) for value in item.get("evidence") or []],
        sources=[str(value) for value in item.get("sources") or []],
        confidence=float(item.get("confidence") or 0.0),
        resolution_note=str(item.get("note") or ""),
        superseded_by=list(item.get("superseded_by") or []),
        conflicts=list(item.get("conflicts") or []),
        updated_at=_optional(item.get("updated_at")),
        inferred=bool(item.get("inferred")),
        inference_basis=str(item.get("inference_basis") or ""),
        record_id=str(item.get("id") or ""),
    )


def _optional(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
