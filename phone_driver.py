"""驱动选择：默认直接使用 adb_dump，不再尝试 uiautomator2。

``SCREEN_DRIVER`` 取值：
- ``adb_dump``（默认）：直接使用系统 uiautomator dump + screencap
- ``auto``：显式启用时才先试 uiautomator2；未安装或兼容性探测失败时回退 adb_dump
- ``uiautomator2``：强制 u2；失败时给出可执行的错误提示，不静默回退
"""

from __future__ import annotations

import config
from adb_controller import AdbDumpController
from phone_controller import PhoneController, Uiautomator2CompatibilityError

DRIVER_ALIASES = {
    "auto": "auto",
    "uiautomator2": "uiautomator2",
    "u2": "uiautomator2",
    "adb": "adb_dump",
    "adb_dump": "adb_dump",
    "dump": "adb_dump",
}


def resolve_driver_mode(mode: str | None = None) -> str:
    value = (mode if mode is not None else getattr(config, "SCREEN_DRIVER", "adb_dump"))
    key = str(value or "adb_dump").strip().lower().replace("-", "_")
    if key not in DRIVER_ALIASES:
        raise ValueError(
            f"未知的 SCREEN_DRIVER「{value}」，可选：auto / uiautomator2 / adb_dump"
        )
    return DRIVER_ALIASES[key]


def create_phone_controller(locator, mode: str | None = None):
    """按配置创建控制器；默认 adb_dump，只有显式 auto 才尝试 u2 并在失败时回退。"""
    resolved = resolve_driver_mode(mode)
    if resolved == "adb_dump":
        return AdbDumpController(locator)
    if resolved == "uiautomator2":
        try:
            return PhoneController(locator)
        except ImportError as exc:
            raise RuntimeError(
                "SCREEN_DRIVER=uiautomator2 但未安装 uiautomator2："
                "请执行 pip install 'uiautomator2>=3.7.1'，或改用 SCREEN_DRIVER=adb_dump。"
            ) from exc

    try:
        return PhoneController(locator)
    except ImportError as exc:
        # 模块根本没装（ModuleNotFoundError）：和 Android 17 兼容性错误同级处理，
        # 不能让缺依赖把整轮扫描判成失败。
        print("\n  ⚠️  未安装 uiautomator2，使用 adb_dump")
        print(f"      {exc}\n")
        return AdbDumpController(locator)
    except Uiautomator2CompatibilityError as exc:
        print("\n  ⚠️  uiautomator2 不可用，自动回退到 ADB dump 驱动")
        print(f"      {exc}\n")
        return AdbDumpController(locator)
