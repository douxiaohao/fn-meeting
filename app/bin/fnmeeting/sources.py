"""会议来源字典：可在后台维护的来源值、显示名与图标。

来源值存放在 meetings.source / api_tokens.source，显示名与图标集中在这里维护，
后台「来源配置」保存到 kv 表（source_dict），默认值见 DEFAULT_SOURCES。
"""

from __future__ import annotations

import copy
import json

KV_KEY = "source_dict"
MAX_ITEMS = 60
MAX_LEN = 32

# 可选图标（key 与前端 app.js / admin.js 的 ICON_SVGS 一一对应）
# 常用：系统自带线性图标；设备：取自 Lucide（ISC 协议）的设备类图标
ICONS = [
    {"key": "mic", "name": "麦克风", "group": "常用"},
    {"key": "tmeet", "name": "腾讯会议", "group": "常用"},
    {"key": "wave", "name": "声波", "group": "常用"},
    {"key": "doc", "name": "文档", "group": "常用"},
    {"key": "watch", "name": "手表", "group": "常用"},
    {"key": "phone", "name": "手机", "group": "常用"},
    {"key": "shortcut", "name": "快捷指令", "group": "常用"},
    {"key": "desktop", "name": "电脑", "group": "常用"},
    {"key": "robot", "name": "脚本 / 机器人", "group": "常用"},
    {"key": "cloud", "name": "云端", "group": "常用"},
    {"key": "note", "name": "笔记", "group": "常用"},
    {"key": "link", "name": "链接", "group": "常用"},
    {"key": "star", "name": "星标", "group": "常用"},
    {"key": "user", "name": "个人", "group": "常用"},
    {"key": "laptop", "name": "笔记本电脑", "group": "设备"},
    {"key": "tablet", "name": "平板", "group": "设备"},
    {"key": "headset", "name": "耳麦", "group": "设备"},
    {"key": "headphones", "name": "耳机", "group": "设备"},
    {"key": "mic_vocal", "name": "领夹麦", "group": "设备"},
    {"key": "audio_waveform", "name": "音频波形", "group": "设备"},
    {"key": "cassette", "name": "录音带", "group": "设备"},
    {"key": "voicemail", "name": "语音留言", "group": "设备"},
    {"key": "video", "name": "摄像机", "group": "设备"},
    {"key": "camera", "name": "相机", "group": "设备"},
    {"key": "webcam", "name": "摄像头", "group": "设备"},
    {"key": "speaker", "name": "音箱", "group": "设备"},
    {"key": "tv", "name": "电视", "group": "设备"},
    {"key": "radio", "name": "收音机", "group": "设备"},
    {"key": "radio_tower", "name": "电台", "group": "设备"},
    {"key": "podcast", "name": "播客", "group": "设备"},
    {"key": "disc", "name": "唱片", "group": "设备"},
    {"key": "smartphone", "name": "智能手机", "group": "设备"},
    {"key": "dual_phone", "name": "双设备", "group": "设备"},
    {"key": "monitor", "name": "显示器", "group": "设备"},
    {"key": "printer", "name": "打印机", "group": "设备"},
    {"key": "projector", "name": "投影仪", "group": "设备"},
    {"key": "presentation", "name": "演示屏", "group": "设备"},
    {"key": "server", "name": "服务器", "group": "设备"},
    {"key": "hard_drive", "name": "硬盘", "group": "设备"},
    {"key": "usb", "name": "USB", "group": "设备"},
    {"key": "bluetooth", "name": "蓝牙", "group": "设备"},
    {"key": "wifi", "name": "无线网络", "group": "设备"},
    {"key": "router", "name": "路由器", "group": "设备"},
    {"key": "antenna", "name": "天线", "group": "设备"},
    {"key": "cast", "name": "投屏", "group": "设备"},
    {"key": "airplay", "name": "隔空播放", "group": "设备"},
    {"key": "screenshare", "name": "屏幕共享", "group": "设备"},
    {"key": "gamepad", "name": "游戏手柄", "group": "设备"},
    {"key": "keyboard", "name": "键盘", "group": "设备"},
    {"key": "mouse", "name": "鼠标", "group": "设备"},
]
ICON_KEYS = {x["key"] for x in ICONS}

DEFAULT_SOURCES = [
    {"value": "record", "label": "本系统", "icon": "mic"},
    {"value": "tmeet", "label": "腾讯会议", "icon": "tmeet"},
    {"value": "audio", "label": "语音导入", "icon": "wave"},
    {"value": "text", "label": "文本导入", "icon": "doc"},
    {"value": "Apple Watch", "label": "Apple Watch", "icon": "watch"},
    {"value": "iPhone", "label": "iPhone", "icon": "phone"},
]

PRESET_VALUES = [x["value"] for x in DEFAULT_SOURCES]
PRESET_MAP = {x["value"]: x for x in DEFAULT_SOURCES}


