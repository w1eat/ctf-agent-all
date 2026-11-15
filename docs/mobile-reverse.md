# 移动逆向工具链

沙箱提供 JADX、Apktool、Androguard、aapt、zipalign、apksigner、Unicorn、Ghidra、radare2、ADB、Frida 客户端和 mitmproxy。完整清单与可用性检查见 `ctf-tools-check --json`；修改 Dockerfile 或依赖后，通过 `uv run python tools/build_sandbox.py` 重建并验收镜像。

离线分析还提供 `dexdump`、`baksmali`、`smali`、`enjarify` 和 Qiling。`enjarify` 可把 DEX/APK 转成 JAR；`baksmali disassemble classes.dex -o out` 和 `smali assemble out -o rebuilt.dex` 可直接查看、重建 DEX。Qiling 使用隔离环境：命令行入口为 `qltool`，Python 脚本使用 `qiling-python script.py`，避免覆盖主环境的 Unicorn 和 angr。沙箱自检验证 ARM64 指令执行，但 Qiling 模拟完整可执行文件可能需要对应 rootfs；本镜像不保证包含 Android rootfs 或模拟 Android 应用。

unidbg 0.9.9 位于 `/opt/unidbg`，用于离线模拟 Android JNI 和 ARM/ARM64 Native 库；使用 `unidbg-mvn` 可调用隔离的 Java 8 和预置 Maven 仓库，默认 Java 21 不变。上游示例位于 `/opt/unidbg/unidbg-android/src/test/`。具体题目仍需按目标库提供调用入口并补齐未实现的 JNI 或系统行为；不是所有 APK 都能直接运行。构建阶段固定 unidbg 源码提交，Maven 依赖在构建时下载。

| 场景 | 入口和限制 |
| --- | --- |
| Android 静态分析 | JADX 反编译 DEX；Apktool 读取资源和 Smali；Androguard 可脚本化解析。 |
| APK Native/JNI | MCP 网关保留 APK，并在安全展开限额内单独发现 `classes*.dex` 和 `lib/**/*.so`，用各自文件 ID 交给 JADX 或 IDA；IDA 为可选外部服务。 |
| APK 修改 | Apktool 构建后用 zipalign 对齐，再用 apksigner 签名、校验；自检使用临时测试密钥，不保证原签名校验题目可以重签运行。 |
| ARM64 算法分析 | Unicorn 自检执行一条 ARM64 指令；实际调用 JNI/系统库仍需补齐加载器和运行环境。QEMU user mode 不是 Android 模拟器。 |
| 设备动态分析 | 必须另行配置设备或模拟器、ADB 通道及与设备匹配的 Frida 服务。自检中的版本检查不证明设备可用。 |
| 网络流量 | mitmdump 可作为受控测试环境代理；HTTPS 分析还依赖设备的代理、证书和目标应用条件。 |
| iOS | 可以解压 IPA 并对 Mach-O 做通用静态分析；未提供完整的 iOS 专项工具和动态设备环境。Flutter、Unity、加壳与混淆也不保证自动覆盖。 |

`sandbox/smoke.py` 使用随项目附带的测试 APK 验证解析、反编译、重建、对齐、签名和签名校验，也执行 ARM64 Unicorn 指令。它不安装 APK，也不连接设备。

需要动态分析时，先由使用者在受控网络中配置设备连接与兼容的 Frida 服务；在实际 Solver 容器内明确指定目标进行只读连通性检查：

```bash
mobile-device-check --serial DEVICE_SERIAL
# Frida 的设备 ID 与 ADB 不同时：
mobile-device-check --serial DEVICE_SERIAL --frida-device FRIDA_DEVICE_ID
# 如果使用已配置好的远端 Frida 服务：
mobile-device-check --serial DEVICE_SERIAL --frida-remote HOST:PORT
```

容器中的 ADB 必须能访问选定的设备或 ADB 服务；宿主机能够看到设备不代表容器也能看到。检查只读取 ADB 状态并列出 Frida 进程，不会安装 APK 或自动启动设备端服务。成功仅说明设备与 Frida 列举可用，尚需针对实际题目验证 Hook、安装和抓包。服务监听、端口转发和设备授权应限制在受控网络内。
