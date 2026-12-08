"""Local web entry point for phone DDL scans and calendar results."""

from __future__ import annotations

import hmac
import json
import os
import threading
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, render_template, request, send_file

from device_lock import device_lock

from .output import export_outputs
from .records import (
    OVERRIDES_FILENAME, load_overrides, record_from_payload, record_identity,
    save_overrides,
)
from .monitor.config import (
    ConfigError, MonitorConfig, add_from_text, load_config, parse_monitor_text,
    remove_source, save_config, set_enabled, update_source,
)
from .monitor.launcher import check_device, resolve_adb
from .monitor.runner import run_cycle
from .monitor.sources import MobileAppSource
from .settings import TZ

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "sources.yaml"
blueprint = Blueprint("ddl", __name__)
_guard = threading.Lock()
# 「终止扫描」：置位后当前来源在下一个安全点停下，不再开始后续来源
_cancel = threading.Event()
_scan = {
    "running": False,
    "cancelling": False,
    "result": None,
    "error": None,
    "started_at": None,
    "finished_at": None,
    "current_source": None,
    "total_sources": None,
}
_LOOPBACK = {"127.0.0.1", "::1", None}
# 日程人工维护的版本号：让页面即使在同一秒内修改也能刷新日历 iframe
_record_revision = 0


def _write_denied():
    """写操作鉴权：配置 DDL_WEB_TOKEN 时校验请求头，否则只允许本机。

    扫描会读取手机聊天，来源增删会改配置，因此不能只靠默认绑定 127.0.0.1。
    """
    token = os.getenv("DDL_WEB_TOKEN", "").strip()
    if token:
        supplied = request.headers.get("X-DDL-Token", "")
        if not hmac.compare_digest(supplied, token):
            return jsonify(error="缺少或错误的 DDL_WEB_TOKEN"), 401
        return None
    if request.remote_addr not in _LOOPBACK:
        return jsonify(error="非本机请求被拒绝；请设置 DDL_WEB_TOKEN 并通过 X-DDL-Token 请求头提供"), 403
    return None


def _source_without_lock(source, should_stop=None) -> MobileAppSource:
    """扫描线程已持有设备锁，数据源不能再次加锁（否则会等满 30s 失败）。"""
    return MobileAppSource(source, use_device_lock=False, should_stop=should_stop)


def _source_factory(on_source=None, should_stop=None):
    """构造数据源，并在开始读取某个来源时回报进度给页面。"""

    def factory(source) -> MobileAppSource:
        if on_source is not None:
            on_source(source)
        return _source_without_lock(source, should_stop=should_stop)

    return factory


def _project_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _config_payload() -> dict:
    config = load_config(CONFIG_PATH)
    calendar_path = _project_path(config.output_dir) / "calendar.html"
    ready = calendar_path.is_file()
    generated_at = None
    if ready:
        generated_at = datetime.fromtimestamp(
            calendar_path.stat().st_mtime, TZ
        ).isoformat(timespec="seconds")
    return {
        "sources": [
            {"id": s.id, "app": s.app, "kind": s.kind, "target": s.target,
             "source_type": s.source_type, "lookback_days": s.lookback_days,
             "enabled": s.enabled}
            for s in config.sources
        ],
        "calendar_ready": ready,
        "calendar_generated_at": generated_at,
        "schedule": config.schedule,
        "interval_minutes": config.interval_minutes,
    }


def _output_dir() -> Path:
    return _project_path(load_config(CONFIG_PATH).output_dir)


def _overrides_path() -> Path:
    return _project_path(load_config(CONFIG_PATH).state_dir) / OVERRIDES_FILENAME


