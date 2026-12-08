"""聊天阅读滑动：保持约一屏位移，只加慢拖；不影响 QQ/列表/回最新。"""

from __future__ import annotations

import screen_agent
from memory import TaskMemory

TASK = "打开微信，进入群聊后向上翻阅最近 14 天的消息，记录所有截止时间"


def _agent(wechat: bool = True):
    agent = object.__new__(screen_agent.ScreenAgent)
    agent.tree_unsupported = wechat
    agent._last_image_meta = {"orig_size": [1080, 2374]}
    return agent


def _swipe(y: int = 712, y2: int = 1709) -> dict:
    return {
        "action_type": "swipe",
        "x": 540, "y": y, "x2": 540, "y2": y2,
        "description": "向上翻阅更早消息",
    }


def _frame(messages, y: int = 712, y2: int = 1709) -> dict:
    return {
        "action_type": "swipe",
        "action": {"action_type": "swipe", "x": 540, "y": y, "x2": 540, "y2": y2},
        "observation": "聊天记录",
        "observation_messages": messages,
    }


def test_wechat_chat_reading_keeps_full_screen_distance_with_slow_duration():
    out = _agent()._guard_chat_scroll_step(_swipe(), TaskMemory(TASK))

    assert out["chat_scroll_step"] is True
    assert (out["y"], out["y2"]) == (712, 1709)
    assert out["y2"] - out["y"] == 997
    assert out["duration"] >= 0.5
    assert (out["x"], out["x2"]) == (540, 540)


def test_small_older_swipe_is_normalized_to_full_distance():
    out = _agent()._guard_chat_scroll_step(_swipe(y=1000, y2=1400), TaskMemory(TASK))

    assert (out["y"], out["y2"]) == (712, 1709)
    assert out["duration"] >= 0.5


def test_reverse_swipe_is_left_untouched():
    newer = _swipe(y=1709, y2=712)

    assert _agent()._guard_chat_scroll_step(newer, TaskMemory(TASK)) is newer


def test_qq_and_non_lookback_tasks_are_not_rewritten():
    action = _swipe()

    assert _agent(wechat=False)._guard_chat_scroll_step(action, TaskMemory(TASK)) is action
    no_window = TaskMemory("打开微信，进入群聊读出消息")
    assert _agent()._guard_chat_scroll_step(action, no_window) is action


def test_overlapping_frames_are_not_treated_as_top():
    """相邻两帧消息有重叠但不完全相同，不能误判到顶。"""
    first = _frame([
        {"time": "", "body": "消息 A"},
        {"time": "", "body": "消息 B"},
        {"time": "", "body": "消息 C"},
    ])
    second = _frame([
        {"time": "", "body": "消息 B"},
        {"time": "", "body": "消息 C"},
        {"time": "", "body": "消息 D"},
    ])
    memory = TaskMemory(TASK)
    memory.steps.extend([first, second])

    assert _agent()._window_pending(memory) is True


def test_newer_direction_swipes_do_not_count_as_top_evidence():
    """同样的消息，如果两步都是向下回最新，不能当作已到顶。"""
    messages = [{"time": "", "body": "同一屏"}]
    first = _frame(messages, y=1709, y2=712)
    second = _frame(messages, y=1709, y2=712)
    memory = TaskMemory(TASK)
    memory.steps.extend([first, second])

    assert _agent()._window_pending(memory) is True
