"""时间窗完成条件：必须翻到窗口下界，不能看到一条 DDL 就收工。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import screen_agent
from memory import TaskMemory

TASK = "打开QQ，进入群聊后向上翻阅最近 14 天的消息，记录所有截止时间"


def _agent():
    agent = object.__new__(screen_agent.ScreenAgent)
    agent._observe_valid = True
    return agent


def _memory(steps=None, task: str = TASK) -> TaskMemory:
    memory = TaskMemory(task)
    memory.steps.extend(steps or [])
    return memory


def _step(observation: str, messages=None, action_type: str = "swipe") -> dict:
    step = {
        "action_type": action_type,
        "observation": observation,
        "observation_messages": messages or [],
    }
    if action_type in ("swipe", "scroll"):
        step["action"] = {
            "action_type": action_type, "x": 540, "y": 712, "x2": 540, "y2": 1709,
        }
    return step


def _swipe_step(observation: str, messages, y: int = 712, y2: int = 1709) -> dict:
    step = _step(observation, messages)
    step["action"] = {"action_type": "swipe", "x": 540, "y": y, "x2": 540, "y2": y2}
    return step


def test_guard_rejects_early_finish_and_keeps_read_steps():
    steps = [_step("【操作系统作业一】截止时间已更正", action_type="observe")]
    memory = _memory(steps)
    agent = _agent()

    action = agent._guard_window_completion({"action_type": "finish", "summary": "完成"}, memory)

    assert action["action_type"] == "swipe"
    assert action["window_guard"] is True
    assert action["y"] < action["y2"]  # 手指下移 = 向上翻阅更早消息
    assert memory.steps == steps  # 已读记录不因拒绝收工而丢失


def test_guard_allows_finish_after_message_older_than_window():
    old = (datetime.now() - timedelta(days=20)).strftime("%m月%d日 10:00")
    memory = _memory([_step("继续向上", [{"time": old, "body": "更早的消息"}])])

    action = _agent()._guard_window_completion({"action_type": "finish"}, memory)

    assert action["action_type"] == "finish"


def test_guard_allows_finish_at_chat_top():
    memory = _memory([_step("已到聊天顶部，没有更早消息")])

    action = _agent()._guard_window_completion({"action_type": "finish"}, memory)

    assert action["action_type"] == "finish"


def test_guard_uses_scroll_stall_as_top_evidence():
    memory = _memory([_step("同一屏"), _step("同一屏"), _step("同一屏")])

    assert _agent()._window_pending(memory) is False


def test_scroll_stall_uses_structured_messages_not_status_bar_clock():
    """观察正文每步都带不同的状态栏时间，但消息完全没变 → 仍算到顶。"""
    messages = [{"time": "星期五 23:45", "body": "你邀请如风加入了群聊"}]
    first = _step("[OCR] 01:15 46% 同一屏", messages)
    second = _step("[OCR] 01:16 45% 同一屏", messages)
    third = _step("[OCR] 01:17 44% 同一屏", messages)

    assert _agent()._window_pending(_memory([first, second, third])) is False


def test_scroll_stall_requires_messages_to_stay_identical():
    recent = (datetime.now() - timedelta(days=1)).strftime("%m月%d日")
    older = (datetime.now() - timedelta(days=2)).strftime("%m月%d日")
    first = _step("新消息 A", [{"time": recent, "body": "消息 A"}])
    second = _step("新消息 B", [{"time": older, "body": "消息 B"}])

    assert _agent()._window_pending(_memory([first, second])) is True


def test_no_lookback_task_is_not_guarded():
    memory = _memory([_step("读完了")], task="打开QQ，找到目标群并读出消息")

    action = _agent()._guard_window_completion({"action_type": "finish"}, memory)

    assert action["action_type"] == "finish"


def test_future_deadline_in_text_is_not_window_floor():
    future = (datetime.now() + timedelta(days=20)).strftime("%m月%d日")
    memory = _memory([_step(f"截止时间：{future}")])

    assert _agent()._window_pending(memory) is True


def test_check_task_done_returns_false_without_window_floor():
    memory = _memory([_step("看到一条 DDL", action_type="observe")])
    agent = _agent()

    assert agent._check_task_done(memory) is False


def test_parse_observed_date_formats():
    now = datetime(2026, 11, 24, 12, 0)

    assert screen_agent.ScreenAgent._parse_observed_date("10月20日 10:00", now) == date(2026, 10, 20)
    assert screen_agent.ScreenAgent._parse_observed_date("2026-10-20 10:00", now) == date(2026, 10, 20)
    assert screen_agent.ScreenAgent._parse_observed_date("昨天 12:00", now) == date(2026, 11, 23)
    assert screen_agent.ScreenAgent._parse_observed_date("星期一 09:00", now) == date(2026, 11, 23)
    assert screen_agent.ScreenAgent._parse_observed_date("未显示", now) is None


def test_stalled_reading_finishes_after_two_noop_swipes():
    """三帧一致（后两次上滑都无新内容）→ 直接收工，即使没有更早日期。"""
    today = datetime.now().strftime("%m月%d日 10:00")
    first = _swipe_step(
        "[OCR] 16:40 79% 同一屏",
        [{"time": today, "body": "COMP7505的Assignment 3请在12月15日23:59前交"}],
    )
    second = _swipe_step(
        "[OCR] 16:41 78% 同一屏",
        [{"time": today, "body": "COMP7505 的 Assignment 3 请在 12 月 15 日 23:59 前交"}],
    )
    third = _swipe_step(
        "[OCR] 16:42 77% 同一屏",
        [{"time": today, "body": "COMP7505的Assignment3请在12月15日23:59前交"}],
    )

    action = _agent()._guard_stalled_reading(
        {"action_type": "swipe"}, _memory([first, second, third])
    )

    assert action["action_type"] == "finish"
    assert action["task_done"] is True
    assert action["stalled_guard"] is True
    assert action["summary"]


def test_stalled_reading_finishes_with_two_consistent_frames():
    """两帧一致（一次上滑没有新内容）就收工。"""
    messages = [{"time": "", "body": "同一屏"}]
    memory = _memory([
        _swipe_step("同一屏", messages),
        _swipe_step("同一屏", messages),
    ])
    action = {"action_type": "swipe", "y": 712, "y2": 1709}

    result = _agent()._guard_stalled_reading(action, memory)

    assert result["action_type"] == "finish"
    assert result["stalled_guard"] is True


def test_stall_alone_is_not_explicit_window_floor():
    """三帧一致可以视为到顶，但不能冒充“已看到窗口下界”的显式证据。"""
    messages = [{"time": "", "body": "同一屏"}]
    memory = _memory([
        _swipe_step("同一屏", messages),
        _swipe_step("同一屏", messages),
        _swipe_step("同一屏", messages),
    ])
    agent = _agent()

    assert agent._window_floor_reached(memory, 14) is True
    assert agent._window_floor_reached(memory, 14, include_stall=False) is False


def test_stalled_reading_requires_older_swipe_direction():
    messages = [{"time": "", "body": "同一屏"}]
    memory = _memory([
        _swipe_step("同一屏", messages, y=1709, y2=712),
        _swipe_step("同一屏", messages, y=1709, y2=712),
        _swipe_step("同一屏", messages, y=1709, y2=712),
    ])
    action = {"action_type": "swipe", "y": 1709, "y2": 712}

    assert _agent()._guard_stalled_reading(action, memory) is action


def test_stalled_reading_requires_two_swipes():
    old = (datetime.now() - timedelta(days=20)).strftime("%m月%d日 10:00")
    messages = [{"time": old, "body": "更早的消息"}]
    memory = _memory([
        _step("同一屏", messages, action_type="tap"),
        _swipe_step("同一屏", messages),
    ])
    action = {"action_type": "swipe"}

    assert _agent()._guard_stalled_reading(action, memory) is action


def test_stalled_reading_handles_empty_memory():
    action = {"action_type": "swipe"}

    assert _agent()._guard_stalled_reading(action, _memory()) is action


def test_stalled_reading_does_not_finish_outside_target_group():
    messages = [{"time": "", "body": "同一屏"}]
    steps = [_swipe_step("同一屏", messages) for _ in range(3)]
    for step in steps:
        step["in_target_group"] = False
    action = {"action_type": "swipe"}

    assert _agent()._guard_stalled_reading(action, _memory(steps)) is action


def test_stalled_reading_uses_content_hash_when_ocr_splits_messages(tmp_path):
    """OCR 拆段导致消息签名不同，但三帧内容区完全一致 → 仍能停住。"""
    from PIL import Image

    for number in (1, 2, 3):
        path = tmp_path / f"step_{number:03d}_current.png"
        image = Image.new("RGB", (108, 237), "white")
        image.paste("gray", (0, 0, 108, 10))
        image.save(path)

    steps = []
    for number in range(1, 4):
        step = _swipe_step("同一屏", [{"time": "", "body": f"拆段 {number}"}])
        step["step"] = number
        steps.append(step)
    agent = _agent()
    agent.run_dir = tmp_path

    action = agent._guard_stalled_reading({"action_type": "swipe"}, _memory(steps))

    assert action["action_type"] == "finish"