def _records_payload() -> dict:
    """读取最近一次导出的 data.json；旧文件缺 id 时补算，保证页面能操作。"""
    empty = {
        "records": [],
        "record_counts": {"total": 0, "confirmed": 0, "uncertain": 0, "missing_deadline": 0},
        "records_generated_at": None,
    }
    path = _output_dir() / "data.json"
    if not path.is_file():
        return empty
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, dict):
        return empty
    records = []
    for item in payload.get("records") or []:
        if not isinstance(item, dict):
            continue
        record = dict(item)
        if not record.get("id"):
            record["id"] = record_identity(record_from_payload(record))
        records.append(record)
    return {
        "records": records,
        "record_counts": payload.get("counts") or empty["record_counts"],
        "records_generated_at": payload.get("generated_at"),
    }


def _status_payload() -> dict:
    with _guard:
        scan = dict(_scan)
        revision = _record_revision
    return {**_config_payload(), **scan, **_records_payload(),
            "records_revision": revision}


def _read_records(out: Path) -> list[dict]:
    path = out / "data.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        raise ValueError("data.json 缺少 records 数组")
    return [dict(item) for item in records if isinstance(item, dict)]


def _payload_record_id(item: dict) -> str:
    return str(item.get("id") or record_identity(record_from_payload(item)))


def _normalize_deadline(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("截止时间格式不正确") from exc
    parsed = parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)
    return parsed.isoformat(timespec="seconds")


def _apply_record_changes(current: dict, changes: dict) -> dict:
    item = dict(current)
    item["id"] = _payload_record_id(current)
    if "task_name" in changes:
        name = str(changes["task_name"] or "").strip()
        if not name:
            raise ValueError("任务名称不能为空")
        item["task_name"] = name
    if "course" in changes:
        item["course"] = str(changes["course"] or "").strip() or None
    if "deadline" in changes:
        item["deadline"] = _normalize_deadline(changes["deadline"])
    if "status" in changes:
        status = str(changes["status"] or "").strip()
        if status not in ("uncertain", "confirmed"):
            raise ValueError("status 只能是 uncertain 或 confirmed")
        item["status"] = status
    if item.get("status") == "confirmed" and not item.get("deadline"):
        raise ValueError("确认前请先填写截止时间")
    return item


def _rewrite_outputs(out: Path, records: list[dict]) -> None:
    """用当前记录重写 data.json / deadlines.ics / calendar.html，保持三者一致。"""
    export_outputs([record_from_payload(item) for item in records], out, datetime.now(TZ))


def _build_scan_config(payload: dict) -> tuple[MonitorConfig, bool]:
    """按页面请求构造本轮扫描配置。

    - ``mode=once`` 且有文本：只构造临时单来源配置，不写 ``sources.yaml``；
    - ``mode=recurring`` 且有文本：新增为定期检索目标并保存；
    - 无文本：按现有启用目标扫描（仅定期模式允许）。
    返回 ``(config, 是否需要保存)``。
    """
    config = load_config(CONFIG_PATH)
    text = str(payload.get("text") or "").strip()
    mode = str(payload.get("mode") or "once").strip().lower()
    schedule_text = str(payload.get("schedule") or "").strip()
    wanted = _selected_source_ids(payload)
    if not text:
        if mode == "once" and wanted is None:
            raise ConfigError("请先填写检索目标；仅扫描一次不会保存为定期任务")
        _restrict_sources(config, wanted)
        return config, False
    if mode == "recurring":
        add_from_text(config, text, schedule_text=schedule_text or None)
        persist = True
    else:
        once = MonitorConfig(
            schedule=config.schedule,
            interval_minutes=config.interval_minutes,
            output_dir=config.output_dir,
            state_dir=config.state_dir,
            write_phone_calendar=config.write_phone_calendar,
            sources=parse_monitor_text(text),
        )
        config, persist = once, False
    if wanted is not None:
        # 只重扫指定来源（歧义选定后使用）；过滤后的临时配置不回写 sources.yaml
        _restrict_sources(config, wanted)
        persist = False
    return config, persist


