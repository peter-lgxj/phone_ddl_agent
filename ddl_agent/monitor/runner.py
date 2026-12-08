"""单轮监控：增量抓取 → 抽取新消息 → 复用旧候选 → 冲突解决 → 写文档与导出。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ..connectors.base import SourceError
from ..dedupe import Deduplicator
from ..factory import build_components
from ..llm.client import UsageTracker
from ..models import DeadlineCandidate, ResolvedRecord
from ..settings import TZ
from ..writer.xlsx_writer import XlsxWriter
from ..output import PhoneCalendarWriter, export_outputs
from ..records import OVERRIDES_FILENAME, apply_overrides, load_overrides
from .config import MonitorConfig, MonitorSource, source_display_name
from .cursor import (
    CandidateStore,
    CursorStore,
    MessageStore,
    _atomic_write_text,
    backfill_correction_flags,
)
from .sources import MobileAppSource


@dataclass
class CycleResult:
    cycle_id: str
    started_at: str
    finished_at: str
    engine: str
    sources: list[dict] = field(default_factory=list)
    records: list[ResolvedRecord] = field(default_factory=list)
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    write_ok: bool = False
    outputs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    llm: dict = field(default_factory=dict)
    status: str = "ok"
    sources_ok: int = 0

    def to_dict(self) -> dict:
        return {
            "cycle_id": self.cycle_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "engine": self.engine,
            "status": self.status,
            "sources_ok": self.sources_ok,
            "sources": self.sources,
            "inserted": self.inserted,
            "updated": self.updated,
            "skipped": self.skipped,
            "write_ok": self.write_ok,
            "outputs": self.outputs,
            "errors": self.errors,
            "llm": self.llm,
            "records": [
                {
                    "task_name": record.task_name,
                    "course": record.course,
                    "deadline": record.deadline_iso,
                    "status": record.status,
                    "superseded_by": record.superseded_by,
                    "conflicts": record.conflicts,
                }
                for record in self.records
            ],
        }


def run_cycle(config: MonitorConfig, config_path: str | Path | None = None,
              connector_factory=None, engine: str = "auto",
              now: datetime | None = None,
              out_dir: str | Path | None = None,
              state_dir: str | Path | None = None,
              tracker: UsageTracker | None = None,
              should_stop=None) -> CycleResult:
    started = now or datetime.now(TZ)
    cycle_id = started.strftime("%Y%m%dT%H%M%S")
    out = Path(out_dir or config.output_dir)
    state = Path(state_dir or config.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)

    tracker = tracker or UsageTracker()
    usage_before = tracker.snapshot()
    components = build_components(engine, tracker)

    cursors = CursorStore(state / "cursors.json")
    message_store = MessageStore(state / "messages.jsonl")
    candidate_store = CandidateStore(state / "candidates.jsonl")
    # 旧版状态文件没持久化 is_correction，按消息正文补回，避免「更正」被旧值覆盖
    backfilled = backfill_correction_flags(candidate_store.all(), message_store)
    if backfilled:
        # 回填结果必须落盘，否则每轮都从同一份旧状态重新回填
        candidate_store.rewrite()
        print(f"  ℹ️  回填 {backfilled} 条历史候选的「更正」标记")

    result = CycleResult(
        cycle_id=cycle_id,
        started_at=started.isoformat(timespec="seconds"),
        finished_at=started.isoformat(timespec="seconds"),
        engine=components["engine"],
    )

    for source in config.sources:
        if not source.enabled:
            continue
        if should_stop is not None and should_stop():
            # 用户点了「终止」：不再开新来源；已读完的候选留到下一轮
            result.status = "cancelled"
            break
        try:
            entry = _sync_source(
                source, connector_factory, components["extractor"], now=started,
                cursors=cursors, messages=message_store, candidates=candidate_store,
                errors=result.errors,
            )
        except Exception as exc:  # noqa: BLE001 - 单来源异常不能拖垮整轮
            message = f"{source.id}: {type(exc).__name__}: {exc}"
            result.errors.append(message)
            entry = _failed_entry(source, message)
        result.sources.append(entry)

    if result.status == "cancelled" or (should_stop is not None and should_stop()):
        # 终止轮次不写 xlsx / data.json / calendar.html：半轮数据不覆盖上一轮完整结果
        result.status = "cancelled"
        result.sources_ok = sum(1 for entry in result.sources if entry.get("error") is None)
        result.finished_at = datetime.now(TZ).isoformat(timespec="seconds")
        result.llm = tracker.since(usage_before)
        _write_cycle(out, cycle_id, result)
        return result

    enabled = [source for source in config.sources if source.enabled]
    result.sources_ok = sum(1 for entry in result.sources if entry.get("error") is None)
    if not enabled:
        result.errors.append("没有启用的检索目标")
    if result.sources_ok == 0:
        # 全部来源失败：不写 xlsx / data.json / deadlines.ics / calendar.html，
        # 避免把“空结果”伪装成成功；周期 JSON 仍写出，明确标注 failed。
        result.status = "failed"
        result.write_ok = False
        result.finished_at = datetime.now(TZ).isoformat(timespec="seconds")
        result.llm = tracker.since(usage_before)
        _write_cycle(out, cycle_id, result)
        return result

    # 只处理当前配置里仍存在、且目标未被改名的来源；否则删除/改目标后旧 DDL
    # 还会继续从 candidates.jsonl 里被写进表格和日历。
    candidates = _active_candidates(config, candidate_store, message_store)
    clusters = Deduplicator().cluster(candidates)
    outcome = components["resolver"].resolve(clusters, plan=None, retrieval=None)
    # 人工删除/修改/确认优先于自动解析结果，重扫后仍然生效
    overrides = load_overrides(state / OVERRIDES_FILENAME)
    result.records = apply_overrides(outcome.records, overrides)

    try:
        writer = XlsxWriter(out / "deadlines.xlsx")
        # xlsx 是「读旧表再合并」，不给出有效证据集合时已删来源的旧行会残留
        write_result = writer.upsert(
            result.records,
            timestamp=started,
            keep_evidence_ids={candidate.candidate_id for candidate in candidates},
        )
        result.write_ok = write_result.ok
        result.inserted = write_result.inserted
        result.updated = write_result.updated
        result.skipped = write_result.skipped
        if not write_result.ok:
            result.errors.append(f"写入失败：{write_result.error}")
    except Exception as exc:  # noqa: BLE001 - 写 xlsx 失败仍尽量导出其它产物
        result.write_ok = False
        result.errors.append(f"写入失败：{type(exc).__name__}: {exc}")

    try:
        result.outputs = [str(path) for path in export_outputs(result.records, out, started)]
    except Exception as exc:  # noqa: BLE001
        result.outputs = []
        result.write_ok = False
        result.errors.append(f"导出失败：{type(exc).__name__}: {exc}")

    phone = PhoneCalendarWriter(enabled=config.write_phone_calendar)
    try:
        phone_result = phone.write(result.records)
        if phone_result.get("skipped"):
            result.sources.append({"phone_calendar": phone_result})
    except SourceError as exc:
        result.errors.append(f"手机日历写入未执行：{exc}")

    result.finished_at = datetime.now(TZ).isoformat(timespec="seconds")
    result.llm = tracker.since(usage_before)
    # 歧义来源没有报错，但本轮结果不完整；与来源异常一样标成 partial
    has_ambiguous = any(entry.get("ambiguous") for entry in result.sources)
    result.status = "partial" if (result.errors or has_ambiguous) else "ok"
    _write_cycle(out, cycle_id, result)
    return result


def _active_candidates(config: MonitorConfig, candidates: CandidateStore,
                       messages: MessageStore) -> list[DeadlineCandidate]:
    """只保留仍属于当前启用来源的候选。

    改目标（保留 id）或删除来源后，``candidates.jsonl`` 里的旧候选仍在；
    不过滤会继续把旧 DDL 写进 xlsx / data.json / 日历。判定用消息的来源 id
    加当前展示名双保险：id 没变但目标改名时，旧目标的候选也会被丢弃。
    旧版本只用 target 作 source_name，这里同时接受该兼容写法，升级后不会
    把已有状态一次性清空。
    """
    expected = {
        source.id: (source_display_name(source), source.target)
        for source in config.sources if source.enabled
    }
    display_names = {name for name, _target in expected.values()}
    legacy_names = {target for _name, target in expected.values()}

    kept: list[DeadlineCandidate] = []
    for candidate in candidates.all():
        message = messages.get(candidate.message_id)
        if message is None:
            # 消息库已被清理（例如 reset-cursor）时，仅凭来源名判断
            if candidate.source_name in display_names | legacy_names:
                kept.append(candidate)
            continue
        if message.thread_id is not None:
            names = expected.get(message.thread_id)
            if names is None:
                continue
            if message.source_name and message.source_name not in names:
                continue
        elif message.source_name and message.source_name not in display_names | legacy_names:
            continue
        kept.append(candidate)
    return kept


def _failed_entry(source: MonitorSource, message: str) -> dict:
    """来源级异常也保留一条可审计的来源记录。"""
    return {
        "source_id": source.id,
        "app": source.app,
        "target": source.target,
        "baseline": False,
        "fetched": 0,
        "new_messages": 0,
        "new_candidates": 0,
        "error": message,
        "partial": False,
        "last_status": "error",
        "ambiguous": None,
    }


def _write_cycle(out: Path, cycle_id: str, result: CycleResult) -> None:
    cycles_dir = out / "cycles"
    cycles_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        cycles_dir / f"{cycle_id}.json",
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
    )


def _sync_source(source: MonitorSource, connector_factory, extractor,
                 now: datetime, cursors: CursorStore, messages: MessageStore,
                 candidates: CandidateStore, errors: list[str]) -> dict:
    cursor_before = cursors.get(source.id)
    entry = {
        "source_id": source.id,
        "app": source.app,
        "target": source.target,
        "baseline": not cursor_before.baseline_done,
        "fetched": 0,
        "new_messages": 0,
        "new_candidates": 0,
        "error": None,
        "partial": False,
        "last_status": None,
        "ambiguous": None,
    }

    connector = connector_factory(source) if connector_factory is not None else MobileAppSource(
        source, now=now
    )
    try:
        fetched = connector.fetch()
    except SourceError as exc:
        entry["error"] = str(exc)
        errors.append(f"{source.id}: {exc}")
        return entry

    ambiguous = getattr(connector, "ambiguous", None)
    if ambiguous:
        # 群名没有逐字符一致的候选：不读消息、不当失败，候选交给页面让人选定
        entry["ambiguous"] = ambiguous
        entry["partial"] = True
        entry["last_status"] = "ambiguous"
        return entry

    # 用户配置的时间范围：只保留最近 N 天内的消息；
    # 读屏未解析出发布时间的消息不能按时间丢弃，保留并交给抽取器标记复核
    cutoff = now - timedelta(days=max(1, source.lookback_days))
    fetched = [
        message for message in fetched
        if message.published_at is None or message.published_at >= cutoff
    ]

    entry["partial"] = bool(getattr(connector, "partial", False))
    entry["last_status"] = getattr(connector, "last_status", None)
    entry["fetched"] = len(fetched)
    fresh = messages.add(fetched)
    entry["new_messages"] = len(fresh)

    new_candidates = extractor.extract(fresh, now=now) if fresh else []
    candidates.add(new_candidates)
    entry["new_candidates"] = len(new_candidates)

    if entry["partial"]:
        # 部分结果不能把游标推到本轮：未读到的旧消息下一轮还要能再取
        cursor = cursors.get(source.id)
    else:
        cursor = cursors.advance(source.id, fetched)
    entry["last_timestamp"] = cursor.last_timestamp
    entry["last_message_id"] = cursor.last_message_id
    return entry
