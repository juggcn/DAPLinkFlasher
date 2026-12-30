# ProbeFlasher（Rust + probe-rs + egui 原生版）

轻量、高稳定性的原生单文件单片机烧录工具，基于 Rust、`probe-rs` 与 `egui`（`eframe`）构建。

## 相比 Python 版的核心优势
- **多探针原生支持**：DAPLink（CMSIS-DAP v1 HID / v2 WinUSB）、ST-Link V2/V3、J-Link、WCH-Link、FTDI。
- **海量芯片开箱即用**：内置 `probe-rs` 官方 **3,000+ 型号**，支持关键字秒搜和「自动识别芯片」。
- **界面一键导入 Keil `.pack`**：直接拖入或选择 `.pack` / `.zip` / 已解压目录，自动调用 `target-gen` 解析 `.pdsc` + `.FLM` 并校验后持久化保存在 `user_packs/`。
- **极速与高稳定**：
  - 智能跳过未变更扇区（`preverify`）、写入校验（`verify`）、擦写前软复位停机；
  - 连接模式支持「自动回退（常规 → Under-Reset + 降速）」；
  - 写入异常时自动多级降速并切换单缓冲兼容模式重试。
- **实用进阶功能**：
  - **回读备份**、**仅擦除**、**复位运行**；
  - **SWD RTT 实时日志**（免接串口线看单片机输出）；
  - **产线连续自动烧录**（自动检测板卡接入 → 自动擦写校验 → PASS/FAIL 计数与平均耗时）。
- **单文件秒开**：无 Python 运行时、无 WebView2 依赖、不解压临时目录。

## 编译运行

### Windows（MSVC）
```powershell
cd rust-flasher
cargo build --release
# 产物：target\release\probe-flasher.exe
```

### Linux（Ubuntu / Debian）
```bash
sudo apt-get install -y pkg-config libudev-dev libusb-1.0-0-dev
cd rust-flasher
cargo build --release
# 产物：target/release/probe-flasher
```

## 运行单元测试
```bash
cd rust-flasher
cargo test
```
