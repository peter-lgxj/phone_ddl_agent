"""QQ 群定位兜底：规则无结论时的列表滚动 + OCR 精确匹配。"""

from __future__ import annotations

from pathlib import Path

from PIL import Image
import pytest

import rule_policy
import screen_agent
from memory import TaskMemory
from rule_policy import RuleContext

TARGET = "2026 计算机班级群"
DISTRACTOR = "2026 计算机班级二群"

ABSENT_XML = (
    '<hierarchy rotation="0"><node bounds="[0,0][1080,2374]">'
    '<node text="搜索" content-desc="搜索" class="android.widget.TextView" '
    'clickable="true" bounds="[0,0][200,100]" />'
    '<node text="张三" class="android.widget.TextView" clickable="true" '
    'bounds="[0,300][500,400]" />'
    "</node></hierarchy>"
)

VISIBLE_XML = (
    '<hierarchy rotation="0">'
    f'<node text="{TARGET}" class="android.widget.TextView" clickable="true" '
    'bounds="[0,700][500,800]" />'
    f'<node text="{DISTRACTOR}" class="android.widget.TextView" clickable="true" '
    'bounds="[0,900][500,1000]" />'
    "</hierarchy>"
)


def test_qq_without_search_scrolls_list_instead_of_opening_search():
    ctx = RuleContext(
        task=f"打开QQ，滚动列表找到「{TARGET}」", step=1, read_only=True,
        xml=ABSENT_XML, search_allowed=False, list_max_scrolls=8,
    )

    action = rule_policy.decide(ctx)

    assert action is not None
    assert action["action_type"] == "swipe"
    assert action["rule"]["name"] == "list_scroll"
    assert ctx.state["list_scrolls"] == 1


def test_qq_prefers_search_when_target_not_on_first_screen():
    ctx = RuleContext(
        task=f"打开QQ，滚动列表找到「{TARGET}」", step=1, read_only=True,
        xml=ABSENT_XML,
    )

    action = rule_policy.decide(ctx)

    assert action is not None
    assert action["action_type"] == "tap"
    assert action["rule"]["name"] == "search_entry"
    assert ctx.state["search_stage"] == "entry"


def test_qq_list_only_still_opens_visible_exact_group():
    ctx = RuleContext(
        task=f"打开QQ，滚动列表找到「{TARGET}」", step=1, read_only=True,
        xml=VISIBLE_XML,
    )

    action = rule_policy.decide(ctx)

    assert action is not None
    assert action["action_type"] == "tap"
    assert action["rule"]["name"] == "open_group"
    assert (action["x"], action["y"]) == (250, 750)


def test_qq_list_only_stops_after_max_scrolls():
    ctx = RuleContext(
        task=f"打开QQ，滚动列表找到「{TARGET}」", step=1, read_only=True,
        xml=ABSENT_XML, search_allowed=False, list_max_scrolls=2,
    )

    assert rule_policy.decide(ctx)["action_type"] == "swipe"
    assert rule_policy.decide(ctx)["action_type"] == "swipe"
    assert rule_policy.decide(ctx) is None
    assert ctx.state["list_failed"] == "max_scrolls"


class _FakePhone:
    def __init__(self, path: Path):
        self.path = path
        self.taps = []

    def screenshot(self, target):
        Image.new("RGB", (1080, 2374), "white").save(target)
        self.path = Path(target)

    def tap(self, x, y):
        self.taps.append((x, y))


class _FakeOCR:
    def __init__(self, entries):
        self.entries = entries

    def detect_ocr(self, path):
        return self.entries


def _agent(tmp_path, entries):
    agent = object.__new__(screen_agent.ScreenAgent)
    agent.run_dir = tmp_path
    agent.phone = _FakePhone(tmp_path / "shot.png")
    agent.ocr = _FakeOCR(entries)
    agent._ocr_nav_state = {}
    # 单元测试默认不加载 YOLO；需要验证 YOLO 的用例单独打开
    agent._yolo_unavailable = True
    return agent