def _selected_source_ids(payload: dict) -> set[str] | None:
    """扫描请求里的 source_ids；未提供时返回 None（表示全部启用来源）。"""
    raw = payload.get("source_ids")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ConfigError("source_ids 必须是数组")
    ids = {str(item).strip() for item in raw if str(item).strip()}
    if not ids:
        raise ConfigError("source_ids 不能为空")
    return ids


def _restrict_sources(config: MonitorConfig, wanted: set[str] | None) -> None:
    if wanted is None:
        return
    config.sources = [source for source in config.sources if source.id in wanted]
    if not config.sources:
        raise ConfigError("没有匹配的检索目标；请刷新页面后重试")


@blueprint.get("/ddl")
def page():
    return render_template("ddl.html")


@blueprint.get("/api/ddl")
def status():
    return jsonify(**_status_payload())


@blueprint.post("/api/ddl/sources")
def add_source():
    denied = _write_denied()
    if denied:
        return denied
    text = str((request.get_json(silent=True) or {}).get("text") or "").strip()
    schedule = str((request.get_json(silent=True) or {}).get("schedule") or "").strip()
    try:
        with _guard:
            if _scan["running"]:
                return jsonify(error="扫描中不能修改检索目标"), 409
            config = load_config(CONFIG_PATH)
            added = add_from_text(config, text, schedule_text=schedule or None)
            save_config(config, CONFIG_PATH)
    except ConfigError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(added=[s.id for s in added], **_config_payload()), 201


@blueprint.delete("/api/ddl/sources/<source_id>")
def delete_source(source_id: str):
    denied = _write_denied()
    if denied:
        return denied
    with _guard:
        if _scan["running"]:
            return jsonify(error="扫描中不能修改检索目标"), 409
        config = load_config(CONFIG_PATH)
        if not remove_source(config, source_id):
            return jsonify(error="检索目标不存在"), 404
        save_config(config, CONFIG_PATH)
    return jsonify(**_config_payload())


@blueprint.patch("/api/ddl/sources/<source_id>")
def update_source_api(source_id: str):
    denied = _write_denied()
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled")
    target = payload.get("target")
    lookback = payload.get("lookback_days")
    if enabled is None and target is None and lookback is None:
        return jsonify(error="enabled / target / lookback_days 至少要提供一个"), 400
    if enabled is not None and not isinstance(enabled, bool):
        return jsonify(error="enabled 必须是布尔值"), 400
    if target is not None and not str(target).strip():
        return jsonify(error="target 不能为空"), 400
    if lookback is not None:
        try:
            lookback = int(lookback)
        except (TypeError, ValueError):
            return jsonify(error="lookback_days 必须是整数"), 400
        if not 1 <= lookback <= 365:
            return jsonify(error="lookback_days 应在 1..365 之间"), 400
    with _guard:
        if _scan["running"]:
            return jsonify(error="扫描中不能修改检索目标"), 409
        config = load_config(CONFIG_PATH)
        current = next((source for source in config.sources if source.id == source_id), None)
        if current is None:
            return jsonify(error="检索目标不存在"), 404
        if target is not None and any(
            source.id != source_id
            and source.app == current.app
            and source.target == str(target).strip()
            for source in config.sources
        ):
            return jsonify(error="已存在同样的检索目标"), 400
        try:
            if enabled is not None:
                set_enabled(config, source_id, enabled)
            if target is not None or lookback is not None:
                update_source(config, source_id, target=None if target is None else str(target),
                              lookback_days=lookback)
        except ConfigError as exc:
            return jsonify(error=str(exc)), 400
        save_config(config, CONFIG_PATH)
    return jsonify(**_config_payload())


