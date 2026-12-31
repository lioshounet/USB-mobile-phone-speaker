# 电脑 → 安卓手机 低延迟实时音频方案

本目录已同时准备好**两套方案**：现成的 **AudioRelay**（支持手机锁屏后台播放）和**本机自研免 App 网页方案**（手机不用装任何软件，浏览器直接听）。

---

## 方案一：AudioRelay（推荐日常 / 锁屏观影）

- **PC 端安装**：可通过 `winget install AsaphaHalifa.AudioRelay` 安装，或前往 [audiorelay.net](https://audiorelay.net) 下载桌面端。
- **使用步骤**：
  1. 在安卓手机上安装 **AudioRelay** App。
  2. 打开手机「设置 → 关于手机 → 连续点击版本号」开启开发者模式，再进入「开发者选项」打开 **USB 调试**。
  3. 用 USB 数据线连接手机和电脑，手机弹窗选择「允许 USB 调试」。
  4. 电脑打开 `AudioRelay`，进入 **Server** 页，选择要发送的声音源（默认是当前扬声器）。
  5. 手机打开 `AudioRelay`，使用 **USB (ADB)** 模式连接电脑；在设置中把缓冲/延迟调到 **低延迟（Low latency）**。
- **优点**：延迟极稳、手机息屏/锁屏也能继续出声、无需开 USB 网络共享、不走手机流量。

---

## 方案二：本机自研免 App 方案（双击即用）

手机**无需安装任何 App**，直接用手机浏览器打开网页即可实时播放电脑系统声音。

### 环境要求与安装
- **系统**：Windows 10 / 11
- **Python**：3.10+
- **依赖安装**：
  ```bat
  pip install -r requirements.txt
  ```
- **USB 模式额外依赖**：Android Platform-Tools（`adb`），并确保已加入系统 `PATH`。

### 1. USB 数据线模式（最稳、延迟最低约 25–50ms）
1. 手机开启「开发者选项 → USB 调试」并插上数据线。
2. 双击本目录的 `启动USB手机音箱.bat`（服务启动后会自动检测手机并执行 `adb reverse tcp:18765 tcp:18765`）。
3. 手机浏览器打开：`http://127.0.0.1:18765`
4. 点击 **「开始播放」**（USB 模式为安全上下文，会自动启用 `AudioWorklet` 低延迟引擎，且支持 **防止息屏**）。

> 小技巧：也可以在终端运行 `python server.py --open-phone`，检测到手机插上后会自动在手机浏览器拉起播放页。

### 2. 局域网 Wi-Fi 模式（无线备用）
1. 确保手机和电脑在同一个路由器/局域网下。
2. 双击 `启动USB手机音箱.bat`，在手机浏览器打开控制台显示的局域网地址（例如 `http://192.168.x.x:18765`）。
3. 如果连不上，请在 Windows 防火墙中允许 `python.exe` 通过「专用网络」。
4. 如遇轻微卡顿，在网页里把目标缓冲延迟调到 **稳定 80ms** 或 **抗抖 150ms**。

### 3. 命令行参数（可选）
```bat
python server.py --port 18765 --chunk-ms 10 --open-phone
```
- `--port`：自定义监听端口（默认 `18765`，避开常见软件占用的 `8765` 端口）
- `--device`：指定 WASAPI Loopback 设备索引
- `--chunk-ms`：采集回调分块毫秒数（默认 `10`）
- `--open-phone`：检测到 ADB 手机连接时自动在手机打开播放页

---

## 常见问题

- **连接成功但没有声音**：在手机网页的 **「电脑音频源」** 下拉框中切换到正在出声的设备（例如 `扬声器 (Realtek High Definition Audio) [Loopback]` 或其他虚拟扬声器设备）。
- **安装 AudioRelay 后电脑扬声器没声**：AudioRelay 安装后会新增并可能默认选中 `Virtual Speakers (Virtual Speakers for AudioRelay)`，不用 AudioRelay 时在 Windows 右下角音量图标里切回 `扬声器 (Realtek High Definition Audio)` 即可。
- **延迟偏高或偶尔爆音**：USB 模式下选 **超低 25ms** 或 **均衡 45ms**；Wi-Fi 模式下选 **稳定 80ms** 或 **抗抖 150ms**。
- **长期插线注意**：旧手机长期满电插 USB 容易鼓包，观影时插着，平时不用建议拔掉数据线。
