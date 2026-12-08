"""Web flow checks without driving a real phone."""

from contextlib import contextmanager
from types import SimpleNamespace
import json
import re
import threading

import pytest
from icalendar import Calendar

from ddl_agent import web
from ddl_agent.models import ResolvedRecord
from ddl_agent.output import export_outputs
from ddl_agent.records import apply_overrides, record_identity
from ddl_agent.settings import TZ
from flask import Flask


def _client(tmp_path, monkeypatch):
    template_dir = web.ROOT / "templates"
    monkeypatch.setattr(web, "ROOT", tmp_path)
    monkeypatch.setattr(web, "CONFIG_PATH", tmp_path / "sources.yaml")
    monkeypatch.setattr(web, "_scan", {"running": False, "cancelling": False,
                                       "result": None, "error": None})
    monkeypatch.setattr(web, "_cancel", threading.Event())
    monkeypatch.delenv("DDL_WEB_TOKEN", raising=False)
    app = Flask(__name__, template_folder=str(template_dir))
    app.register_blueprint(web.blueprint)
    return app.test_client()


def test_source_config_and_calendar_routes(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    assert client.get("/ddl").status_code == 200
    assert client.get("/api/ddl").json["sources"] == []
    assert client.post("/api/ddl/scan").status_code == 400
    response = client.post("/api/ddl/sources", json={
        "text": "监控微信「课程群」，最近14天"
    })
    assert response.status_code == 201
    assert response.json["sources"][0]["target"] == "课程群"
    assert client.get("/ddl/calendar").status_code == 404

    out = tmp_path / "output"
    out.mkdir()
    (out / "calendar.html").write_text("<h1>DDL 日历</h1>", encoding="utf-8")
    assert "DDL 日历" in client.get("/ddl/calendar").get_data(as_text=True)
    assert client.delete("/api/ddl/sources/" + response.json["added"][0]).status_code == 200
    assert client.get("/api/ddl").json["sources"] == []


def test_write_endpoints_require_token_when_configured(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    monkeypatch.setenv("DDL_WEB_TOKEN", "secret-token")

    assert client.post("/api/ddl/sources", json={"text": "监控微信「课程群」"}).status_code == 401
    assert client.post("/api/ddl/scan").status_code == 401
    assert client.delete("/api/ddl/sources/any").status_code == 401
    assert client.patch("/api/ddl/sources/any", json={"enabled": True}).status_code == 401
    assert client.patch("/api/ddl/records/any", json={"status": "confirmed"}).status_code == 401
    assert client.delete("/api/ddl/records/any").status_code == 401
    response = client.post(
        "/api/ddl/sources",
        json={"text": "监控微信「课程群」"},
        headers={"X-DDL-Token": "secret-token"},
    )
    assert response.status_code == 201


def test_page_copy_and_mode_choices(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    html = client.get("/ddl").get_data(as_text=True)

    assert "检索目标" in html
    assert "仅扫描一次" in html
    assert "定期" in html
    assert "扫描已保存目标" in html
    assert "监控来源" not in html
    assert 'id="scan-cancel"' in html
    assert "编辑" in html


def test_toggle_source_enabled(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.post("/api/ddl/sources", json={"text": "监控微信「课程群」，最近14天"})
    source_id = response.json["added"][0]

    toggled = client.patch(f"/api/ddl/sources/{source_id}", json={"enabled": False})

    assert toggled.status_code == 200
    assert toggled.json["sources"][0]["enabled"] is False
    assert client.get("/api/ddl").json["sources"][0]["enabled"] is False
    # 重新读取配置文件后仍是暂停状态
    saved = (tmp_path / "sources.yaml").read_text(encoding="utf-8")
    assert "enabled: false" in saved

    assert client.patch(f"/api/ddl/sources/{source_id}", json={"enabled": "no"}).status_code == 400
    assert client.patch("/api/ddl/sources/missing", json={"enabled": True}).status_code == 404


def test_patch_source_can_rename_target(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.post("/api/ddl/sources", json={"text": "监控微信「LLM小组」，最近14天"})
    source_id = response.json["added"][0]

    renamed = client.patch(f"/api/ddl/sources/{source_id}", json={"target": "llm小组"})

    assert renamed.status_code == 200
    assert renamed.json["sources"][0]["target"] == "llm小组"
    assert "llm小组" in (tmp_path / "sources.yaml").read_text(encoding="utf-8")
    assert client.patch(f"/api/ddl/sources/{source_id}", json={"target": "   "}).status_code == 400


def test_scan_with_source_ids_runs_only_selected_source(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    started = []
    _stub_phone_and_thread(monkeypatch, started)
    first = client.post("/api/ddl/sources", json={"text": "监控微信「LLM小组」"}).json["added"][0]
    client.post("/api/ddl/sources", json={"text": "监控 QQ「作业群」"})

    missing = client.post("/api/ddl/scan", json={
        "mode": "recurring", "source_ids": ["not-exist"],
    })
    assert missing.status_code == 400

    response = client.post("/api/ddl/scan", json={
        "mode": "recurring", "source_ids": [first],
    })
    assert response.status_code == 202
    assert [source.id for source in started[0].sources] == [first]


def test_payload_reports_source_meta_and_calendar_time(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client.post("/api/ddl/sources", json={"text": "监控 QQ「作业群」，最近7天"})

    payload = client.get("/api/ddl").json

    source = payload["sources"][0]
    assert source["kind"] == "group"
    assert source["source_type"] == "student_chat"
    assert payload["calendar_ready"] is False
    assert payload["calendar_generated_at"] is None

    out = tmp_path / "output"
    out.mkdir()
    (out / "calendar.html").write_text("<h1>DDL 日历</h1>", encoding="utf-8")
    payload = client.get("/api/ddl").json
    assert payload["calendar_ready"] is True
    assert payload["calendar_generated_at"]


def test_scan_marks_start_time_and_total_sources(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    started = []
    _stub_phone_and_thread(monkeypatch, started)
    client.post("/api/ddl/sources", json={"text": "监控微信「课程群」，最近14天"})

    response = client.post("/api/ddl/scan", json={"mode": "recurring"})

    assert response.status_code == 202
    state = client.get("/api/ddl").json
    assert state["running"] is True
    assert state["started_at"]
    assert state["total_sources"] == 1


def _stub_phone_and_thread(monkeypatch, started):
    monkeypatch.setattr(web, "resolve_adb", lambda: "adb")
    monkeypatch.setattr(web, "check_device", lambda adb: None)

    class ImmediateThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.args = args

        def start(self):
            started.append(self.args[0])

    monkeypatch.setattr(web.threading, "Thread", ImmediateThread)


def test_scan_once_does_not_persist_target(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    started = []
    _stub_phone_and_thread(monkeypatch, started)

    response = client.post("/api/ddl/scan", json={
        "text": "QQ「临时群」，最近14天", "mode": "once",
    })

    assert response.status_code == 202
    assert response.json["persisted"] is False
    assert not (tmp_path / "sources.yaml").exists()
    assert [source.target for source in started[0].sources] == ["临时群"]


def test_scan_recurring_persists_target(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    started = []
    _stub_phone_and_thread(monkeypatch, started)

    response = client.post("/api/ddl/scan", json={
        "text": "监控 QQ「定期群」，每6小时一次", "mode": "recurring", "schedule": "每6小时",
    })

    assert response.status_code == 202
    assert response.json["persisted"] is True
    saved = (tmp_path / "sources.yaml").read_text(encoding="utf-8")
    assert "定期群" in saved
    assert [source.target for source in started[0].sources] == ["定期群"]


def test_scan_once_without_text_is_rejected(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    response = client.post("/api/ddl/scan", json={"mode": "once"})

    assert response.status_code == 400
    assert "检索目标" in response.json["error"]


def test_patch_source_can_edit_lookback_days(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.post("/api/ddl/sources", json={"text": "监控微信「LLM小组」，最近14天"})
    source_id = response.json["added"][0]

    edited = client.patch(f"/api/ddl/sources/{source_id}", json={
        "target": "LLM小组（新）", "lookback_days": 7,
    })

    assert edited.status_code == 200
    source = edited.json["sources"][0]
    assert source["target"] == "LLM小组（新）"
    assert source["lookback_days"] == 7
    assert "lookback_days: 7" in (tmp_path / "sources.yaml").read_text(encoding="utf-8")

    assert client.patch(f"/api/ddl/sources/{source_id}", json={"lookback_days": 0}).status_code == 400
    assert client.patch(f"/api/ddl/sources/{source_id}", json={"lookback_days": "x"}).status_code == 400


def test_patch_source_rejects_duplicate_target(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client.post("/api/ddl/sources", json={"text": "监控微信「群A」"})
    second = client.post("/api/ddl/sources", json={"text": "监控微信「群B」"}).json["added"][0]

    response = client.patch(f"/api/ddl/sources/{second}", json={"target": "群A"})

    assert response.status_code == 400
    assert "已存在同样的检索目标" in response.json["error"]


def test_cancel_scan_requires_running_scan(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)

    assert client.post("/api/ddl/scan/cancel").status_code == 409


def test_cancel_scan_sets_stop_flag(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client.post("/api/ddl/sources", json={"text": "监控微信「课程群」"})
    web._scan.update(running=True)

    response = client.post("/api/ddl/scan/cancel")

    assert response.status_code == 202
    assert response.json["cancelling"] is True
    assert web._cancel.is_set()
    assert web._scan["cancelling"] is True
    assert client.get("/api/ddl").json["cancelling"] is True


def test_scan_worker_passes_cancel_check_to_cycle(tmp_path, monkeypatch):
    captured = {}

    @contextmanager
    def fake_lock(timeout=30):
        yield True

    def fake_cycle(config, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(to_dict=lambda: {"inserted": 0})

    monkeypatch.setattr(web, "device_lock", fake_lock)
    monkeypatch.setattr(web, "run_cycle", fake_cycle)
    monkeypatch.setattr(web, "load_config", lambda _path: SimpleNamespace(output_dir="output",
                                                                         state_dir="state"))
    monkeypatch.setattr(web, "_scan", {"running": True, "cancelling": False,
                                       "result": None, "error": None})

    web._scan_worker()

    assert callable(captured["should_stop"])
    source = SimpleNamespace(id="wx-群", app="wechat", target="群", source_type="student_chat",
                             kind="group", lookback_days=14, enabled=True)
    connector = captured["connector_factory"](source)
    assert connector.should_stop == captured["should_stop"]
    assert web._scan["cancelling"] is False


def test_scan_worker_holds_device_lock_and_disables_nested_lock(tmp_path, monkeypatch):
    calls = []

    @contextmanager
    def fake_lock(timeout=30):
        calls.append(timeout)
        yield True

    captured = {}

    def fake_cycle(config, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(to_dict=lambda: {"inserted": 0})

    monkeypatch.setattr(web, "device_lock", fake_lock)
    monkeypatch.setattr(web, "run_cycle", fake_cycle)
    monkeypatch.setattr(web, "load_config", lambda _path: SimpleNamespace(output_dir="output",
                                                                         state_dir="state"))
    monkeypatch.setattr(web, "_scan", {"running": True, "result": None, "error": None})

    web._scan_worker()

    assert calls == [30]
    factory = captured["connector_factory"]
    source = SimpleNamespace(id="qq-群", app="qq", target="群", source_type="student_chat",
                             kind="group", lookback_days=14, enabled=True)
    connector = factory(source)
    assert connector.use_device_lock is False
    assert web._scan["current_source"] == {"app": "qq", "target": "群"}
    assert web._scan["running"] is False
    assert web._scan["result"] == {"inserted": 0}
    assert isinstance(web._scan["finished_at"], str)


def test_scan_worker_reports_busy_lock_without_running_cycle(tmp_path, monkeypatch):
    @contextmanager
    def busy_lock(timeout=30):
        yield False

    monkeypatch.setattr(web, "device_lock", busy_lock)
    monkeypatch.setattr(web, "run_cycle", lambda *_args, **_kwargs: pytest.fail("不应启动扫描"))
    monkeypatch.setattr(web, "_scan", {"running": True, "result": None, "error": None})

    web._scan_worker()

    assert "设备锁被占用" in web._scan["error"]
    assert web._scan["running"] is False


# ── 日程管理：删除 / 修改 / 确认 ──────────────────────────────

def _seed_records(tmp_path):
    records = [
        ResolvedRecord(
            task_name="作业一", course="COMP7503",
            deadline_iso="2026-12-15T23:59:00+08:00", status="uncertain",
            source="QQ / 作业群 (student_chat)", sources=["QQ / 作业群 (student_chat)"],
            confidence=0.4, resolution_note="来源冲突",
        ),
        ResolvedRecord(
            task_name="作业二", course=None,
            deadline_iso="2026-12-20T23:59:00+08:00", status="confirmed",
            source="微信 / 课程群 (student_chat)", sources=["微信 / 课程群 (student_chat)"],
            confidence=0.95, resolution_note="单一来源",
        ),
    ]
    out = tmp_path / "output"
    export_outputs(records, out)
    return out


def _data_json(out):
    return json.loads((out / "data.json").read_text(encoding="utf-8"))


def _calendar_payload(out):
    html = (out / "calendar.html").read_text(encoding="utf-8")
    match = re.search(
        r'<script id="payload" type="application/json">(.*?)</script>', html, re.S,
    )
    assert match
    return json.loads(match.group(1))


def _ics_events(out):
    calendar = Calendar.from_ical((out / "deadlines.ics").read_bytes())
    return [item for item in calendar.walk() if item.name == "VEVENT"]


def _overrides(tmp_path):
    return json.loads((tmp_path / "state" / "record_overrides.json").read_text(encoding="utf-8"))


def _uncertain(client):
    return next(r for r in client.get("/api/ddl").json["records"]
                if r["status"] == "uncertain")


def test_confirm_uncertain_record_updates_all_outputs(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    out = _seed_records(tmp_path)
    target = _uncertain(client)
    assert len(_ics_events(out)) == 1  # 只有已确认记录进入日历

    response = client.patch(f"/api/ddl/records/{target['id']}", json={"status": "confirmed"})

    assert response.status_code == 200
    updated = next(r for r in response.json["records"] if r["id"] == target["id"])
    assert updated["status"] == "confirmed"
    assert next(r for r in _data_json(out)["records"] if r["id"] == target["id"])["status"] == "confirmed"
    events = _ics_events(out)
    assert len(events) == 2
    assert any("作业一" in str(event.get("SUMMARY")) for event in events)
    calendar_records = {r["id"]: r for r in _calendar_payload(out)["records"]}
    assert calendar_records[target["id"]]["status"] == "confirmed"
    assert _overrides(tmp_path)["edits"][target["id"]]["status"] == "confirmed"


def test_edit_uncertain_record_then_confirm(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    out = _seed_records(tmp_path)
    target = _uncertain(client)

    edited = client.patch(f"/api/ddl/records/{target['id']}", json={
        "task_name": "作业一（改）", "course": "COMP7503", "deadline": "2026-12-16T18:00",
    })
    assert edited.status_code == 200
    item = next(r for r in edited.json["records"] if r["id"] == target["id"])
    assert item["task_name"] == "作业一（改）"
    assert item["deadline"] == "2026-12-16T18:00:00+08:00"
    assert item["status"] == "uncertain"
    assert all("作业一（改）" not in str(event.get("SUMMARY")) for event in _ics_events(out))

    confirmed = client.patch(f"/api/ddl/records/{target['id']}", json={"status": "confirmed"})
    assert confirmed.status_code == 200
    event = next(e for e in _ics_events(out) if "作业一（改）" in str(e.get("SUMMARY")))
    assert event.decoded("DTSTART").astimezone(TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-16 18:00"
    calendar_record = next(r for r in _calendar_payload(out)["records"] if r["id"] == target["id"])
    assert calendar_record["task_name"] == "作业一（改）"


def test_delete_record_removes_from_data_json_ics_and_calendar(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    out = _seed_records(tmp_path)
    target = next(r for r in client.get("/api/ddl").json["records"]
                  if r["status"] == "confirmed")

    response = client.delete(f"/api/ddl/records/{target['id']}")

    assert response.status_code == 200
    assert all(r["id"] != target["id"] for r in response.json["records"])
    assert all(r["id"] != target["id"] for r in _data_json(out)["records"])
    assert all(target["task_name"] not in str(event.get("SUMMARY")) for event in _ics_events(out))
    assert all(r["id"] != target["id"] for r in _calendar_payload(out)["records"])
    assert target["id"] in _overrides(tmp_path)["deleted"]


def test_only_uncertain_records_can_be_modified(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    _seed_records(tmp_path)
    confirmed = next(r for r in client.get("/api/ddl").json["records"]
                     if r["status"] == "confirmed")

    response = client.patch(f"/api/ddl/records/{confirmed['id']}", json={"task_name": "改名"})

    assert response.status_code == 400
    assert "待确认" in response.json["error"]


def test_confirm_without_deadline_is_rejected(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    export_outputs([ResolvedRecord(
        task_name="待补时间", course=None, deadline_iso=None, status="uncertain",
        source="QQ / 作业群 (student_chat)", sources=["QQ / 作业群 (student_chat)"],
    )], tmp_path / "output")
    target = _uncertain(client)

    response = client.patch(f"/api/ddl/records/{target['id']}", json={"status": "confirmed"})

    assert response.status_code == 400
    assert "截止时间" in response.json["error"]


def test_record_write_rejected_while_scan_running(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    _seed_records(tmp_path)
    target = _uncertain(client)
    web._scan.update(running=True)

    assert client.patch(f"/api/ddl/records/{target['id']}", json={"status": "confirmed"}).status_code == 409
    assert client.delete(f"/api/ddl/records/{target['id']}").status_code == 409


def test_overrides_survive_rescan(tmp_path):
    deleted = ResolvedRecord(
        task_name="删掉的作业", course=None, deadline_iso="2026-12-10T23:59:00+08:00",
        status="confirmed", source="QQ / 群", sources=["QQ / 群"],
    )
    edited = ResolvedRecord(
        task_name="待确认作业", course=None, deadline_iso="2026-12-11T23:59:00+08:00",
        status="uncertain", source="QQ / 群", sources=["QQ / 群"],
    )
    deleted_id, edited_id = record_identity(deleted), record_identity(edited)
    overrides = {
        "version": 1,
        "deleted": [deleted_id],
        "edits": {edited_id: {"task_name": "已确认作业", "course": "COMP7503",
                              "deadline": "2026-12-12T12:00:00+08:00", "status": "confirmed"}},
    }

    result = apply_overrides([deleted, edited], overrides)

    assert [record.record_id for record in result] == [edited_id]
    assert result[0].task_name == "已确认作业"
    assert result[0].course == "COMP7503"
    assert result[0].deadline_iso == "2026-12-12T12:00:00+08:00"
    assert result[0].status == "confirmed"


def test_page_has_record_management_section(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    html = client.get("/ddl").get_data(as_text=True)

    assert "日程管理" in html
    assert 'id="records"' in html
    assert 'id="records-refresh"' in html
    assert "确认" in html
