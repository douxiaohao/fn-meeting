"""用户显示名注册表（uid → 登录名缓存）。"""

from __future__ import annotations

import json
import threading

from .db import db_connect, kv_get, kv_set
from .tmeet import _tmeet_users

_USER_NAMES_LOCK = threading.RLock()
_USER_NAMES_CACHE: dict[str, str] | None = None

def _valid_user_name(uid: str, name: str) -> bool:
    name = str(name or "").strip()
    uid = str(uid or "").strip()
    if not name or not uid or uid in ("unknown", "local"):
        return False
    return name not in ("未识别用户", "本地调试") and name != ("用户" + uid)

def _user_names() -> dict[str, str]:
    global _USER_NAMES_CACHE
    with _USER_NAMES_LOCK:
        if _USER_NAMES_CACHE is None:
            d: dict[str, str] = {}
            try:
                raw = kv_get("user_names", "")
                obj = json.loads(raw) if raw else {}
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k and v:
                            d[str(k)] = str(v)
            except Exception:  # noqa: BLE001
                d = {}
            _USER_NAMES_CACHE = d
        return dict(_USER_NAMES_CACHE)

def _remember_user_name(uid: str, name: str) -> None:
    """记下 uid -> 登录名；首次见到或改名时落库，并顺手补齐该用户历史会议的空 owner_name。"""
    global _USER_NAMES_CACHE
    uid = str(uid or "").strip()
    name = str(name or "").strip()
    if not _valid_user_name(uid, name):
        return
    with _USER_NAMES_LOCK:
        d = _user_names()
        if d.get(uid) == name:
            return
        d[uid] = name
        _USER_NAMES_CACHE = d
        kv_set("user_names", json.dumps(d, ensure_ascii=False))
    try:
        with db_connect() as conn:
            conn.execute(
                "UPDATE meetings SET owner_name=? WHERE owner_uid=? AND owner_name=''",
                (name, uid))
    except Exception:  # noqa: BLE001
        pass

def _known_user_names() -> dict[str, str]:
    """uid -> 显示名。优先级：登录名注册表 > 腾讯会议昵称 > 会议里留的 owner_name。"""
    names: dict[str, str] = {}
    try:
        with db_connect() as conn:
            for r in conn.execute(
                    "SELECT owner_uid, MAX(owner_name) nm FROM meetings"
                    " WHERE owner_uid<>'' GROUP BY owner_uid"):
                ou = str(r["owner_uid"] or "")
                nm = str(r["nm"] or "").strip()
                if ou and nm and nm != ou and nm != ("用户" + ou):
                    names[ou] = nm
    except Exception:  # noqa: BLE001
        pass
    for k, v in _tmeet_users().items():
        if k and v:
            names[str(k)] = str(v)
    for k, v in _user_names().items():
        if k and v:
            names[str(k)] = str(v)
    return names