def test_ocr_list_navigation_ignores_similar_group_name(tmp_path):
    agent = _agent(tmp_path, [
        {"text": "我创建的群聊 10/12", "center": (100, 200)},
        {"text": DISTRACTOR, "center": (400, 900)},
        {"text": TARGET, "center": (400, 1200)},
    ])
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    action = agent._ocr_list_navigate(memory)

    assert action is not None
    assert action["action_type"] == "tap"
    assert action["ocr_list_hit"] is True
    assert (action["x"], action["y"]) == (400, 1200)


def test_ocr_list_navigation_ignores_case_variant_group(tmp_path):
    agent = _agent(tmp_path, [
        {"text": "我创建的群聊 10/12", "center": (100, 200)},
        {"text": "llm小组", "center": (400, 900)},
    ])
    memory = TaskMemory("打开QQ，滚动列表找到「LLM小组」")

    action = agent._ocr_list_navigate(memory)

    # 只有大小写不同的群名不算命中，继续滚动找完全一致的
    assert action is not None
    assert action["action_type"] == "swipe"


def test_ocr_list_navigation_prefers_exact_case_group(tmp_path):
    agent = _agent(tmp_path, [
        {"text": "我创建的群聊 10/12", "center": (100, 200)},
        {"text": "llm小组", "center": (400, 900)},
        {"text": "LLM小组", "center": (400, 1200)},
    ])
    memory = TaskMemory("打开QQ，滚动列表找到「LLM小组」")

    action = agent._ocr_list_navigate(memory)

    assert action["action_type"] == "tap"
    assert (action["x"], action["y"]) == (400, 1200)


def test_ocr_list_navigation_scrolls_when_target_absent(tmp_path):
    agent = _agent(tmp_path, [
        {"text": "我创建的群聊 10/12", "center": (100, 200)},
        {"text": DISTRACTOR, "center": (400, 900)},
        {"text": "文件传输助手", "center": (400, 1200)},
    ])
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    action = agent._ocr_list_navigate(memory)

    assert action is not None
    assert action["action_type"] == "swipe"
    assert action["ocr_list_direction"] == "down"
    assert action["y"] > action["y2"]
    assert agent._ocr_nav_state["scrolls"] == 1


def test_ocr_list_navigation_returns_back_from_chat_page(tmp_path):
    agent = _agent(tmp_path, [
        {"text": "四人小组(5)", "center": (200, 100)},
        {"text": "发送", "center": (900, 2250)},
        {"text": "表情", "center": (800, 2250)},
    ])
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    action = agent._ocr_list_navigate(memory)

    assert action is not None
    assert action["action_type"] == "back"
    assert action["ocr_chat_back"] == 1


def test_ocr_list_navigation_never_scrolls_unknown_screen(tmp_path):
    agent = _agent(tmp_path, [{"text": "设置", "center": (400, 300)}])
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    first = agent._ocr_list_navigate(memory)
    assert first["action_type"] == "wait"
    assert first["ocr_unknown_wait"] == 1
    assert agent._ocr_list_navigate(memory) is None
    assert agent._ocr_nav_state["exhausted"] is True


class _FakeLauncher:
    def __init__(self, package: str = "com.tencent.mm"):
        self.package = package

    def current_package(self) -> str:
        return self.package


# 微信列表页底部 Tab（真机 OCR 实测坐标）；会话页没有「通讯录/发现」。
WECHAT_TABS = [
    {"text": "微信", "center": (137, 2290)},
    {"text": "通讯录", "center": (406, 2291)},
    {"text": "发现", "center": (676, 2290)},
    {"text": "我", "center": (945, 2291)},
]


def _wechat_agent(tmp_path, entries, package="com.tencent.mm"):
    agent = _agent(tmp_path, entries)
    agent.tree_unsupported = True
    agent.launcher = _FakeLauncher(package)
    agent._rule_state = {}
    # 单元测试不加载 YOLO：默认认不出搜索入口，需要时由用例覆盖
    agent._yolo_search_entry = lambda image: None
    return agent


