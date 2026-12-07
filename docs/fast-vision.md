# WJDR 快速识图工具

`wjdr_fast_vision.py` 是独立的只读排查工具。它把一张截图只转换一次，启动时一次性加载模板，并缓存当前分辨率的缩放结果；同一帧上的模板匹配并行执行。实时模式通过 MuMu IPC 取帧，并使用 ADB 核验所选实例身份。

在源码目录安装 `requirements.txt` 中的依赖后，用系统 Python 运行 `src/wjdr_fast_vision.py`。

MuMu 国内版和国际版都使用 **720 × 1280** 竖屏。早期 1440 × 2560 素材保留采集坐标，匹配和输入按实际画面换算。最低图片相似度为 **0.85**，页面、颜色、像素差和候选分差还会用于区分相似控件。OCR 使用独立的置信度。

## 在助手里看详细操作和识别记录

打开「运行日志」，勾选「详细操作 / 识别」，然后在该窗口复现任务。DEBUG 会记录点击、滑动、按键和文字输入等操作，并区分输入通道返回与游戏画面回执。正中靶心会逐项记录切换倍率、开局、继续射击、开靶、跳过和退出奖励页，也会标明在哪个阶段中止。识别记录包含模板分数、阈值、命中结果和实际调用的 OCR 输出。日志只记录文字输入的长度。分享前请检查识别出的文字。

关闭勾选会停止新增详细记录。任务继续使用原有的识别和操作条件。

## 生成检修包

在「运行日志」勾选「检修模式」，再启动需要复现的任务。该窗口会把操作时序、识图和 OCR、MuMu 原始帧及用到的缓存裁图写入检修包。任务完成或停止后，点「打开检修包」查看 ZIP。压缩包保存在本机日志目录下的 `maintenance` 文件夹，可以检查后手动发送。

`events.jsonl` 是按任务时间排序的记录。用其中的图片序号到 `images.jsonl` 找对应的 PNG。重复的像素画面可共用 PNG，记录里仍有每次抓取或使用的序号。截图和 OCR 可能包含昵称、聊天和游戏状态，分享前请检查。

## 常用命令

从历史截图快速判断联盟科技标签：

```powershell
python src/wjdr_fast_vision.py inspect `
  --image .\samples\game-frame.png `
  --pattern "daily_alliance_tech_.*tab_strip" `
  --top 10
```

MuMu 的 `16416` 在线时，只取一张新鲜画面并批量识别全部每日模板：

```powershell
python src/wjdr_fast_vision.py inspect `
  --device 127.0.0.1:16416 `
  --pattern "^daily_" `
  --top 20 `
  --json-out .\fast-current.json `
  --safe-crop-out .\fast-current-safe.png
```

只排查用户 Word 文档沉淀的仓库、情报和竞技场模板：

```powershell
python src/wjdr_fast_vision.py inspect `
  --device 127.0.0.1:16416 `
  --pattern "^user_doc_" `
  --top 10
```

当前 7 张紧凑文档模板在 `1440×2560` 历史每日页上的批量实测约为 `0.17 秒`。其中竞技场和情报匹配仅用于识别/跳过，不能授权战斗或任意地图节点。

批量检查一个证据目录：

```powershell
python src/wjdr_fast_vision.py corpus `
  --input-dir .\samples `
  --glob "*.png" `
  --pattern "daily_alliance_(tech|sustain)" `
  --json-out .\samples\corpus.json
```

检查两次科技树滑动是否真的移动：

```powershell
python src/wjdr_fast_vision.py diff `
  .\samples\viewport-02-safe.png `
  .\samples\viewport-03-safe.png
```

## 选项

- `--pattern`：正则筛选模板；排查一个功能时应尽量缩小范围。
- `--mode fast`：每张模板只使用由内容视口推导出的精确缩放，适合固定 MuMu 分辨率，也是默认值。
- `--mode robust`：使用与发行助手相近的多尺度容差，适合来源不确定的截图，但速度更慢。
- `--region left,top,right,bottom`：只搜索指定矩形，可显著降低耗时和误匹配。
- 匹配阈值固定为 `0.85`。本工具给出的 `hit` 是排查候选。实际自动化仍须通过页面、颜色完整性、双帧和任务关联检查。
- `--annotated-out`：保存完整标注图，可能包含账号信息，应视为私有证据。
- `--safe-crop-out`：只保存默认中央脱敏区域；如页面中央仍有聊天或名称，应通过 `--safe-relative-box` 收窄。

## 性能原则

旧流程对每张模板重复进行磁盘读取、整屏灰度转换和视口计算。快速工具将这些固定成本提升到“每个进程一次”或“每帧一次”，所以一张图匹配几十张模板时收益最大。

本机对同一张 `1440×2560` 截图批量匹配 72 个每日模板的实测结果：

- 快速工具：`827.921 ms`
- 旧逐模板流程：`13,494.705 ms`
- 提速：`16.3×`
- 新旧流程第一候选均为 `daily_alliance_tech_territory_tab_strip`，分数均为 `1.0`

## 安全边界

- 工具只截图、读图、比对和写本地报告，没有 `tap`、`swipe`、`keyevent` 或其他游戏输入路径。
- `hit` 只用于快速定位候选，不可直接授权点击；发行助手仍需执行原有双帧、页面、颜色和任务关联校验。
- `fast` 模式用于固定 MuMu 分辨率；画面来源或缩放不确定时改用 `robust`，不要为了速度降低阈值。
- 已在 MuMu `127.0.0.1:16416` 上完成实时只读验证：设备报告为 `device`，1440×2560 实时画面批量匹配 72 个模板耗时 `891.899 ms`，正确识别主城入口，分数 `0.986372`。
