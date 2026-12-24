"""腾讯会议同步相关的后台接口。"""

from __future__ import annotations

import json
import time
import traceback

from .db import db_connect
from .tmeet import (
    _tmeet_cfg_days,
    tmeet_backfill_start,
    tmeet_login,
    tmeet_login_state,
    tmeet_logout,
    tmeet_ready,
    tmeet_status,
    tmeet_sync,
)
from .users import _known_user_names


class TmeetMixin:
    """腾讯会议同步相关的后台接口。"""

    def _tmeet_status(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        return self._send_json(tmeet_status(uid))

    def _tmeet_login_status(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        return self._send_json(tmeet_login_state(uid))

    def _tmeet_login(self):
        r = self._require_login()
        if not r:
            return
        uid, name, _ = r
        if not tmeet_ready():
            return self._send_json({"detail": "应用内未找到腾讯会议组件，请重装完整安装包"}, 400)
        return self._send_json(tmeet_login(uid, name))

    def _tmeet_logout(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        try:
            res = tmeet_logout(uid)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 500)
        return self._send_json(res)

    def _tmeet_sync(self):
        r = self._require_login()
        if not r:
            return
        uid, name, _ = r
        payload: dict = {}
        ctype = self.headers.get("Content-Type", "")
        if "application/json" in ctype:
            try:
                payload = json.loads(self._read_body() or b"{}")
            except Exception:
                payload = {}
        try:
            days = int(payload.get("days") or _tmeet_cfg_days())
        except (TypeError, ValueError):
            days = _tmeet_cfg_days()
        start_day = str(payload.get("start") or "").strip()
        end_day = str(payload.get("end") or "").strip()
        try:
            res = tmeet_sync(days=days, trigger="manual",
                             uid=uid, name=name, start_day=start_day, end_day=end_day)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 400)
        return self._send_json(res)

    def _tmeet_backfill(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        payload: dict = {}
        if "application/json" in self.headers.get("Content-Type", ""):
            try:
                payload = json.loads(self._read_body() or b"{}")
            except Exception:
                payload = {}
        try:
            res = tmeet_backfill_start(uid, str(payload.get("start") or ""))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 400)
        return self._send_json({"ok": True, "backfill": res})

    def _tmeet_items(self, query: dict):
        r = self._require_login()
        if not r:
            return
        uid, _, admin = r
        try:
            page = max(1, int(str((query.get("page") or ["1"])[0])))
        except ValueError:
            page = 1
        size = 20
        with db_connect() as conn:
            # 腾讯会议页只展示当前登录用户自己账号的同步记录（含失败记录，方便排查授权/额度问题）
            w = (" FROM tmeet_sync t LEFT JOIN meetings m ON m.id=t.local_id"
                 " WHERE t.owner_uid=? OR (t.owner_uid='' AND m.owner_uid=?)")
            total = conn.execute("SELECT COUNT(*) c" + w, (uid, uid)).fetchone()["c"]
            rows = conn.execute(
                "SELECT t.*" + w + " ORDER BY t.synced_at DESC LIMIT ? OFFSET ?",
                (uid, uid, size, (page - 1) * size)).fetchall()
        items = []
        names = _known_user_names()
        for r in rows:
            d = dict(r)
            d["start_date"] = (time.strftime("%Y-%m-%d %H:%M", time.localtime(d["start_ts"]))
                               if d.get("start_ts") else "")
            # 管理员看全部记录时能分清归属；普通用户看到的是自己
            ou = str(d.get("owner_uid") or "")
            d["owner_name"] = names.get(ou, "") or ou
            items.append(d)
        return self._send_json({"total": total, "page": page,
                                "pages": max(1, (total + size - 1) // size),
                                "items": items})