@blueprint.patch("/api/ddl/records/<record_id>")
def update_record(record_id: str):
    """修改待确认日程的内容，或把它标记为已确认。"""
    global _record_revision
    denied = _write_denied()
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    changes = {key: payload[key] for key in ("task_name", "course", "deadline", "status")
               if key in payload}
    if not changes:
        return jsonify(error="task_name / course / deadline / status 至少要提供一个"), 400
    with _guard:
        if _scan["running"]:
            return jsonify(error="扫描中不能修改日程"), 409
        out = _output_dir()
        try:
            records = _read_records(out)
        except FileNotFoundError:
            return jsonify(error="还没有扫描结果"), 404
        except (OSError, ValueError) as exc:
            return jsonify(error=f"读取 data.json 失败：{exc}"), 500
        position = next((index for index, item in enumerate(records)
                         if _payload_record_id(item) == record_id), None)
        if position is None:
            return jsonify(error="日程不存在"), 404
        current = records[position]
        if current.get("status") != "uncertain":
            return jsonify(error="只有待确认的日程可以修改或确认"), 400
        try:
            updated = _apply_record_changes(current, changes)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        overrides = load_overrides(_overrides_path())
        edits = dict(overrides.get("edits") or {})
        edits[record_id] = {
            "task_name": updated["task_name"],
            "course": updated.get("course"),
            "deadline": updated.get("deadline"),
            "status": updated["status"],
            "updated_at": datetime.now(TZ).isoformat(timespec="seconds"),
        }
        overrides["edits"] = edits
        save_overrides(_overrides_path(), overrides)
        records[position] = updated
        try:
            _rewrite_outputs(out, records)
        except Exception as exc:  # noqa: BLE001 - 写盘失败要回报给页面
            return jsonify(error=f"写入日程文件失败：{exc}"), 500
        _record_revision += 1
    return jsonify(**_status_payload())


@blueprint.delete("/api/ddl/records/<record_id>")
def delete_record(record_id: str):
    """手动删除一条已扫描出的日程，并从三个导出文件中一并移除。"""
    global _record_revision
    denied = _write_denied()
    if denied:
        return denied
    with _guard:
        if _scan["running"]:
            return jsonify(error="扫描中不能删除日程"), 409
        out = _output_dir()
        try:
            records = _read_records(out)
        except FileNotFoundError:
            return jsonify(error="还没有扫描结果"), 404
        except (OSError, ValueError) as exc:
            return jsonify(error=f"读取 data.json 失败：{exc}"), 500
        position = next((index for index, item in enumerate(records)
                         if _payload_record_id(item) == record_id), None)
        if position is None:
            return jsonify(error="日程不存在"), 404
        overrides = load_overrides(_overrides_path())
        deleted = list(overrides.get("deleted") or [])
        if record_id not in deleted:
            deleted.append(record_id)
        overrides["deleted"] = deleted
        edits = dict(overrides.get("edits") or {})
        edits.pop(record_id, None)
        overrides["edits"] = edits
        save_overrides(_overrides_path(), overrides)
        records.pop(position)
        try:
            _rewrite_outputs(out, records)
        except Exception as exc:  # noqa: BLE001 - 写盘失败要回报给页面
            return jsonify(error=f"写入日程文件失败：{exc}"), 500
        _record_revision += 1
    return jsonify(**_status_payload())


@blueprint.post("/api/ddl/records/clear")
def clear_records():
    """清空历史日程与扫描缓存，让下一轮只记录重新扫到的内容。

    只清数据，不动 ``sources.yaml``；候选/消息/游标一起清掉，否则重扫会
    直接复用旧候选，旧日程又会被原样写回来。
    """
    global _record_revision
    denied = _write_denied()
    if denied:
        return denied
    with _guard:
        if _scan["running"]:
            return jsonify(error="扫描中不能清空记录"), 409
        out = _output_dir()
        try:
            cleared_count = len(_read_records(out))
        except (OSError, ValueError, json.JSONDecodeError):
            cleared_count = 0

        config = load_config(CONFIG_PATH)
        state = _project_path(config.state_dir)
        for name in ("candidates.jsonl", "messages.jsonl", "cursors.json",
                     OVERRIDES_FILENAME):
            (state / name).unlink(missing_ok=True)
        (out / "deadlines.xlsx").unlink(missing_ok=True)

        try:
            export_outputs([], out, datetime.now(TZ))
        except Exception as exc:  # noqa: BLE001 - 写盘失败要回报给页面
            return jsonify(error=f"清空日程失败：{exc}"), 500

        _scan.update(result=None, error=None, started_at=None, finished_at=None,
                     current_source=None, total_sources=None)
        _record_revision += 1
    return jsonify(cleared_count=cleared_count, **_status_payload())