def test_wechat_stale_chat_backs_out_before_reading(tmp_path):
    """微信冷启动会恢复上次会话页；不先退回列表就会把 llm小组 当成目标。"""
    agent = _wechat_agent(tmp_path, [
        {"text": "llm小组(3）", "center": (538, 184)},
        {"text": "我买了这两个", "center": (743, 1949)},
    ])
    memory = TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」")

    action = agent._ocr_list_navigate(memory)

    assert action is not None
    assert action["action_type"] == "back"
    assert action["ocr_chat_back"] == 1


def test_wechat_desktop_is_not_backed_out(tmp_path):
    """前台不是微信时不能盲按返回，避免把 App 或桌面状态弄乱。"""
    agent = _wechat_agent(
        tmp_path, [{"text": "02:52", "center": (122, 71)}],
        package="com.miui.home")

    assert agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」")) is None


def test_wechat_list_taps_exact_case_group(tmp_path):
    agent = _wechat_agent(tmp_path, WECHAT_TABS + [
        {"text": "llm小组", "center": (279, 1807)},
        {"text": "LLM小组", "center": (279, 1207)},
    ])

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action is not None
    assert action["action_type"] == "tap"
    assert action["ocr_list_hit"] is True
    assert (action["x"], action["y"]) == (279, 1207)


def test_wechat_list_never_taps_lowercase_variant(tmp_path):
    agent = _wechat_agent(tmp_path, WECHAT_TABS + [
        {"text": "llm小组", "center": (279, 1807)},
    ])

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action is not None
    assert action["action_type"] == "swipe"
    assert action["ocr_list_direction"] == "down"
    assert agent._ocr_nav_state["variant_names"] == ["llm小组"]


def test_wechat_list_preview_text_is_not_chat_page(tmp_path):
    """列表预览里的「表情/发送」不能把聊天列表判成会话页，否则会连按返回退到桌面。"""
    agent = _wechat_agent(tmp_path, WECHAT_TABS + [
        {"text": "[动画表情]", "center": (700, 900)},
        {"text": "发送", "center": (890, 1600)},
        {"text": "llm小组", "center": (279, 1807)},
    ])

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action["action_type"] == "swipe"
    assert "ocr_chat_back" not in action


def test_wechat_list_without_tabs_waits_instead_of_backing_out(tmp_path):
    """OCR 漏读底部 Tab 时不能盲按返回：先等一帧，仍无法确认就停。"""
    agent = _wechat_agent(tmp_path, [
        {"text": "02:52", "center": (122, 71)},
        {"text": "微信", "center": (137, 186)},
        {"text": "Q", "center": (180, 185)},
        {"text": "+", "center": (1013, 186)},
        {"text": "llm小组", "center": (279, 700)},
    ])
    memory = TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」")

    first = agent._ocr_list_navigate(memory)

    assert first["action_type"] == "wait"
    assert agent._ocr_list_navigate(memory) is None
    assert agent._ocr_nav_state["exhausted"] is True


def test_wechat_search_entry_uses_yolo_when_ocr_has_no_search_text(tmp_path):
    """搜索入口只有图标、OCR 读不到文字时，用 YOLO 找到搜索框再点。"""
    agent = _wechat_agent(tmp_path, WECHAT_TABS + [
        {"text": "文件传输助手", "center": (279, 700)},
    ])
    agent._yolo_search_entry = lambda image: {"center": (549, 194)}

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action["action_type"] == "tap"
    assert (action["x"], action["y"]) == (549, 194)
    assert action["localization_source"] == "yolo"
    assert action["rule"]["name"] == "search_entry"
    assert agent._ocr_nav_state["search_stage"] == "entry"