def _enforce_presets(items: list[dict]) -> list[dict]:
    """系统预设来源固定在最前，显示名与图标一律以预设为准（不可变更、不可删除）。"""
    out = [copy.deepcopy(x) for x in DEFAULT_SOURCES]
    out.extend(copy.deepcopy(x) for x in items if x["value"] not in PRESET_MAP)
    return out


_CACHE: dict = {"path": None, "items": None}


def _db_path() -> str:
    from .config import DB_PATH
    return str(DB_PATH)


def _clean_item(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    value = str(raw.get("value") or "").strip()
    label = str(raw.get("label") or "").strip() or value
    icon = str(raw.get("icon") or "").strip() or "link"
    if not value:
        return None
    return {"value": value[:MAX_LEN], "label": label[:MAX_LEN], "icon": icon}


def list_sources() -> list[dict]:
    """当前来源字典（按维护顺序）。读取 kv，缺省/损坏时回退内置默认值。"""
    path = _db_path()
    if _CACHE["path"] == path and _CACHE["items"] is not None:
        return copy.deepcopy(_CACHE["items"])
    items = None
    try:
        from . import db
        raw = db.kv_get(KV_KEY, "")
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                data = data.get("items")
            if isinstance(data, list):
                cleaned = [_clean_item(x) for x in data]
                cleaned = [x for x in cleaned if x]
                # 必须保留 record，避免历史记录（source 为空归一为 record）失去显示名
                if cleaned and any(x["value"] == "record" for x in cleaned):
                    items = _enforce_presets(cleaned)
    except Exception:  # noqa: BLE001
        items = None
    if not items:
        items = copy.deepcopy(DEFAULT_SOURCES)
    _CACHE["path"] = path
    _CACHE["items"] = items
    return copy.deepcopy(items)


def icon_keys() -> list[dict]:
    return copy.deepcopy(ICONS)


def save_sources(items) -> list[dict]:
    """校验并保存来源字典；返回保存后的列表。参数不合法时抛 ValueError。"""
    if not isinstance(items, list):
        raise ValueError("来源列表格式不正确")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"来源最多 {MAX_ITEMS} 个")
    out: list[dict] = []
    seen: set[str] = set()
    for i, raw in enumerate(items, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"第 {i} 行格式不正确")
        value = str(raw.get("value") or "").strip()
        label = str(raw.get("label") or "").strip()
        icon = str(raw.get("icon") or "").strip() or "link"
        if not value:
            raise ValueError(f"第 {i} 行的来源值不能为空")
        if len(value) > MAX_LEN:
            raise ValueError(f"第 {i} 行的来源值不能超过 {MAX_LEN} 个字符")
        if any(ord(ch) < 32 for ch in value + label):
            raise ValueError(f"第 {i} 行包含不可见控制字符")
        if not label:
            label = value
        if len(label) > MAX_LEN:
            raise ValueError(f"第 {i} 行的显示名不能超过 {MAX_LEN} 个字符")
        if icon not in ICON_KEYS:
            raise ValueError(f"第 {i} 行的图标不存在：{icon}")
        if value in seen:
            raise ValueError(f"来源值重复：{value}")
        seen.add(value)
        out.append({"value": value, "label": label, "icon": icon})
    if not out:
        raise ValueError("至少保留一个来源")
    missing = [x["label"] for x in DEFAULT_SOURCES if x["value"] not in seen]
    if missing:
        raise ValueError("系统预设来源不可删除：" + "、".join(missing))
    # 预设项的显示名与图标不可变更，保存时统一以预设为准
    out = _enforce_presets(out)
    from . import db
    db.kv_set(KV_KEY, json.dumps(out, ensure_ascii=False))
    _CACHE["path"] = _db_path()
    _CACHE["items"] = copy.deepcopy(out)
    return copy.deepcopy(out)


def clear_cache() -> None:
    _CACHE["path"] = None
    _CACHE["items"] = None


def norm_source(value) -> str:
    """把来源值归一到字典里的写法；空值按本系统处理，未知值原样返回。"""
    s = str(value or "").strip()
    if not s:
        return "record"
    items = list_sources()
    for it in items:
        if it["value"] == s:
            return s
    low = s.lower()
    # 兼容旧版本写入的 watch / iphone 等小写写法
    for it in items:
        if it["value"].lower() == low:
            return it["value"]
    if low == "watch":
        return "Apple Watch"
    if low == "iphone":
        return "iPhone"
    return s


def source_label(value) -> str:
    s = norm_source(value)
    for it in list_sources():
        if it["value"] == s:
            return it["label"]
    return s


def source_icon(value) -> str:
    s = norm_source(value)
    for it in list_sources():
        if it["value"] == s:
            return it["icon"]
    return "link"


def find_source(value) -> dict | None:
    s = str(value or "").strip()
    if not s:
        return None
    for it in list_sources():
        if it["value"] == s:
            return it
    low = s.lower()
    for it in list_sources():
        if it["value"].lower() == low:
            return it
    return None
