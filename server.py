import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pyaudiowpatch as pyaudio
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

VIRTUAL_ADAPTER_KEYWORDS = (
    "vmware",
    "vmnet",
    "radmin",
    "meta",
    "wintun",
    "tun",
    "tap",
    "virtual",
    "hyper-v",
    "vethernet",
    "loopback",
    "bluetooth",
    "docker",
    "wsl",
    "zerotier",
    "tailscale",
    "hamachi",
)


def _is_private_lan_ip(ip: str) -> bool:
    parts = ip.split(".")
    if len(parts) != 4:
        return False
    try:
        a, b, c, d = (int(x) for x in parts)
    except ValueError:
        return False
    if a == 127 or (a == 169 and b == 254):
        return False
    if a == 192 and b == 168:
        return True
    if a == 10:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    return False


def get_lan_ips() -> list[str]:
    """Return local IPv4 addresses, prioritizing real LAN adapters over virtual ones."""
    primary: list[str] = []
    secondary: list[str] = []
    seen: set[str] = set()

    # Try PowerShell to get adapter names alongside IPs so virtual adapters are deprioritized
    if os.name == "nt":
        try:
            ps_cmd = (
                "Get-NetIPAddress -AddressFamily IPv4 | "
                "Where-Object { $_.IPAddress -ne '127.0.0.1' -and $_.IPAddress -notlike '169.254.*' } | "
                "Select-Object InterfaceAlias, IPAddress | ConvertTo-Json -Compress"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                if isinstance(data, dict):
                    data = [data]
                for item in data:
                    alias = str(item.get("InterfaceAlias", "")).lower()
                    ip = str(item.get("IPAddress", "")).strip()
                    if not ip or ip in seen:
                        continue
                    is_virtual = any(k in alias for k in VIRTUAL_ADAPTER_KEYWORDS)
                    if _is_private_lan_ip(ip) and not is_virtual:
                        primary.append(ip)
                        seen.add(ip)
                    elif _is_private_lan_ip(ip):
                        secondary.append(ip)
                        seen.add(ip)
        except Exception:
            pass

    # Fallback via socket.getaddrinfo
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip in seen or not _is_private_lan_ip(ip):
                continue
            seen.add(ip)
            # Deprioritize typical host-only .1 addresses if we already have real ones
            if ip.endswith(".1") and primary:
                secondary.append(ip)
            elif not ip.endswith(".1"):
                primary.append(ip)
            else:
                secondary.append(ip)
    except Exception:
        pass

    return primary if primary else secondary


class ClientBroadcaster:
    def __init__(self, max_queue_size: int = 8) -> None:
        self._clients: set[asyncio.Queue[Any]] = set()
        self._max_queue_size = max_queue_size

    def register(self) -> asyncio.Queue[Any]:
        q: asyncio.Queue[Any] = asyncio.Queue(maxsize=self._max_queue_size)
        self._clients.add(q)
        return q

    def unregister(self, q: asyncio.Queue[Any]) -> None:
        self._clients.discard(q)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def publish(self, data: bytes) -> None:
        for q in tuple(self._clients):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                pass

    def broadcast_json(self, payload: dict[str, Any]) -> None:
        for q in tuple(self._clients):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass


class AudioCaptureManager:
    def __init__(self, broadcaster: ClientBroadcaster, chunk_ms: int = 10) -> None:
        self._broadcaster = broadcaster
        self._chunk_ms = max(4, min(50, chunk_ms))
        self._lock = threading.Lock()
        self._pa: Optional[pyaudio.PyAudio] = None
        self._stream: Optional[pyaudio.Stream] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        self.sample_rate: int = 48000
        self.channels: int = 2
        self.native_channels: int = 2
        self.device_index: Optional[int] = None
        self.device_name: str = ""
        self._is_float32: bool = False

    def _ensure_pa(self) -> pyaudio.PyAudio:
        if self._pa is None:
            self._pa = pyaudio.PyAudio()
        return self._pa

    def list_loopback_devices(self) -> list[dict[str, Any]]:
        pa = self._ensure_pa()
        default_name = ""
        try:
            wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_out = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
            default_name = str(default_out.get("name", ""))
        except Exception:
            pass

        devices: list[dict[str, Any]] = []
        for dev in pa.get_loopback_device_info_generator():
            name = str(dev.get("name", ""))
            is_default = False
            if default_name:
                if name == f"{default_name} [Loopback]" or name.startswith(default_name):
                    is_default = True
            devices.append(
                {
                    "index": int(dev["index"]),
                    "name": name,
                    "sampleRate": int(dev["defaultSampleRate"]),
                    "channels": int(min(dev["maxInputChannels"], 2)),
                    "nativeChannels": int(dev["maxInputChannels"]),
                    "isDefault": is_default,
                }
            )
        return devices

    def _resolve_device(self, device_index: Optional[int]) -> dict[str, Any]:
        pa = self._ensure_pa()
        if device_index is not None:
            dev = pa.get_device_info_by_index(device_index)
            if dev.get("maxInputChannels", 0) <= 0:
                raise ValueError(f"设备索引 {device_index} 不支持 loopback 采集")
            return dev

        devices = self.list_loopback_devices()
        if not devices:
            raise RuntimeError("未找到任何 WASAPI Loopback 音频输出设备")

        target = next((d for d in devices if d["isDefault"]), devices[0])
        return pa.get_device_info_by_index(target["index"])

    def _make_callback(self, native_channels: int, is_float32: bool):
        loop = self._loop
        broadcaster = self._broadcaster

        def callback(in_data, frame_count, time_info, status):
            if in_data and loop is not None:
                if is_float32:
                    arr = np.frombuffer(in_data, dtype=np.float32)
                    if native_channels > 2:
                        arr = arr.reshape(-1, native_channels)[:, :2].reshape(-1)
                    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                else:
                    if native_channels > 2:
                        arr = np.frombuffer(in_data, dtype="<i2")
                        pcm = arr.reshape(-1, native_channels)[:, :2].reshape(-1).tobytes()
                    else:
                        pcm = in_data
                loop.call_soon_threadsafe(broadcaster.publish, pcm)
            return (None, pyaudio.paContinue)

        return callback

    def start(self, loop: asyncio.AbstractEventLoop, device_index: Optional[int] = None) -> dict[str, Any]:
        with self._lock:
            self._loop = loop
            return self._start_unlocked(device_index)

    def _start_unlocked(self, device_index: Optional[int] = None) -> dict[str, Any]:
        self._stop_stream_unlocked()
        pa = self._ensure_pa()
        dev = self._resolve_device(device_index)

        rate = int(dev["defaultSampleRate"])
        native_ch = int(dev["maxInputChannels"])
        out_ch = max(1, min(native_ch, 2))
        frames_per_buffer = max(128, int(rate * self._chunk_ms / 1000))

        stream = None
        is_float32 = False
        last_err: Optional[Exception] = None

        for fmt, float_flag in ((pyaudio.paInt16, False), (pyaudio.paFloat32, True)):
            try:
                cb = self._make_callback(native_ch, float_flag)
                stream = pa.open(
                    format=fmt,
                    channels=native_ch,
                    rate=rate,
                    input=True,
                    input_device_index=int(dev["index"]),
                    frames_per_buffer=frames_per_buffer,
                    stream_callback=cb,
                )
                stream.start_stream()
                is_float32 = float_flag
                break
            except OSError as exc:
                last_err = exc
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                    stream = None

        if stream is None:
            raise RuntimeError(f"无法打开 WASAPI Loopback 设备 {dev.get('name')}: {last_err}")

        self._stream = stream
        self._is_float32 = is_float32
        self.sample_rate = rate
        self.native_channels = native_ch
        self.channels = out_ch
        self.device_index = int(dev["index"])
        self.device_name = str(dev["name"])

        return self.config_payload()

    def config_payload(self) -> dict[str, Any]:
        return {
            "type": "config",
            "sampleRate": self.sample_rate,
            "channels": self.channels,
            "deviceIndex": self.device_index,
            "deviceName": self.device_name,
        }

    def switch_device(self, device_index: int) -> dict[str, Any]:
        with self._lock:
            cfg = self._start_unlocked(device_index)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._broadcaster.broadcast_json, cfg)
        return cfg

    def _stop_stream_unlocked(self) -> None:
        if self._stream is not None:
            try:
                if self._stream.is_active():
                    self._stream.stop_stream()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def stop(self) -> None:
        with self._lock:
            self._stop_stream_unlocked()
            if self._pa is not None:
                try:
                    self._pa.terminate()
                except Exception:
                    pass
                self._pa = None


