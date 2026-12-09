# 无尽冬日 MuMu 助手

面向 MuMu Player 的 Windows 桌面助手。使用 MuMu 渲染 IPC 读取画面、点击、滑动和发送按键及文本。ADB 用于绑定实例和读取 Android 状态。

## 下载和使用

1. 在 Windows 10 或 11 的 64 位系统上启动 MuMu Player，并为目标实例启用 ADB。
2. 从 [GitHub Releases](https://github.com/eistinlandfrank/wujindongri-mumu-assistant/releases/latest) 获取 `WJDRMuMuAssistant_vX.Y.Z_Portable.exe`。双击即可启动，首次运行会校验并解压到本机用户目录。使用便携版无需安装 Python。
3. 在顶部选择手机。通过「多手机窗口」分别打开其他账号的窗口。任务、配置和日志按账号隔离。
4. 从左侧选择任务。顶部「停止当前」只停止当前窗口，**F8** 停止所有助手窗口中的任务并取消尚未开始的预约。左下角的太阳、月亮和「系统」分别切换全局浅色、深色和跟随 Windows。
5. 从 6.0.0 起，助手在启动后及每小时检查已批准的稳定版。侧栏出现「关于与安全 · 有更新」时，可进入该页下载并自动校验便携包。等当前任务结束后，双击新版便携包即可使用，账号配置沿用本机用户目录。旧版用户需要先手动下载支持更新的版本。

## 功能

- **Root 管理**。顶部「Root 管理」列出国服和国际服等已发现安装下的实例，包括已关机的实例。可选一台、多台或全选，开启或关闭 Root。助手逐台回读保存结果，运行中的实例需重启后生效。

- **巨兽集结**。按账号设置等级、兵种数量、同时集结数和体力预算。只有识别到当前编组、目标和队列状态时才执行对应操作。
- **每日任务、联盟帮助和联盟红包**。按当前游戏页面确认可执行步骤。遇到未知界面时，按流程等待复核或停止输入。
- **堡垒跑联盟**。按站保存联盟和目标信息，支持定时启动。也可用[堡垒路线脚本](scripts/fortress_route.md)进行预演。
- **备战积分**。导入 Excel 或 CSV、读取榜单、保存快照并比较变动。比较依赖可唯一匹配的国家和昵称，保存前应核对识别结果。
- **正中靶心**。在所选账号的游戏内打开活动，再从助手左侧选择「正中靶心」，填写总轮数并选 ×1 或 ×5。每个盘面计一轮，待续局计入总数。助手核对开局票价、结算和剩余券数，达到轮数后自动停止。
- **定时启动与任务编排**。为已绑定账号安排单次启动，或编辑可复用操作。预约到点时，电脑、游戏和对应助手窗口须保持运行。

## 源码运行和构建

```powershell
python -m pip install -r requirements.txt
python src/wjdr_mumu_assistant_qt.py
```

在源码启动命令后加 `--device <ADB序列号>` 可指定在线实例。查找实现可参考[代码模块索引](docs/code-map.md)。识图命令见[快速识图工具](docs/fast-vision.md)。

### 盛宴殿堂自动赴宴

在 MuMu 助手左侧点「盛宴殿堂」，选中账号并进入能看到宴席图标的野外画面，再点「开始赴宴」。页面显示出征次数、运行记录及通过 OCR 读取的倒计时。数字短暂被遮挡时，页面基于上次读数标注「估算」。

也可使用命令行启动。用多开器编号替换下方的 `2`。

```powershell
python -B -X utf8 scripts/run_banquet.py --index 2
```

脚本点开宴席红点，确认餐桌后点击「用餐」，并检查特殊行军或「已用餐」回执。每次确认出征后复查红点，有红点就继续下一桌。暂时没有红点时继续监看，直到宴会倒计时结束。按 `Ctrl+C` 可提前停止，加 `--observe` 可查看当前红点和倒计时。

### 巨熊集结自动补队

在活动开始后运行以下命令，将实例名换成 MuMu 多开器中的名称。可重复传入 `--account` 同时运行多个已登录的账号。

```powershell
python scripts/run_bear_rallies.py --account "实例 A" --account "实例 B"
```

脚本边翻联盟战争列表边识别巨熊集结，在当前画面符合条件的绿色加号中随机选择，按盾 1%、矛 1%、射 98% 出征。有空位就继续补，满队后在野外等回兵。每 5 分钟重新统计本轮出征次数，补队根据游戏显示的剩余空位执行。若出征回执无法确认，脚本暂停该账号并保留记录，其他账号继续。

默认活动在北京时间 21:00 结束，20:55 停止派兵。可用 `--event-end HH:MM` 指定当场结束时间。加 `--status` 只查看账号状态。按 **Ctrl+C** 停止脚本。

自开再补队时，用 `--mumu-index` 选实例，通过 `--own-formation` 指定游戏里已保存的编组名。至少提供 7 个不同的 `--captain`，首次可加 `--save-config` 保存到本账号。之后在熊坑开放时，从城镇或野外运行 `--combined`。以下是 21:35 结束的场次示例。

```powershell
python scripts/run_bear_rallies.py --mumu-index 2 --combined --event-end 21:35
```

脚本从「联盟 → 联盟领地 → 特殊建筑」定位狩猎陷阱，选择 5 分钟并通过 OCR 核对自开编组。自发集结单独记账。按名单补队时只向下滚到联盟战争列表底部，停在那里等最下面的集结。按已提交的出征计数，满队时回野外核对。最早一队倒计时归零后提高野外队列核对频率，一确认空位就打开红色集结列表。本场结束前 5 分钟停止派兵。

要随机上车，可用 `--random-captains` 代替车头名单。随机模式每屏先识别绿色加号，当前屏幕没有可上的集结才向下滚，到底后停住。`--join-formation "上车"` 会按 OCR 选中名为「上车」的已保存编组，使用该编组的配置出征。特殊集结倒计时归零后，先等特殊队列腾空并续开，再处理普通补位。

```powershell
python scripts/run_bear_rallies.py --account "实例 A" --own-formation "攻熊" --join-formation "上车" --random-captains
```

### 定时领取体力补给

在「定时启动」选择「领取体力补给」并确认绑定账号。预约只执行一次；账号忙时最多等 5 分钟。流程仅处理「丰盛的招待」免费领取行，并在领取后核对体力到账。F8 可取消尚未启动的预约。

### 版本与交付命名

应用版本按 `MAJOR.MINOR.PATCH`。源码分支使用 `main`，发布标签使用 `vX.Y.Z`，便携附件使用 `WJDRMuMuAssistant_vX.Y.Z_Portable.exe`。每个交付版本记录 Git 提交和 SHA-256。已有交付版本的包固定保存，新交付内容使用新版本号。候选构建用版本、构建时间和提交号标记暂存路径。

### 编译便携版

编译便携版需要 PyInstaller 和 Windows .NET Framework 的 C# 编译器。在仓库目录执行以下命令。

```powershell
python -m pip install pyinstaller
$version = [regex]::Match((Get-Content src/wjdr_backend.py -Raw), '(?m)^APP_VERSION = "(\d+\.\d+\.\d+)"').Groups[1].Value
$build = "work/builds/v$version/$(Get-Date -Format 'yyyyMMdd-HHmmss-fff')-$(git rev-parse --short=8 HEAD)"
.\packaging\build_release.ps1 -OutputRoot $build
.\packaging\build_portable.ps1 -OutputRoot $build -SkipRuntime
```

暂存结果为 `$build/WJDRMuMuAssistant_vX.Y.Z_Portable.exe`。升级版本号时同步修改 `src/wjdr_backend.py` 的 `APP_VERSION` 和 `packaging/version_info.txt`。封装会校验运行目录的版本、代码和素材。

## 批准稳定版推送

在 GitHub Releases 为对应提交创建草稿或预发行版，并上传验收过的同名便携包。测试期间保持草稿或预发行状态。运行以下命令核对本地文件和 GitHub 附件的大小与 SHA-256，路径换成这一版的实际便携包路径。

```powershell
.\packaging\promote_stable.ps1 -Portable .\release\WJDRMuMuAssistant_vX.Y.Z_Portable.exe
```

确定该版本可推送给所有用户时，在同一命令后加 `-Publish`。脚本会把便携附件标记为 `WJDR Stable`，然后发布为 GitHub Latest。客户端只从这个入口提示更新。推送生效后，支持更新的旧客户端将在下次检查时显示提醒。