def test_wechat_search_entry_prefers_ocr_text(tmp_path):
    """微信列表里的「搜索」文字可能来自聊天预览，不能当搜索入口，直接走 YOLO。"""
    agent = _wechat_agent(tmp_path, WECHAT_TABS + [
        {"text": "搜索", "center": (300, 194)},
    ])
    agent._yolo_search_entry = lambda image: {"center": (906, 186)}

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action["action_type"] == "tap"
    assert (action["x"], action["y"]) == (906, 186)
    assert action["localization_source"] == "yolo"


def test_qq_search_entry_prefers_ocr_text(tmp_path):
    """只有 QQ 用一级 OCR 文字「搜索」；此时不调用 YOLO。"""
    agent = _agent(tmp_path, [
        {"text": "搜索", "center": (300, 194)},
        {"text": "我创建的群聊 3/12", "center": (100, 400)},
        {"text": "文件传输助手", "center": (279, 700)},
    ])
    agent.launcher = _FakeLauncher("com.tencent.mobileqq")

    action = agent._ocr_list_navigate(
        TaskMemory("打开QQ。先看首屏消息列表里有没有「LLM小组」"))

    assert action["action_type"] == "tap"
    assert (action["x"], action["y"]) == (300, 194)
    assert action["localization_source"] == "ocr"


def test_qq_ocr_fallback_waits_while_rule_search_is_active(tmp_path):
    """规则正在搜索时，OCR 兜底不能把 QQ 搜索页当残留页退回列表。"""
    agent = _agent(tmp_path, [
        {"text": "取消", "center": (985, 196)},
        {"text": "搜索指定内容", "center": (400, 320)},
        {"text": "最近搜索", "center": (120, 500)},
    ])
    agent._rule_state = {"search_stage": "entry", "search_attempted": True}
    memory = TaskMemory("打开QQ。先看首屏列表里有没有「2026 计算机班级群」")

    first = agent._ocr_list_navigate(memory)
    second = agent._ocr_list_navigate(memory)
    third = agent._ocr_list_navigate(memory)

    assert first["action_type"] == "wait"
    assert second["action_type"] == "wait"
    assert third is None
    assert all(
        (item or {}).get("action_type") != "back" for item in (first, second, third)
    )


class _FakeDetector:
    def __init__(self, boxes):
        self.boxes = boxes

    def detect(self, image, conf=0.2):
        return self.boxes


def _yolo_agent(tmp_path, boxes):
    agent = _agent(tmp_path, [])
    agent._yolo_unavailable = False
    agent._gui_detector = _FakeDetector(boxes)
    image = tmp_path / "shot.png"
    Image.new("RGB", (1080, 2374), "white").save(image)
    return agent, str(image)


def test_yolo_search_entry_prefers_search_icon(tmp_path):
    """两类别权重：search_icon 优先于置信度更高的标题栏 input_box。"""
    agent, image = _yolo_agent(tmp_path, [
        {"class_name": "input_box", "confidence": 0.9, "center": (568, 193),
         "bbox": (271, 149, 870, 236)},
        {"class_name": "search_icon", "confidence": 0.4, "center": (906, 186),
         "bbox": (876, 156, 936, 216)},
    ])

    box = agent._yolo_search_entry(image)

    assert box is not None
    assert box["center"] == (906, 186)


def test_yolo_search_entry_rejects_narrow_title_box(tmp_path):
    """标题栏窄框是误检，宁可不点也不要在标题上白点一次。"""
    agent, image = _yolo_agent(tmp_path, [
        {"class_name": "input_box", "confidence": 0.9, "center": (568, 193),
         "bbox": (271, 149, 870, 236)},
    ])

    assert agent._yolo_search_entry(image) is None


def test_yolo_search_entry_accepts_wide_search_bar(tmp_path):
    agent, image = _yolo_agent(tmp_path, [
        {"class_name": "input_box", "confidence": 0.6, "center": (540, 324),
         "bbox": (40, 280, 1040, 368)},
    ])

    box = agent._yolo_search_entry(image)

    assert box is not None
    assert box["center"] == (540, 324)


