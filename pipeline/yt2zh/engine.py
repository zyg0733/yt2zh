"""引擎管理（契约 v2 §2）：yt-dlp/ffmpeg 状态探测 + 托管更新。

- 版本探测全部走 subprocess（≤5s 超时保护），三个探测（yt-dlp/ffmpeg/
  PyPI latest）并行执行（ThreadPoolExecutor），任何失败静默降级为 null，
  绝不让 GET /engine/status 因环境问题返回 500。PyPI latest 检查带
  10 分钟 TTL 缓存，避免频繁请求。
- managed 判定：yt-dlp 位于 ``MANAGED_BIN_DIR``（~/.yt2zh/bin，App 下载的
  standalone 二进制）或当前解释器环境（sys.prefix）内 → App 托管其更新；
  来自用户 PATH 的为非托管（409 ENGINE_UNMANAGED）。
- 更新策略（审查 B2：公证 bundle 内不可写，uv venv 无 pip）：
  venv 内有 pip 且 yt-dlp 在 sys.prefix 内 → ``pip install -U yt-dlp``；
  否则从 GitHub 下载 standalone 二进制到 MANAGED_BIN_DIR/yt-dlp
  （下载到 tmp 再 os.replace 原子替换，chmod +x，校验大小 >1MB，
  sha256 对照 release 的 SHA2-256SUMS，取不到 sums 则保留原文件并失败；发布环境禁止自更新）。
- 更新在后台线程执行；进度（log 事件）与终态（engine 事件）经
  EngineUpdater 监听器广播，server 层桥接为 SSE（GET /engine/events）。
  任何失败 → 终态 engine 事件 ok=false + 清晰 message。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from yt2zh.errors import StageError
from yt2zh.release_mode import is_bundled
from yt2zh.schemas import utc_now_iso

# yt-dlp 最新版本检查：PyPI JSON API（失败静默降级为 null）
YTDLP_PYPI_JSON_URL = "https://pypi.org/pypi/yt-dlp/json"

# standalone 二进制下载地址（macOS universal）与 sha256 校验清单
YTDLP_STANDALONE_URL = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_macos"
)
YTDLP_SHA256SUMS_URL = (
    "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"
)

# App 托管的二进制目录（公证 bundle 之外的用户态目录，可写）
MANAGED_BIN_DIR = Path.home() / ".yt2zh" / "bin"

# 版本探测子进程超时上限（契约 v2 §2：≤5s）
PROBE_TIMEOUT_SECONDS = 5.0

# pip 更新整体超时（防止挂死；正常更新一分钟内完成）
UPDATE_TIMEOUT_SECONDS = 600.0

# standalone 下载超时与最小合法体积（防止把错误页/截断文件当成二进制）
DOWNLOAD_TIMEOUT_SECONDS = 300.0
MIN_BINARY_BYTES = 1 * 1024 * 1024

# PyPI latest 检查 TTL 缓存（秒）
LATEST_CACHE_TTL_SECONDS = 600.0


def _run_version_probe(cmd: list[str]) -> Optional[str]:
    """跑版本探测命令，返回 stdout（ strip 后）；任何失败返回 None。"""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _under(path: str, base: Path) -> bool:
    """path 解析后是否位于 base 目录内。"""
    try:
        Path(path).resolve().relative_to(base.resolve())
        return True
    except (OSError, ValueError):
        return False


def _is_managed(path: Optional[str]) -> bool:
    """yt-dlp 是否由 App 托管：位于 MANAGED_BIN_DIR 或当前解释器环境内。"""
    if not path or is_bundled():
        return False
    return _under(path, MANAGED_BIN_DIR) or _under(path, Path(sys.prefix))


def _find_ytdlp() -> Optional[str]:
    """定位 yt-dlp：先 PATH，再 MANAGED_BIN_DIR（PATH 未注入时兜底）。"""
    if is_bundled():
        candidate = Path(sys.prefix) / "bin" / "yt-dlp"
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) and _under(str(candidate), Path(sys.prefix)) else None
    path = shutil.which("yt-dlp")
    if path:
        return path
    managed = MANAGED_BIN_DIR / "yt-dlp"
    if managed.is_file() and os.access(managed, os.X_OK):
        return str(managed)
    return None


def ytdlp_info() -> dict:
    """yt-dlp 状态：version/path/managed（探测失败字段为 null）。

    path 如实反映实际位置（PATH 命中或 MANAGED_BIN_DIR 兜底）。
    """
    path = _find_ytdlp()
    version = _run_version_probe([path, "--version"]) if path else None
    result = {"version": version, "path": path, "managed": _is_managed(path)}
    if is_bundled():
        result["update_policy"] = "application_release_only"
    return result


def ffmpeg_info() -> dict:
    """ffmpeg 状态：version/path（ffmpeg -version 首行解析；失败为 null）。"""
    path = shutil.which("ffmpeg")
    version: Optional[str] = None
    if path:
        out = _run_version_probe([path, "-version"])
        if out:
            first_line = out.splitlines()[0] if out.splitlines() else out
            parts = first_line.split()
            # 标准形态："ffmpeg version 7.1 ..."；异常形态兜底整行
            if len(parts) >= 3 and parts[0] == "ffmpeg" and parts[1] == "version":
                version = parts[2]
            else:
                version = first_line
    return {"version": version, "path": path}


def latest_ytdlp_version() -> Optional[str]:
    """PyPI JSON API 查 yt-dlp 最新版本；离线/失败静默降级为 None。"""
    try:
        with urllib.request.urlopen(
            YTDLP_PYPI_JSON_URL, timeout=PROBE_TIMEOUT_SECONDS
        ) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        version = data.get("info", {}).get("version")
        return str(version) if version else None
    except Exception:  # noqa: BLE001 - 版本检查失败不得让端点 500
        return None


# PyPI latest TTL 缓存：只缓存成功结果。
#
# 失败不缓存有两个原因：
# 1) 离线/瞬时网络错误不应让设置页在接下来 10 分钟持续显示“未知”；
# 2) ts=0 是“从未成功检查”的哨兵值，不能在进程启动后的前 TTL 秒内被误判为有效缓存。
_latest_cache: dict = {"ts": 0.0, "value": None}
_latest_cache_lock = threading.Lock()


def _latest_ytdlp_version_cached() -> Optional[str]:
    """latest_ytdlp_version 的 10 分钟 TTL 缓存版（仅缓存成功结果）。"""
    now = time.monotonic()
    with _latest_cache_lock:
        if (
            _latest_cache["ts"] > 0
            and _latest_cache["value"] is not None
            and now - _latest_cache["ts"] < LATEST_CACHE_TTL_SECONDS
        ):
            return _latest_cache["value"]
    value = latest_ytdlp_version()
    if value is not None:
        with _latest_cache_lock:
            _latest_cache["ts"] = time.monotonic()
            _latest_cache["value"] = value
    return value


def _clear_latest_cache() -> None:
    """清空 PyPI 缓存（测试用）。"""
    with _latest_cache_lock:
        _latest_cache["ts"] = 0.0
        _latest_cache["value"] = None


def engine_status() -> dict:
    """GET /engine/status 响应体（契约 v2 §2）。

    三个探测（yt-dlp/ffmpeg/PyPI latest）并行执行：串行最坏 15s，
    并行后上限收敛到单项最慢者（≤5s）。
    """
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="engine-probe") as pool:
        fut_ytdlp = pool.submit(ytdlp_info)
        fut_ffmpeg = pool.submit(ffmpeg_info)
        fut_latest = pool.submit(_latest_ytdlp_version_cached)
        ytdlp = fut_ytdlp.result()
        ffmpeg = fut_ffmpeg.result()
        latest = fut_latest.result()
    available: Optional[bool] = None
    if latest is not None and ytdlp["version"] is not None:
        available = latest != ytdlp["version"]
    return {
        "ytdlp": ytdlp,
        "ffmpeg": ffmpeg,
        "update": {
            "available": available,
            "latest": latest,
            "checked_at": utc_now_iso(),
        },
    }


EmitFn = Callable[[dict], None]


def _pip_available() -> bool:
    """当前解释器环境是否有 pip（uv venv 无 --seed 时没有）。"""
    import importlib.util

    return importlib.util.find_spec("pip") is not None


def _fetch_bytes(url: str, timeout: float = DOWNLOAD_TIMEOUT_SECONDS) -> bytes:
    """下载 URL 全部内容（模块级封装，测试可 monkeypatch）。"""
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


def _expected_sha256(sums_text: str, name: str) -> Optional[str]:
    """从 SHA2-256SUMS 文本中找指定文件的哈希（格式：``<hash>  <name>``）。"""
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            return parts[0].lower()
    return None


def download_managed_binary(emit: EmitFn = lambda e: None) -> Path:
    """从 GitHub 下载 standalone yt-dlp 到 MANAGED_BIN_DIR/yt-dlp。

    原子替换：下载到同目录 tmp 文件 → 校验大小/sha256 → chmod +x →
    os.replace。任何失败抛异常（由 EngineUpdater 转终态 ok=false 事件）。
    """
    _require_writable_engine()
    MANAGED_BIN_DIR.mkdir(parents=True, exist_ok=True)
    dest = MANAGED_BIN_DIR / "yt-dlp"
    emit({"type": "log", "level": "info", "message": "下载 yt-dlp standalone 二进制…"})

    fd, tmp_name = tempfile.mkstemp(
        prefix="yt-dlp.", suffix=".tmp", dir=str(MANAGED_BIN_DIR)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(_fetch_bytes(YTDLP_STANDALONE_URL))
        size = tmp.stat().st_size
        if size <= MIN_BINARY_BYTES:
            raise StageError(
                "ENGINE_UPDATE_FAILED",
                f"下载的 yt-dlp 体积异常（{size}B ≤ 1MB），疑似截断/错误页",
                None,
            )
        # Fail closed: never replace an executable without a complete hash receipt.
        sums = _fetch_bytes(YTDLP_SHA256SUMS_URL, timeout=PROBE_TIMEOUT_SECONDS * 2)
        expected = _expected_sha256(sums.decode("utf-8", "strict"), "yt-dlp_macos")
        if expected is None or len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
            raise StageError("ENGINE_UPDATE_FAILED", "缺少有效 sha256 校验值，保留原引擎", None)
        actual = hashlib.sha256(tmp.read_bytes()).hexdigest()
        if actual != expected:
            raise StageError("ENGINE_UPDATE_FAILED", "下载的 yt-dlp sha256 校验失败，保留原引擎", None)
        tmp.chmod(0o755)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    emit(
        {"type": "log", "level": "info", "message": f"yt-dlp 已安装到 {dest}"}
    )
    return dest


def _require_writable_engine() -> None:
    if is_bundled():
        raise StageError("ENGINE_BUNDLED_READ_ONLY", "内置引擎属于已锁定的应用资源，请更新整个应用；不会修改内置环境或切换用户目录引擎", None)


class EngineUpdater:
    """托管 yt-dlp 更新器：后台线程执行，事件广播给监听器。

    更新策略：venv 内有 pip 且 yt-dlp 在 sys.prefix 内 → pip install -U；
    否则下载 standalone 二进制到 MANAGED_BIN_DIR（见 download_managed_binary）。

    线程安全：_busy 标志由 _lock 保护；start() 在更新进行中抛
    StageError("ENGINE_UPDATE_BUSY")（server 层转 409）。
    缓存最近一次终态事件（last_terminal），供迟到的 SSE 订阅者补发。
    """

    def __init__(self, update_cmd: Optional[list[str]] = None):
        self._lock = threading.Lock()
        self._busy = False
        self._listeners: list[EmitFn] = []
        # 更新命令可注入替换（测试不真跑 pip）
        self._update_cmd = update_cmd or [
            sys.executable, "-m", "pip", "install", "-U", "yt-dlp"
        ]
        self.thread: Optional[threading.Thread] = None
        # 最近一次终态事件（time.time() 时刻, 事件），供 /engine/events 补发
        self._last_terminal: Optional[tuple[float, dict]] = None

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    @property
    def last_terminal(self) -> Optional[tuple[float, dict]]:
        with self._lock:
            return self._last_terminal

    def add_listener(self, fn: EmitFn) -> None:
        self._listeners.append(fn)

    def emit(self, event: dict) -> None:
        if event.get("type") == "engine":
            with self._lock:
                self._last_terminal = (time.time(), event)
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:  # noqa: BLE001 - 监听器异常不影响更新
                pass

    def start(self) -> None:
        """启动异步更新；进行中重复调用抛 ENGINE_UPDATE_BUSY。"""
        _require_writable_engine()
        with self._lock:
            if self._busy:
                raise StageError(
                    "ENGINE_UPDATE_BUSY", "引擎更新正在进行中", None
                )
            self._busy = True
        self.thread = threading.Thread(
            target=self._run, daemon=True, name="engine-update"
        )
        self.thread.start()

    def _pip_update(self) -> None:
        """venv 内 pip 更新；失败抛 StageError。"""
        _require_writable_engine()
        proc = subprocess.run(
            self._update_cmd,
            capture_output=True,
            text=True,
            timeout=UPDATE_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            raise StageError(
                "ENGINE_UPDATE_FAILED",
                f"pip 更新失败（code={proc.returncode}）："
                f"{proc.stderr.strip()[-500:]}",
                None,
            )

    def _run(self) -> None:
        from_version = ytdlp_info()["version"]
        to_version = from_version
        ok = False
        message = ""
        self.emit(
            {"type": "log", "level": "info", "message": "开始更新 yt-dlp…"}
        )
        try:
            _require_writable_engine()
            info = ytdlp_info()
            if (
                info["path"]
                and _under(info["path"], Path(sys.prefix))
                and _pip_available()
            ):
                self._pip_update()
            else:
                # 仅开发环境无 pip：下载 standalone 到用户目录。
                # 已签名应用禁止此分支（上方强制检查）。
                download_managed_binary(self.emit)
            ok = True
            to_version = ytdlp_info()["version"] or from_version
            message = "yt-dlp 更新完成"
        except StageError as e:
            message = e.message
        except Exception as e:  # noqa: BLE001 - 终态事件必须发出
            message = f"引擎更新异常：{e}"
        finally:
            # 终态 emit 先于释放 busy 锁：订阅者先收到终态再看到空闲，
            # 避免「锁已释放但终态未发」的乱序窗口
            # 契约 v2 §4 终态事件：{"type":"engine","ok","from","to","message"}
            self.emit(
                {
                    "type": "engine",
                    "ok": ok,
                    "from": from_version,
                    "to": to_version,
                    "message": message,
                }
            )
            with self._lock:
                self._busy = False
