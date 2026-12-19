# VoiceRelay · 双语音引擎调度器

在 Windows 上用 **右 Ctrl + 数字小键盘减号**全局切换 **Typeless** 和 **Chatterfly**。两款软件保持运行，各窗口共享当前引擎，两个软件设置页上的快捷键可以完全相同。

| 快捷键 | Typeless | Chatterfly |
|---|---|---|
| 右 Alt | 语音输入 | 语音输入 |
| 右 Alt + 空格 | 随便问 | 指令模式 |
| 右 Shift + 右 Alt | 翻译 | 翻译 |

按一下开始，再按一下结束。结束录音后再切换。高音表示 Typeless，低音表示 Chatterfly。更低的长音表示切换被拒绝。

## 本次更新 · 修复 Typeless 升级后无法切换的问题

### 为什么有提示音，却只能用 Chatterfly？

Typeless 从 2.14 升级到 2.16 后，按右 Ctrl + 数字小键盘减号仍有提示音，但按右 Alt 时只有 Chatterfly 响应。

2.0 版通过文件校验值识别 Typeless 的键盘模块。升级后，文件校验值变了，旧版因此拒绝连接。虽然 Chatterfly 的主程序和语音组件都已连接，路由仍缺少 Typeless 这一端，无法切换。此时听到的是拒绝提示音。

### 新版改进了什么？

- **适配 Typeless 更新。** 遇到新的键盘模块时，先验证数字签名和签名证书，再从运行中的模块定位键盘回调和句柄。只有找到唯一匹配且句柄已就绪，才会接入。兼容的小版本更新无需手动修改校验值。
- **简化切换逻辑。** 快捷键和路由共用同一份引擎状态。按住减号只切换一次，松开后才能再次切换。录音中或按住右 Alt 时仍会阻止切换。
- **改善连接恢复。** 检查连接时遇到临时系统错误，后台会继续重试。三处连接全部恢复后，路由会重新启用已选引擎。
- **修复升级安装问题。** 安装器能处理旧计划任务导出的 XML 编码异常。如果旧进程退出时 Windows 忽略了新任务的启动请求，安装器会重试。
- **记录拒绝原因。** 日志会区分引擎未就绪和录音或按键占用，方便排查切换失败的原因。

### 验证与兼容范围

已在 Windows 上实测 Typeless 2.16.0.153 与 Chatterfly 1.0.0.6539（语音组件 1.0.0.4002）恢复切换。8 项自动化测试通过，覆盖双向切换、长按、模拟断线重连、录音保护和每周恢复等场景。

若 Typeless 更换签名证书、改变键盘回调的注册方式，或 Chatterfly 更新相关模块，仍可能需要重新适配。

## 全局记忆与每周恢复

VoiceRelay 会保存当前引擎，同一周内重启后继续使用。Typeless 额度用完时，手动切到 Chatterfly。每周一 **07:00 UTC**（UTC+8 周一 **15:00**）自动切回 Typeless。如果关机或睡眠错过该时刻，恢复运行后补切。

## 版本与文件

- [main](https://github.com/Eau1o/VoiceRelay/tree/main) 是当前推荐版本，包含 Typeless 2.16 兼容修复。
- [2.0](https://github.com/Eau1o/VoiceRelay/tree/2.0) 保留修复前的 Typeless 与 Chatterfly 版本。
- [1.0](https://github.com/Eau1o/VoiceRelay/tree/1.0) 保留 Typeless 与微信输入法、按应用记忆的旧版。

| 用途 | 主分支文件 |
|---|---|
| 运行和切换 | `main.py`、`engine_gate.py`、`engine_gate.js`、`winapi.py` |
| 引擎记忆、UTC 周期和提示音 | `overrides.py`、`store.py`、`feedback.py` |
| 安装与本机配置 | `install_admin.py`、`requirements.txt`、`config.example.json` |
| 验证 | `test_engine_routing.py` |

## 安装和运行

需要 Windows x64、64 位 Python 3.12。按上表设置两款软件，并开启 Chatterfly 的「快捷键全局可用」。

在项目目录安装依赖并准备本机配置：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath 'config.json')) {
    Copy-Item -LiteralPath 'config.example.json' -Destination 'config.json'
}
```

在 `config.json` 填入两款软件的实际程序路径。Chatterfly 的独立语音组件以高权限运行。从管理员 PowerShell 在项目目录执行以下命令启动或替换正在运行的调度器：

```powershell
.\.venv\Scripts\python.exe main.py --replace
```

用 `.\.venv\Scripts\python.exe main.py --status` 确认双引擎就绪。VoiceRelay 会在三个受支持的键盘回调上启用内存开关，退出时撤销。

三处连接未全部就绪时，按键恢复原有传递，手动切换会被拒绝。此时“本周默认引擎”只代表已保存的选择。安装版日志位于 `C:\Program Files\VoiceRelay\logs\router.log`。检查最近的 `engine_unavailable` 可定位连接失败原因。按键日志中，`switch_denied not_ready` 表示连接未就绪，`switch_denied recording_or_alt` 表示正在录音或按住了右 Alt，`engine_selected` 表示路由已切换。

### 登录自启

下载 [Python 3.12.9 的 Windows embeddable package (64-bit)](https://www.python.org/downloads/release/python-3129/)，用下面的命令构建安装包，替换示例 ZIP 路径：

```powershell
.\.venv\Scripts\python.exe install_admin.py --stage 'C:\Path\To\python-3.12.9-embed-amd64.zip'
```

在管理员 PowerShell 中切到命令输出的安装包目录，运行：

```powershell
.\runtime\python.exe -I -B .\install_admin.py --apply
```

安装器将运行环境放在 `C:\Program Files\VoiceRelay`，为当前 Windows 账户配置管理员登录任务。两个语音软件仍在普通权限下预启动。关闭自启时，在 Windows 计划任务中禁用 `VoiceRelay`，再从管理员 PowerShell 运行 `main.py --uninstall` 停止实例并清除预启动入口。

## 本地数据与验证

`config.json` 保存本机路径，`engine-state.json` 保存当前引擎和 UTC 周期。日志记录连接、切换和耗时。配置、状态、日志、旧版缓存和 Python 环境均由 Git 忽略。VoiceRelay 读取 Windows 的麦克风使用状态判断录音是否结束，语音内容由选中的软件处理。

```powershell
.\.venv\Scripts\python.exe -m unittest -v
```