def test_wechat_search_entry_timeout_falls_back_to_list_scroll(tmp_path):
    """点了搜索入口但搜索页两次都没出现：放弃搜索，改为列表滚动。"""
    agent = _wechat_agent(tmp_path, WECHAT_TABS + [
        {"text": "文件传输助手", "center": (279, 700)},
    ])
    agent._ocr_nav_state = {"search_stage": "entry"}
    memory = TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」")

    assert agent._ocr_list_navigate(memory)["action_type"] == "wait"
    assert agent._ocr_list_navigate(memory)["action_type"] == "wait"

    action = agent._ocr_list_navigate(memory)

    assert action["action_type"] == "swipe"
    assert agent._ocr_nav_state["search_tried"] is True


def test_wechat_search_page_types_target(tmp_path):
    agent = _wechat_agent(tmp_path, [
        {"text": "取消", "center": (985, 196)},
        {"text": "搜索指定内容", "center": (400, 320)},
    ])

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action["action_type"] == "type"
    assert action["text"] == "LLM小组"
    assert action["search_input"] is True
    assert action["rule"]["name"] == "ocr_search_type"
    assert agent._ocr_nav_state["search_typed"] is True


def test_wechat_search_page_without_cancel_still_types(tmp_path):
    """OCR 漏读「取消」时，正文的「搜索指定内容」同样能证明是搜索页。"""
    agent = _wechat_agent(tmp_path, [
        {"text": "搜索指定内容", "center": (400, 320)},
        {"text": "朋友圈", "center": (200, 500)},
    ])

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action["action_type"] == "type"
    assert action["rule"]["name"] == "ocr_search_type"


def test_wechat_current_search_page_types_target(tmp_path):
    """新版微信搜索页（搜索本地或网络结果 / 最近在搜 / 大家在搜）也要能输入目标。"""
    agent = _wechat_agent(tmp_path, [
        {"text": "搜索本地或网络结果", "center": (540, 190)},
        {"text": "最近在搜", "center": (120, 420)},
        # 真机 OCR 会把「大家在搜」读成「六大家在搜」，按子串仍应命中
        {"text": "六大家在搜", "center": (120, 900)},
    ])

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action["action_type"] == "type"
    assert action["text"] == "LLM小组"
    assert action["search_input"] is True
    assert action["rule"]["name"] == "ocr_search_type"


def test_wechat_current_search_page_top_is_not_chat_title():
    """搜索页顶部的「搜索本地或网络结果」不能当成会话标题。"""
    entries = [
        ("搜索本地或网络结果", {"center": (540, 190)}),
        ("最近在搜", {"center": (120, 420)}),
    ]

    assert screen_agent._wechat_chat_page(entries, 2374) is False