@blueprint.post("/api/ddl/scan")
def start_scan():
    denied = _write_denied()
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    try:
        config, persist = _build_scan_config(payload)
    except ConfigError as exc:
        return jsonify(error=str(exc)), 400
    if not any(source.enabled for source in config.sources):
        return jsonify(error="请先填写至少一个检索目标"), 400
    adb = resolve_adb()
    if not adb:
        return jsonify(error="未找到 adb；请设置 ADB_BINARY 并连接手机"), 400
    # 设备是否被占用不在这里预检：预检与真正读取之间存在 TOCTOU，
    # 统一由扫描线程持有设备锁，拿不到锁时把错误写回页面。
    problem = check_device(adb)
    if problem:
        return jsonify(error=problem), 400
    with _guard:
        if _scan["running"]:
            return jsonify(error="扫描已经在运行"), 409
        if persist:
            save_config(config, CONFIG_PATH)
        _cancel.clear()
        _scan.update(
            running=True, cancelling=False, result=None, error=None,
            started_at=datetime.now(TZ).isoformat(timespec="seconds"),
            finished_at=None, current_source=None,
            total_sources=sum(1 for source in config.sources if source.enabled),
        )
    threading.Thread(target=_scan_worker, args=(config,), daemon=True).start()
    return jsonify(running=True, persisted=persist), 202


@blueprint.post("/api/ddl/scan/cancel")
def cancel_scan():
    """请求终止当前扫描：当前步骤（含模型调用）结束后停止，不开始后续来源。"""
    denied = _write_denied()
    if denied:
        return denied
    with _guard:
        if not _scan["running"]:
            return jsonify(error="当前没有正在运行的扫描"), 409
        _cancel.set()
        _scan["cancelling"] = True
    return jsonify(cancelling=True), 202


def _scan_worker(config: MonitorConfig | None = None) -> None:
    def on_source(source) -> None:
        with _guard:
            _scan["current_source"] = {"app": source.app, "target": source.target}

    try:
        with device_lock(timeout=30) as acquired:
            if not acquired:
                with _guard:
                    _scan.update(error="设备锁被占用：请关闭其他 run.py / app.py / 窗口后重试")
                return
            config = config or load_config(CONFIG_PATH)
            with _guard:
                _scan["total_sources"] = sum(
                    1 for source in getattr(config, "sources", []) if source.enabled
                )
            result = run_cycle(
                config, config_path=CONFIG_PATH,
                out_dir=_project_path(config.output_dir),
                state_dir=_project_path(config.state_dir),
                connector_factory=_source_factory(on_source, _cancel.is_set),
                should_stop=_cancel.is_set,
            )
        with _guard:
            _scan.update(result=result.to_dict(), error=None)
    except Exception as exc:  # Surface failures to the page while keeping the server alive.
        with _guard:
            _scan.update(error=str(exc))
    finally:
        with _guard:
            _scan.update(
                running=False, cancelling=False, current_source=None,
                finished_at=datetime.now(TZ).isoformat(timespec="seconds"),
            )


@blueprint.get("/ddl/calendar")
def calendar():
    path = _project_path(load_config(CONFIG_PATH).output_dir) / "calendar.html"
    if not path.is_file():
        return "尚无日历，请先完成一次扫描。", 404
    return send_file(path, mimetype="text/html")
