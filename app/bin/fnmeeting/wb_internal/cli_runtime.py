"""内置 WorkBuddy CLI 网关子进程守护。

职责：
  · 以独立 HOME（DATA_DIR/wb-cli）拉起 `node bin/codebuddy --serve --port <port> --host 127.0.0.1 --auth password`
  · 记住端口与网关密码（runtime.json，0600），下次启动复用仍在运行的网关
  · 后台健康检查 + 异常退出退避重启；应用退出时回收子进程
  · 提供 gw_request()：带网关门禁头访问 127.0.0.1 网关（绕过系统代理）
"""

from __future__ import annotations

import atexit
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from . import paths

_OPENER = build_opener(ProxyHandler({}))
_LOCK = threading.Lock()
_STATE = {
    "proc": None,
    "port": 0,
    "password": "",
    "ready": False,
    "started_at": 0.0,
    "restarts": 0,
    "stopping": False,
    "monitor": None,
    "last_error": "",
}


# ---------------- 基础 HTTP 辅助（本机回环，不走代理） ----------------

def _http_json(method: str, url: str, payload=None, headers: dict | None = None,
               timeout: float = 15.0, raw: bytes | None = None,
               content_type: str | None = None) -> tuple[int, bytes]:
    hdrs = dict(headers or {})
    data = raw
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    if content_type and data is not None:
        hdrs["Content-Type"] = content_type
    req = Request(url, data=data, method=method, headers=hdrs)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except HTTPError as e:
        return e.code, e.read()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _probe(port: int, password: str, timeout: float = 2.0) -> bool:
    if not port or not password:
        return False
    try:
        code, _ = _http_json(
            "GET", f"http://127.0.0.1:{port}/api/v1/health", timeout=timeout,
            headers={"Authorization": f"Bearer {password}", "x-codebuddy-request": "1"})
        return code == 200
    except Exception:  # noqa: BLE001
        return False


# ---------------- 运行时配置（端口 + 密码） ----------------

def _load_runtime() -> dict:
    try:
        d = json.loads(paths.runtime_file().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_runtime(port: int, password: str) -> None:
    try:
        f = paths.runtime_file()
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"port": port, "password": password}), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(f)
    except OSError as e:
        print(f"[wb-cli] 保存 runtime.json 失败: {e}", flush=True)


# ---------------- 子进程管理 ----------------

def _child_env(node_bin: str) -> dict:
    env = {
        "PATH": os.path.dirname(node_bin) + os.pathsep + (os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(paths.data_dir()),
        "TZ": os.environ.get("TZ", "Asia/Shanghai"),
        "LANG": "C.UTF-8",
        "CODEBUDDY_FORCE_LITE_WB_BUNDLE": "1",
        "CODEBUDDY_DISABLE_COMPILE_CACHE": "1",
        "CODEBUDDY_GATEWAY_AUTH": "password",
        "CODEBUDDY_GATEWAY_PASSWORD": _STATE["password"],
        "CODEBUDDY_AUDIO_TRANSCRIBE_ENABLED": "1",
    }
    # 云端接口地址允许通过环境覆盖（与 relay 的 WB_ENDPOINT 对应）
    if paths.WB_ENDPOINT != "https://www.workbuddy.cn":
        env["CODEBUDDY_ENDPOINT"] = paths.WB_ENDPOINT
    return env


def _spawn_locked() -> bool:
    cli = paths.cli_dir()
    entry = cli / "bin" / "codebuddy"
    node = paths.find_node()
    if not entry.is_file():
        _STATE["last_error"] = f"未找到内置 CLI：{entry}"
        return False
    if not node:
        _STATE["last_error"] = "未找到 Node.js（需要飞牛 nodejs_v22 依赖）"
        return False
    if not _STATE["password"]:
        _STATE["password"] = secrets.token_hex(16)
    if not _STATE["port"]:
        _STATE["port"] = _free_port()
    _save_runtime(_STATE["port"], _STATE["password"])

    log_path = paths.gateway_log()
    try:
        log_f = open(log_path, "ab")
    except OSError:
        log_f = subprocess.DEVNULL
    cmd = [node, str(entry), "--serve", "--port", str(_STATE["port"]),
           "--host", "127.0.0.1", "--auth", "password"]
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(paths.data_dir()), env=_child_env(node),
            stdin=subprocess.DEVNULL, stdout=log_f, stderr=subprocess.STDOUT,
            start_new_session=True)
    except Exception as e:  # noqa: BLE001
        _STATE["last_error"] = f"启动内置 CLI 失败：{e}"
        return False
    finally:
        if log_f is not subprocess.DEVNULL:
            try:
                log_f.close()
            except OSError:
                pass
    _STATE.update(proc=proc, ready=False, started_at=time.time(), last_error="")
    print(f"[wb-cli] 启动内置 CLI 网关 pid={proc.pid} port={_STATE['port']}", flush=True)
    return True