def test_wechat_search_page_taps_exact_result_row(tmp_path):
    """搜索框里的关键词本身不能当成结果行点；只点逐字符一致的群名。"""
    agent = _wechat_agent(tmp_path, [
        {"text": "取消", "center": (985, 196)},
        {"text": "LLM小组", "center": (549, 194)},
        {"text": "llm小组", "center": (300, 600)},
        {"text": "LLM小组", "center": (300, 800)},
    ])

    action = agent._ocr_list_navigate(
        TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」"))

    assert action["action_type"] == "tap"
    assert (action["x"], action["y"]) == (300, 800)
    assert action["ocr_list_hit"] is True


def test_wechat_search_without_result_returns_to_list_and_scrolls(tmp_path):
    agent = _wechat_agent(tmp_path, [
        {"text": "取消", "center": (985, 196)},
        {"text": "LLM小组", "center": (549, 194)},
        {"text": "搜索指定内容", "center": (400, 320)},
    ])
    memory = TaskMemory("打开微信。先看首屏列表里有没有「LLM小组」")

    assert agent._ocr_list_navigate(memory)["action_type"] == "type"
    assert agent._ocr_list_navigate(memory)["action_type"] == "wait"
    assert agent._ocr_list_navigate(memory)["action_type"] == "wait"

    back = agent._ocr_list_navigate(memory)

    assert back["action_type"] == "back"
    assert agent._ocr_nav_state["search_tried"] is True

    agent.ocr.entries = WECHAT_TABS + [
        {"text": "文件传输助手", "center": (279, 700)},
    ]
    action = agent._ocr_list_navigate(memory)

    assert action["action_type"] == "swipe"


class _PagedPhone:
    """按页滚动的假手机：滑动手势会改变当前页，页面图像用于哈希比对。"""

    def __init__(self, pages_count: int, start_page: int = 0):
        self.pages_count = pages_count
        self.page = start_page
        self.taps = []
        self.path: Path | None = None

    def screenshot(self, target):
        color = (20 + self.page * 35, 60, 120)
        Image.new("RGB", (1080, 2374), color).save(target)
        self.path = Path(target)

    def tap(self, x, y):
        self.taps.append((x, y))

    def swipe(self, action: dict) -> None:
        if action["y"] > action["y2"]:      # 手指上移 = 向下翻页
            self.page = min(self.pages_count - 1, self.page + 1)
        else:                               # 手指下移 = 向上翻页
            self.page = max(0, self.page - 1)


class _PagedOCR:
    def __init__(self, phone: _PagedPhone, pages: list[list[dict]]):
        self.phone = phone
        self.pages = pages

    def detect_ocr(self, path):
        return self.pages[self.phone.page]


def _list_page(rows: list[str]) -> list[dict]:
    entries = [{"text": "我创建的群聊 10/12", "center": (100, 200)}]
    entries += [
        {"text": row, "center": (400, 450 + index * 160)}
        for index, row in enumerate(rows)
    ]
    return entries


def _paged_agent(tmp_path, pages, start_page=0):
    phone = _PagedPhone(len(pages), start_page=start_page)
    agent = object.__new__(screen_agent.ScreenAgent)
    agent.run_dir = tmp_path
    agent.phone = phone
    agent.ocr = _PagedOCR(phone, pages)
    agent._ocr_nav_state = {}
    return agent, phone


def _drive_until_done(agent, phone, memory, limit=20):
    actions = []
    for _ in range(limit):
        action = agent._ocr_list_navigate(memory)
        actions.append(action)
        if action["action_type"] == "swipe":
            phone.swipe(action)
        elif action["action_type"] == "tap":
            return actions
    raise AssertionError(f"未在 {limit} 步内命中目标：{actions}")


def test_ocr_list_navigation_finds_target_below_after_scrolling_down(tmp_path):
    pages = [
        _list_page(["群A", "群B"]),
        _list_page(["群C", "群D"]),
        _list_page([TARGET, "群E"]),
    ]
    agent, phone = _paged_agent(tmp_path, pages, start_page=0)
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    actions = _drive_until_done(agent, phone, memory)

    assert actions[-1]["action_type"] == "tap"
    assert actions[-1]["ocr_list_hit"] is True
    directions = [
        action.get("ocr_list_direction")
        for action in actions if action["action_type"] == "swipe"
    ]
    assert directions == ["down", "down"]


def test_ocr_list_navigation_recovers_target_above_multiple_up_scrolls(tmp_path):
    pages = [
        _list_page([TARGET, "群B"]),
        _list_page(["群C", "群D"]),
        _list_page(["群E", "群F"]),
        _list_page(["群G", "群H"]),
    ]
    agent, phone = _paged_agent(tmp_path, pages, start_page=3)
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    actions = _drive_until_done(agent, phone, memory)

    assert actions[-1]["action_type"] == "tap"
    assert actions[-1]["ocr_list_hit"] is True
    directions = [
        action.get("ocr_list_direction")
        for action in actions if action["action_type"] == "swipe"
    ]
    assert "down" in directions and "up" in directions
    first_up = directions.index("up")
    # 方向一旦切到向上找回就锁定，后续不能翻回向下
    assert all(direction == "up" for direction in directions[first_up:])
    assert directions.count("up") >= 3


def test_ocr_list_navigation_fails_at_real_top_without_structural_taps(tmp_path):
    pages = [
        _list_page(["群A", "群B"]),
        _list_page(["群C", "群D"]),
    ]
    agent, phone = _paged_agent(tmp_path, pages, start_page=0)
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    try:
        _drive_until_done(agent, phone, memory)
    except screen_agent.QQListNavigationError as exc:
        message = str(exc)
    else:
        raise AssertionError("到顶后仍未找到目标，应显式失败")

    assert "向上找回失败" in message
    assert "到达顶部" in message
    assert "已向下" in message and "向上" in message
    # 找回期间只滑动，不点任何入口（包括“展示最近不活跃的群”）
    assert phone.taps == []
    assert agent._ocr_nav_state.get("direction") == "up"


def test_ocr_list_navigation_reports_ambiguity_for_case_variant_only(tmp_path):
    pages = [
        _list_page(["llm小组", "群B"]),
        _list_page(["群C", "llm小组"]),
    ]
    agent, phone = _paged_agent(tmp_path, pages, start_page=0)
    memory = TaskMemory("打开QQ，滚动列表找到「LLM小组」")

    with pytest.raises(rule_policy.AmbiguousGroupName) as excinfo:
        _drive_until_done(agent, phone, memory)

    # 翻遍列表只有大小写不同的群：列出候选、不点任何行
    assert "llm小组" in excinfo.value.candidates
    assert phone.taps == []


def test_ocr_list_navigation_never_taps_structural_expander(tmp_path):
    agent = _agent(tmp_path, [
        {"text": "我创建的群聊 10/12", "center": (100, 200)},
        {"text": "展示最近不活跃的群(13)", "center": (332, 2108)},
        {"text": "群A", "center": (400, 600)},
    ])
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    action = agent._ocr_list_navigate(memory)

    assert action is not None
    assert action["action_type"] == "swipe"
    assert agent.phone.taps == []


def test_ocr_list_navigation_finds_target_after_up_scroll(tmp_path):
    agent = _agent(tmp_path, [
        {"text": "我创建的群聊 10/12", "center": (100, 200)},
        {"text": TARGET, "center": (400, 500)},
    ])
    agent._ocr_nav_state = {"direction": "up", "scrolls": 9}
    memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    action = agent._ocr_list_navigate(memory)

    assert action is not None
    assert action["ocr_list_hit"] is True
    assert (action["x"], action["y"]) == (400, 500)


def test_archive_step_refreshes_stale_current_screenshot(tmp_path, monkeypatch):
    """规则/OCR 步没有新截图时，归档必须补拍当前界面，不能复制上一步的旧图。"""
    import os
    import time

    monkeypatch.chdir(tmp_path)
    agent = object.__new__(screen_agent.ScreenAgent)
    agent.run_dir = tmp_path
    agent._step_started = time.time()
    agent._last_step_usage = []
    agent._last_image_meta = None

    class _Phone:
        def screenshot(self, path):
            Path(path).write_bytes(b"FRESH")

    agent.phone = _Phone()
    old = time.time() - 3600
    Path("screen_current.png").write_bytes(b"STALE")
    os.utime("screen_current.png", (old, old))
    Path("screen_observe.png").write_bytes(b"STALE-OBS")
    os.utime("screen_observe.png", (old, old))

    agent._archive_step(1, {"action_type": "tap", "rule": {"name": "open_group"}}, "")

    assert (tmp_path / "step_001_current.png").read_bytes() == b"FRESH"
    assert not (tmp_path / "step_001_observe.png").exists()


def test_update_in_target_group_tracks_entry_and_exit():
    agent = object.__new__(screen_agent.ScreenAgent)
    agent._in_target_group = False
    agent.last_memory = TaskMemory(f"打开QQ，滚动列表找到「{TARGET}」")

    agent._update_in_target_group(
        {"action_type": "tap", "rule": {"name": "open_group"}, "target": TARGET})
    assert agent._in_target_group is True

    agent._update_in_target_group({"action_type": "back"})
    assert agent._in_target_group is False

    agent._update_in_target_group({"action_type": "tap", "target": DISTRACTOR})
    assert agent._in_target_group is False

    agent._update_in_target_group({"action_type": "tap", "target": TARGET})
    assert agent._in_target_group is True

    agent._update_in_target_group({"action_type": "open_app", "app_name": "QQ"})
    assert agent._in_target_group is False


def test_case_variant_model_tap_is_blocked_before_entry():
    """进群前模型按不区分大小写选了另一个群：必须拦下，不能替用户猜。"""
    agent = object.__new__(screen_agent.ScreenAgent)
    agent._in_target_group = False
    memory = TaskMemory("打开微信，进入「LLM小组」读消息")

    assert agent._case_variant_conflict({"target": "llm小组"}, memory) == "llm小组"
    assert agent._case_variant_conflict({"target": "LLM小组"}, memory) == ""


def test_case_variant_tap_allowed_after_entering_group():
    agent = object.__new__(screen_agent.ScreenAgent)
    agent._in_target_group = True
    memory = TaskMemory("打开微信，进入「LLM小组」读消息")

    assert agent._case_variant_conflict({"target": "llm小组"}, memory) == ""


def test_verify_group_entry_rejects_wrong_chat_title():
    """点击记录说进了群，但标题不是目标群：该步观察不得计入来源。"""
    agent = object.__new__(screen_agent.ScreenAgent)
    agent._in_target_group = True
    agent._last_rule_xml = (
        Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "android17"
        / "qq_group_top.xml"
    ).read_text(encoding="utf-8")
    agent.tree_unsupported = False
    memory = TaskMemory(f"打开QQ，进入「{DISTRACTOR}」并读消息")

    assert agent._confirm_group_title(memory) is False
    assert agent._in_target_group is False
    assert agent._title_mismatch == "2026 计算机班级群"


def test_verify_group_entry_accepts_matching_chat_title():
    agent = object.__new__(screen_agent.ScreenAgent)
    agent._in_target_group = True
    agent._last_rule_xml = (
        Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "android17"
        / "qq_group_top.xml"
    ).read_text(encoding="utf-8")
    agent.tree_unsupported = False
    memory = TaskMemory("打开QQ，进入「2026 计算机班级群」并读消息")

    assert agent._confirm_group_title(memory) is True
    assert agent._in_target_group is True
    assert agent._title_mismatch == ""


def test_verify_group_entry_keeps_behavior_when_title_unreadable():
    agent = object.__new__(screen_agent.ScreenAgent)
    agent._in_target_group = True
    agent._last_rule_xml = None
    agent.tree_unsupported = False

    assert agent._confirm_group_title(TaskMemory(f"进入「{TARGET}」")) is True
    assert agent._in_target_group is True


def test_qq_search_type_is_allowed_in_read_only():
    """搜索优先后，QQ 也要能在只读模式下往搜索框输入中文群名。"""
    agent = object.__new__(screen_agent.ScreenAgent)
    agent.read_only = True
    calls = []

    class _Phone:
        def type_text(self, text, allow_search=False):
            calls.append((text, allow_search))

    agent.phone = _Phone()

    action = {
        "action_type": "type", "text": "计算机班级群",
        "search_input": True, "rule": {"name": "search_type"},
    }
    assert agent._execute(action) is False
    assert not action.get("blocked")
    assert calls == [("计算机班级群", True)]


def test_wechat_search_type_is_allowed_in_read_only():
    """微信没有控件树：搜索页（顶层有「取消」）的搜索框输入也要放行。"""
    agent = object.__new__(screen_agent.ScreenAgent)
    agent.read_only = True
    calls = []

    class _Phone:
        def type_text(self, text, allow_search=False):
            calls.append((text, allow_search))

    agent.phone = _Phone()

    action = {
        "action_type": "type", "text": "LLM小组",
        "search_input": True, "rule": {"name": "ocr_search_type"},
    }
    assert agent._execute(action) is False
    assert not action.get("blocked")
    assert calls == [("LLM小组", True)]
