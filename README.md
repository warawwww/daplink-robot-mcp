# DAPLink Robot MCP

通过本机的 MCP 客户端或命令行检查 Rust 固件。工具从 ELF 的调试信息中解析变量类型和地址，使用 SWD 读取运行状态，支持连续录制、CAN 报文 RAM 快照和 defmt RTT 日志。

当前支持 **STM32H723** 的指定内存布局、CMSIS-DAP 探针和提供 `status --json` 的 DAPLink Switch。默认只浏览本机文件。启动服务不会自动连接 USB。

## 五分钟离线试用

需要 Python 3.13、uv，以及支持 `thumbv7em-none-eabihf` 的 Rust 工具链。以下 PowerShell 命令在仓库根目录执行。`examples/cart.rs` 只为演示和测试生成带调试信息的 ELF，**请勿烧录**。

```powershell
uv sync --locked
rustup target add thumbv7em-none-eabihf
New-Item -ItemType Directory -Force firmware/release | Out-Null
rustc --edition=2021 --target thumbv7em-none-eabihf -C debuginfo=2 -C link-arg=-Texamples/layout.ld examples/cart.rs -o firmware/release/cart.elf
```

使用随仓库提供的示例配置。`inventory`、`search` 和 `describe` 只解析本地文件。`--demo` 使用合成内存，响应中的 `source` 为 `simulation`。

```powershell
$cli = ".\.venv\Scripts\robot-dap.exe"
& $cli --config robot.example.toml inventory
& $cli --config robot.example.toml --board cart search "rpm"
& $cli --config robot.example.toml --board cart describe DRIVE
& $cli --config robot.example.toml --demo --board cart read DRIVE.speed_rpm COUNT
& $cli --config robot.example.toml --demo --board cart record --preset motion --duration-s 2
```

录制启动时会立即返回第一帧，结束时输出统计和 JSONL 路径。文件保存在配置文件旁边的 `captures/`，可按 Ctrl+C 提前结束。模拟数据主要为零。实际读数需要 `--live`。

## 连接 MCP 客户端

使用 stdio。将下列路径替换为实际的绝对路径。示例采用离线模拟模式。

```json
{
  "mcpServers": {
    "daplink_robot": {
      "command": "D:/tools/daplink-robot-mcp/.venv/Scripts/robot-dap-mcp.exe",
      "args": ["--demo", "--config", "D:/tools/daplink-robot-mcp/robot.example.toml"]
    }
  }
}
```

| 目的 | MCP 工具 | CLI 命令 |
| --- | --- | --- |
| 查看板名、构建、哈希与预设 | `inventory` | `inventory` |
| 查找静态变量、类型和数组长度 | `search_symbols`、`describe_type` | `search`、`describe` |
| 枚举探针、查看配置、核对固件 | `list_probes`、`switch_status`、`identify_firmware` | `probes`、`route`、`identify` |
| 按路径读取，或短时采集 2 至 30 帧 | `read_variables`、`capture` | `read`、`capture` |
| 复用同一条已验证的连接 | `connect`、`disconnect` | 同一 MCP 进程内使用 |
| 连续采集和回看 | `start_recording`、`get_latest`、`get_history`、`stop_recording` | `record` |
| 查看 CAN 槽位、旁读 RTT | `inspect_can`、`read_rtt` | `can`、`rtt` |
| 显式消费 RTT 日志，仅限 live | `consume_rtt` | `consume-rtt` |

同一会话中可直接调用以下工具。第一帧确认录制已开始。读取历史只访问主机缓存。

```text
start_recording(board="cart", preset="motion", interval_ms=33, duration_s=30)
get_latest()
get_history(seconds=2, limit=70)
stop_recording()
```

- 录制支持 1 至 24 个字段、20 至 2000 ms 的目标采样间隔和 0.1 至 600 秒的时长。`actual_hz` 和 `max_gap_ms` 描述主机采样。判断控制周期需要查看固件自身的时间戳或计数器。
- 本机缓存最近 3000 帧，单次回看最多返回 300 行。记录文件逐帧保存。`get_history` 的 `columns` 对应 `rows` 每一列，`truncated` 标明窗口是否截断。
- 直接开录会在结束后释放探针。显式 `connect` 可预热连接，停止录制后仍可复用，空闲 60 秒自动释放。切换目标、烧录、调试或消费 RTT 前先 `disconnect`。

## 接入自己的固件

将 `robot.example.toml` 复制为 `robot.local.toml`。用自己可信的 ELF 替换示例，保留符号表和 DWARF。仅扫描 `elf_root` 及其 `release`、`debug` 子目录，根目录文件视为 release。文件名去掉可选的 `.elf` 扩展名后作为板名。

1. 将 `switch` 配置为 DAPLink Switch 可执行文件路径，运行 `robot-dap --live probes` 获取序列号和已保存的无线 ID。多探针时设置 `serial`。
2. 在 `[routes]` 将实际 8 位十六进制 ID 映射到板名。也可以使用 `"auto"` 在不超过 64 份候选构建中匹配。没有内置地址映射。
3. 调用 `identify_firmware` 核对实际构建。更换无线 ID 或撤销切换后，等写入并校验完成，提醒操作者重新插拔电脑端 DAPLink，确认后再核对。Switch 显示的是保存的地址。
4. 通过 `search_symbols` 查找 `readable=true` 的完整路径，使用 `describe_type` 检查类型和数组大小。将 `board`、`profile`、`elf_sha256` 和 `paths` 一起传给读取工具。固件更新后重新搜索。
5. 可在 `[presets.cart]` 这样的表中为常用字段组命名。预设会列出 `unavailable_paths` 并继续记录可读列，全部缺失时拒绝开录。手动指定的路径会逐项严格校验。

## 使用边界

- 只支持带固定地址的 32 位小端 ARM Rust 静态对象和内联标量。业务变量需位于 128 KiB DTCM 内。不会跟随目标指针。枚举分支未激活时返回 `null`。Flash 取样匹配只能辅助确认构建。
- 工具不提供烧录、复位、停核、修改无线 ID 或任意地址读写。连接会访问调试端口和 MEM-AP。SWD 占用总线，多个字段的读数也有时间差。每次传输最多 128 字节，连续读取按约 4 KiB/s 节流。请勿与其他烧录或调试工具共用探针。
- CAN 工具按指定 STM32H7 FDCAN RAM 布局读取槽位，只展示每帧前 8 个载荷字节。旧槽位可能残留，不能用快照统计总线帧率。
- RTT 需要先执行 `cargo build --locked --release --manifest-path decoder/Cargo.toml`。`read_rtt` 仅旁读新增内容。`consume_rtt` 需要明确板名和完整 ELF 哈希，限已验证的单上行 defmt rzCOBS 布局。它**会写入目标 RAM 中的 RTT 读指针**，释放已解码数据占用的空间。其他客户端将无法再次读取这些帧。
- 配置、设备标识、固件、日志和采集数据可能包含敏感信息。将它们保存在本机，提交前检查暂存区。MCP 客户端可见工具返回的数据。

## 开发与测试

```powershell
uv sync --locked
cargo build --release --locked --manifest-path decoder/Cargo.toml
cargo fmt --manifest-path decoder/Cargo.toml --check
cargo clippy --release --locked --manifest-path decoder/Cargo.toml --all-targets -- -D warnings
uv run ruff check
uv run ruff format --check
uv run python -m pytest -q
```

测试在临时目录编译两种版本的示例固件，通过模拟探针检查布局变化、固件匹配、会话释放、录制和 RTT 指针校验。缺少 ARM 编译目标或 Rust 解码器时，相应测试会跳过。测试无需连接任何设备。