class AdbReverseWatcher:
    def __init__(self, port: int, open_phone: bool = False) -> None:
        self.port = port
        self.open_phone = open_phone
        self.adb_path = shutil.which("adb")
        self.active_serials: list[str] = []
        self._reversed: set[str] = set()
        self._last_reconnect_time: float = -10.0
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()

    async def _run_adb(self, *args: str) -> tuple[int, str]:
        if not self.adb_path:
            return 1, ""
        try:
            env = os.environ.copy()
            env.setdefault("ADB_LIBUSB", "0")
            proc = await asyncio.create_subprocess_exec(
                self.adb_path,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            out = (stdout or b"").decode("utf-8", errors="replace")
            if proc.returncode != 0:
                err = (stderr or b"").decode("utf-8", errors="replace")
                return proc.returncode or 1, err.strip()
            return 0, out.strip()
        except Exception as exc:
            return 1, str(exc)

    async def open_url_on_devices(self, serials: Optional[list[str]] = None) -> dict[str, Any]:
        targets = serials if serials is not None else list(self.active_serials)
        url = f"http://127.0.0.1:{self.port}"
        results: dict[str, bool] = {}
        for serial in targets:
            await self._run_adb("-s", serial, "reverse", f"tcp:{self.port}", f"tcp:{self.port}")
            rc, _ = await self._run_adb(
                "-s",
                serial,
                "shell",
                "am",
                "start",
                "-a",
                "android.intent.action.VIEW",
                "-d",
                url,
            )
            results[serial] = rc == 0
        return {"url": url, "results": results}

    async def _poll_loop(self) -> None:
        url = f"http://127.0.0.1:{self.port}"
        while not self._stop_event.is_set():
            rc, out = await self._run_adb("devices")
            current: list[str] = []
            offline: list[str] = []
            if rc == 0 and out:
                for line in out.splitlines():
                    line = line.strip()
                    if line.endswith("\tdevice"):
                        serial = line.split("\t", 1)[0].strip()
                        if serial and re.match(r"^[^\s]+$", serial):
                            current.append(serial)
                    elif line.endswith("\toffline"):
                        serial = line.split("\t", 1)[0].strip()
                        if serial and re.match(r"^[^\s]+$", serial):
                            offline.append(serial)

            if offline:
                now = asyncio.get_running_loop().time()
                if now - self._last_reconnect_time >= 10.0:
                    self._last_reconnect_time = now
                    print(f"[USB 检测到 offline] 正在自动重连: {', '.join(offline)}")
                    await self._run_adb("reconnect", "offline")

            current_set = set(current)
            # Remove disconnected serials
            self._reversed &= current_set
            self.active_serials = current

            for serial in current:
                if serial not in self._reversed:
                    rev_rc, rev_out = await self._run_adb(
                        "-s", serial, "reverse", f"tcp:{self.port}", f"tcp:{self.port}"
                    )
                    if rev_rc == 0:
                        self._reversed.add(serial)
                        print(f"\n[USB 已连接] 检测到安卓设备: {serial}")
                        print(f"[USB 转发成功] adb reverse tcp:{self.port} tcp:{self.port}")
                        print(f"  -> 请在手机浏览器打开: {url}\n")
                        if self.open_phone:
                            await self._run_adb(
                                "-s",
                                serial,
                                "shell",
                                "am",
                                "start",
                                "-a",
                                "android.intent.action.VIEW",
                                "-d",
                                url,
                            )
                            print(f"  -> 已自动在手机浏览器拉起播放页\n")
                    else:
                        print(f"[USB 转发失败] 设备 {serial}: {rev_out}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

    def start(self) -> None:
        if self.adb_path:
            self._stop_event.clear()
            self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except Exception:
                self._task.cancel()
            self._task = None


class DeviceSwitchRequest(BaseModel):
    index: int


def print_banner(capture: AudioCaptureManager, adb_watcher: AdbReverseWatcher, port: int, lan_ips: list[str]) -> None:
    print("=" * 62)
    print("  电脑 -> 手机 低延迟实时音频串流服务 (免安装手机 App)")
    print("=" * 62)
    print(f"  当前采集设备 : {capture.device_name}")
    print(f"  音频格式     : {capture.sample_rate} Hz / {capture.channels} 声道 / Int16 PCM")
    print("-" * 62)
    print(f"  [方式1 - USB 数据线（推荐，延迟最低）]")
    print(f"    手机浏览器打开 : http://127.0.0.1:{port}")
    if adb_watcher.adb_path:
        print(f"    ADB 自动转发   : 已启用（插上手机并开启 USB 调试后自动生效）")
    else:
        print(f"    ADB 自动转发   : 未检测到 adb，请安装 platform-tools")
    print()
    print(f"  [方式2 - 局域网 Wi-Fi（无线备用）]")
    if lan_ips:
        for ip in lan_ips:
            print(f"    手机浏览器打开 : http://{ip}:{port}")
    else:
        print(f"    未检测到局域网 IPv4 地址")
    print("-" * 62)
    print("  提示: 按 Ctrl+C 可停止服务；如无声音，请在手机网页中切换「电脑音频源」。")
    print("=" * 62, flush=True)


def create_app(device_index: Optional[int], port: int, chunk_ms: int, open_phone: bool) -> FastAPI:
    broadcaster = ClientBroadcaster(max_queue_size=8)
    capture = AudioCaptureManager(broadcaster, chunk_ms=chunk_ms)
    adb_watcher = AdbReverseWatcher(port=port, open_phone=open_phone)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        capture.start(loop, device_index=device_index)
        adb_watcher.start()
        lan_ips = get_lan_ips()
        print_banner(capture, adb_watcher, port, lan_ips)
        try:
            yield
        finally:
            await adb_watcher.stop()
            capture.stop()

    app = FastAPI(title="PC to Phone Audio Streamer", lifespan=lifespan)

    def build_info() -> dict[str, Any]:
        return {
            "sampleRate": capture.sample_rate,
            "channels": capture.channels,
            "deviceIndex": capture.device_index,
            "deviceName": capture.device_name,
            "devices": capture.list_loopback_devices(),
            "adbDevices": list(adb_watcher.active_serials),
            "adbAvailable": bool(adb_watcher.adb_path),
            "lanIps": get_lan_ips(),
            "port": port,
            "clients": broadcaster.client_count,
        }

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/worklet.js")
    async def worklet_js():
        return FileResponse(STATIC_DIR / "worklet.js", media_type="application/javascript")

    @app.get("/api/info")
    async def api_info():
        return build_info()

    @app.post("/api/device")
    async def api_switch_device(req: DeviceSwitchRequest):
        try:
            capture.switch_device(req.index)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return build_info()

    @app.post("/api/adb/open")
    async def api_adb_open():
        if not adb_watcher.adb_path:
            raise HTTPException(status_code=400, detail="未检测到 adb")
        if not adb_watcher.active_serials:
            raise HTTPException(status_code=400, detail="未检测到已连接的 ADB 安卓设备")
        return await adb_watcher.open_url_on_devices()

    @app.websocket("/ws")
    async def ws_audio(ws: WebSocket):
        await ws.accept()
        q = broadcaster.register()
        await ws.send_json(capture.config_payload())

        async def sender() -> None:
            while True:
                item = await q.get()
                if isinstance(item, bytes):
                    await ws.send_bytes(item)
                else:
                    await ws.send_json(item)

        async def receiver() -> None:
            while True:
                text = await ws.receive_text()
                try:
                    msg = json.loads(text)
                except Exception:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "ping":
                    await ws.send_json({"type": "pong", "t": msg.get("t")})

        send_task = asyncio.create_task(sender())
        recv_task = asyncio.create_task(receiver())
        try:
            done, pending = await asyncio.wait(
                {send_task, recv_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        except Exception:
            pass
        finally:
            send_task.cancel()
            recv_task.cancel()
            broadcaster.unregister(q)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Windows PC -> Phone low-latency audio streamer")
    parser.add_argument("--host", default="0.0.0.0", help="绑定地址 (默认 0.0.0.0)")
    parser.add_argument("--port", type=int, default=18765, help="监听端口 (默认 18765)")
    parser.add_argument("--device", type=int, default=None, help="指定 WASAPI loopback 设备索引")
    parser.add_argument("--chunk-ms", type=int, default=10, help="采集回调分块毫秒数 (默认 10)")
    parser.add_argument(
        "--open-phone",
        action="store_true",
        help="检测到 ADB 手机连接时自动在手机浏览器打开播放页",
    )
    args = parser.parse_args()

    app = create_app(
        device_index=args.device,
        port=args.port,
        chunk_ms=args.chunk_ms,
        open_phone=args.open_phone,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