def _monitor_loop() -> None:
    """后台巡检：网关掉线/进程退出时自动重启（指数退避，最多 30 秒）。"""
    while not _STATE["stopping"]:
        time.sleep(5)
        try:
            with _LOCK:
                if _STATE["stopping"]:
                    break
                proc = _STATE["proc"]
                if proc is not None and proc.poll() is not None:
                    print(f"[wb-cli] 网关进程退出 code={proc.returncode}，准备重启", flush=True)
                    _STATE["proc"] = None
                    _STATE["ready"] = False
                    _STATE["restarts"] += 1
                    delay = min(30.0, 2.0 ** min(_STATE["restarts"], 5))
                    time.sleep(min(delay, 5.0))
                    _spawn_locked()
                elif proc is not None:
                    _STATE["ready"] = _probe(_STATE["port"], _STATE["password"])
        except Exception as e:  # noqa: BLE001
            print(f"[wb-cli] 巡检异常: {e}", flush=True)


def _ensure_monitor_locked() -> None:
    if _STATE["monitor"] is None:
        t = threading.Thread(target=_monitor_loop, name="wb-cli-monitor", daemon=True)
        _STATE["monitor"] = t
        t.start()


def ensure_started(wait: float = 30.0) -> bool:
    """确保内置 CLI 网关已就绪；首次调用会拉起子进程并等待健康检查通过。"""
    with _LOCK:
        if _STATE["stopping"]:
            return False
        if _STATE["ready"] and _probe(_STATE["port"], _STATE["password"], timeout=1.5):
            return True
        if _STATE["proc"] is not None and _STATE["proc"].poll() is None:
            port, pw = _STATE["port"], _STATE["password"]
        else:
            # 优先复用上次仍在运行的网关（例如应用刚重启过）
            rt = _load_runtime()
            old_port, old_pw = int(rt.get("port") or 0), str(rt.get("password") or "")
            if _probe(old_port, old_pw):
                _STATE.update(port=old_port, password=old_pw, ready=True, started_at=time.time())
                return True
            _STATE["port"], _STATE["password"] = 0, ""
            if not _spawn_locked():
                return False
            _ensure_monitor_locked()
            port, pw = _STATE["port"], _STATE["password"]
        deadline = time.time() + max(1.0, wait)
        while time.time() < deadline:
            if _probe(port, pw):
                _STATE["ready"] = True
                _STATE["restarts"] = 0
                _STATE["last_error"] = ""
                return True
            if _STATE["proc"] is not None and _STATE["proc"].poll() is not None:
                _STATE["last_error"] = "内置 CLI 启动后立即退出，详见 logs/wb-cli.log"
                return False
            time.sleep(0.3)
        _STATE["last_error"] = f"内置 CLI 网关 {int(wait)} 秒内未就绪"
        return False


def stop() -> None:
    """应用退出时回收网关子进程。"""
    _STATE["stopping"] = True
    with _LOCK:
        proc = _STATE["proc"]
        _STATE["proc"] = None
        _STATE["ready"] = False
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass


def reset_stopping() -> None:
    """测试用：允许重新拉起。"""
    _STATE["stopping"] = False


atexit.register(stop)


# ---------------- 对外状态与网关请求 ----------------

def status(start: bool = False) -> dict:
    """内置 CLI 运行状态（start=False 时不拉起子进程，只看已有状态与登录态文件）。"""
    ready = False
    if start:
        ready = ensure_started()
    else:
        with _LOCK:
            ready = bool(_STATE["ready"]) or _probe(_STATE["port"], _STATE["password"], timeout=1.0)
            if not ready:
                rt = _load_runtime()
                ready = _probe(int(rt.get("port") or 0), str(rt.get("password") or ""), timeout=1.0)
    return {
        "cli_dir": str(paths.cli_dir()),
        "cli_present": (paths.cli_dir() / "bin" / "codebuddy").is_file(),
        "node": paths.find_node(),
        "gateway_ready": ready,
        "port": _STATE["port"],
        "error": _STATE["last_error"],
    }


def gw_request(method: str, path: str, payload=None, timeout: float = 120.0) -> dict:
    """带网关门禁头请求内置 CLI 网关，返回解析后的 JSON（data 原样保留）。"""
    if not ensure_started():
        raise RuntimeError(_STATE["last_error"] or "内置 WorkBuddy CLI 网关未就绪")
    port, pw = _STATE["port"], _STATE["password"]
    url = f"http://127.0.0.1:{port}{path}"
    try:
        code, body = _http_json(method, url, payload=payload, timeout=timeout, headers={
            "Authorization": f"Bearer {pw}", "x-codebuddy-request": "1"})
    except URLError as e:
        raise RuntimeError(f"连不上内置 WorkBuddy CLI 网关：{getattr(e, 'reason', e)}") from e
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text) if text else {}
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"内置 WorkBuddy CLI 网关返回非 JSON（HTTP {code}）：{text[:200]}") from e
    if code >= 400:
        msg = ""
        if isinstance(data, dict):
            msg = str(data.get("message") or data.get("error") or data.get("detail") or "")
        raise RuntimeError(f"内置 WorkBuddy CLI 网关 HTTP {code}：{msg or text[:200]}")
    return data if isinstance(data, dict) else {"data": data}
