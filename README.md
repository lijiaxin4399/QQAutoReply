# 猫助手 4.0

本机运行的 QQ 自动回复助手。Electron 负责界面，Python 负责识别、AI 与消息发送；所有数据都留在本机。当前版本只维护 QQ 链路，微信入口已移除。

> **免责声明**：本项目仅供个人学习与研究使用，与腾讯公司无任何关联或授权。自动化操作 QQ 可能违反平台规则并导致账号受限或封禁，使用风险由使用者自行承担；严禁用于骚扰、诈骗、冒充、批量营销等违法用途。完整条款见 [DISCLAIMER.md](DISCLAIMER.md)。

这一版是重新写的程序，**不再读取旧版 `screen_config.json` / `ai_config.json` / 旧目录下的 `reply_state.json`**。清理前的源码只保留一个压缩冷备：`D:\Apps\QQAutoReply-backups\src-before-cleanup-20261208.zip`，不参与运行。

## 启动

双击 `启动.vbs`，或：

```powershell
D:\Apps\QQAutoReply\desktop\node_modules\electron\dist\electron.exe D:\Apps\QQAutoReply\desktop
```

Electron 会自动拉起 Python 后端 `http://127.0.0.1:47830`。关闭窗口即退出，不会驻留托盘，也不会开机自启。

## 功能

- **规则回复**：左侧「规则」页可加关键词 / 完全相等 / 开头 / 正则 / 全命中规则，支持私聊、群、占位符 `{nick}` `{msg}` `{time}` `{group}` `{qq}`；可设置规则优先还是 AI 优先。
- **名单控制**：联系人白名单、群聊名单、群回复开关、黑名单；黑名单优先跳过，支持按名字关键词匹配。
- **单人设置**：自动回复开关、静音 30 分钟、备注 / 别名、单独语气、专属角色、单独字数、嘴毒保护。
- **表情包仓库**：同步 QQ 收藏（本机当前约 399 张）、上传本地图片、删除；可设置媒体表情概率、文字回复后补表情、优先 QQ 收藏。「我的手机」永不附图。
- **表情包理解**：对方只发纯表情包时，先读图上的文字；读不到再让本地视觉模型看画面（画面描述、情绪、置信度）；AI 也不确定且开启联网时，用文字查询查梗，不发送截图。识别结果会参与回复语气和选图，避免答非所问。兼容 QQ 旧版图片型表情和新版 `lottie` 商城表情。
- **模型管理**：选择本机已有模型后一键「切换并预热」，切换时会先释放旧模型显存，再保存设置、重载引擎并预热新模型；也可导入本地 GGUF、从 Ollama 下载、预热当前模型、释放显存。
- **内存与显存**：AI 页实时显示显卡显存占用、系统内存占用、Ollama 当前已加载模型及显存大小；支持手动刷新。
- **识别增强**：会话列表与聊天内容都优先读 Windows 无障碍树（UIA）——会话列表直接取精确备注名/时间/预览，最小化时也能读，不再每轮还原窗口抢前台；OCR 仅作兜底，默认 PP-OCRv5 mobile，`models\ocr` 下若有 `ch_PP-OCRv5_rec_server.onnx` 自动优先，低置信度文本按 2x 局部重读。窗口可见时周期性做 UIA/OCR 交叉校验并留痕（以 UIA 为准）。AI 页可另开 CPU 语义识别，用 `qwen2.5:1.5b` 判断意图/语气并显示耗时，强制 `num_gpu=0`，不占显卡，也不改写聊天原文。
- **语气玩法**：小猫模式（只回喵语）、可爱尾巴（回复末尾概率加“喵～”）、拟人停顿、安静时段。
- **语音转文字**：可选开关；对方发语音时右键气泡转文字再交给 AI。
- **日志**：按级别筛选、按对象/内容搜索、清空显示、导出 txt、打开日志目录。


## 首次配置

1. 登录 QQ，打开聊天主界面。
2. 在「运行」页添加联系人（可点「从窗口读取」抓当前会话列表）。
3. 在「AI 大脑」页确认 Ollama 地址、模型、人设和字数。
4. 先点「演练启动」看实时动态；确认后再点「正式启动」。
5. 「发消息」页可直接发文字，或让 AI 按人设起草后再发。

新版联系人列表默认为空，人设、模型和回复台账都是全新的，需要重新配置。

## 目录

```
D:\Apps\QQAutoReply
├─ catdesk\                 新版 Python 核心包
│  ├─ config.py             settings.json、联系人、统计/台账路径
│  ├─ rules.py              回复规则解析、校验、匹配
│  ├─ model_tools.py        GGUF 导入、Ollama pull、进度
│  ├─ vision.py             QQ 窗口识别、OCR、UIA、历史读取、表情包
│  ├─ recognizer.py         PP-OCRv5 模型选择、CPU 小模型语义识别
│  ├─ sticker_ai.py         表情包截图、OCR、视觉模型和联网查梗回退
│  ├─ qq_profile.py         QQ 单平台布局参数
│  ├─ web_search.py         联网搜索（Bing / 百度 / 博查 / Tavily / Brave）
│  ├─ brain.py              Ollama / OpenAI 兼容调用、提示词、回复清洗
│  ├─ system_info.py        系统内存、NVIDIA 显存、Ollama 已加载模型快照
│  ├─ chat.py               打开会话、核对标题、读记录、发送文字
│  ├─ engine.py             轮询、去重、启动基线、自动回复调度
│  ├─ stats.py              按日/累计统计
│  └─ server.py             本机 HTTP API + 静态界面
├─ models\ocr\              可选的 PP-OCRv5 识别模型（缺失时回退内置 v4）
├─ desktop\                 Electron 桌面壳与新版 UI
│  ├─ main.js / preload.js
│  └─ ui\index.html / app.js / styles.css
├─ data\                    运行时生成
│  ├─ settings.json         新配置
│  ├─ reply_state.json      新回复台账
│  └─ stats.json            新统计
├─ logs\                    app.log / server_electron.log / desktop.log
└─ .venv\                   Python 依赖（保留复用）
```

## 自动回复规则

- 只回复 QQ 白名单里的联系人。
- 启动第一轮会建立“启动基线”，并**默认开启「启动补回」**：不再只看名单里最后一条是不是对方发的，而是检查名单里所有还没回复的消息并补发。
- 之后处理列表变化、当前聊天里的新消息，以及“最后一条是自己发的、但前面还有未回复消息”的情况；QQ 语音气泡也会进入未回复队列。
- 补发一批旧消息时，只有整批都是猫叫/表情才走猫叫回复；混合内容交给 AI，避免只回一个“喵？”。补发时也不会把带“测试/自动回复”的旧上下文喂给模型，避免它把话题带回测试。
- 发送前核对聊天标题；打不开或标题对不上就跳过。
- 回复后台账记录“原文、回复、时间”；同一批消息在聊天记录里能看到自己的回复就跳过。
- 自己刚发出去的话不会被当成对方消息再回一遍。
- 对方重发同一句，且聊天记录里能看到上一轮回复，按新消息处理；台账只挡真正的重复轮询。
- 「我的手机」允许自动回复，但**只发文字，不附图片/表情包**，避免 QQ 弹“发送给 我的手机”文件确认框。
- 规则命中时可直接回规则；AI 优先模式下模型失败会自动回退到规则。小猫模式会绕过规则和表情，只回猫语。
- 黑名单、单人关闭、静音中的联系人会在轮询阶段直接跳过。
- 默认先演练；正式启动才真正发送。

## 数据与隐私

- 模型默认走本机 Ollama（`http://127.0.0.1:11434`），聊天记录不出电脑。
- 表情包截图只在本地裁一小块交给本机 Ollama 视觉模型，最后一张调试图保存在 `logs\sticker-last.png`；联网查梗只发送文字查询词（画面描述/图上文字），不发送截图。
- 只有开启联网搜索且消息涉及天气/新闻/实时信息时，才把检索词发给搜索源；不发送聊天记录。
- API Key 只保存在本地 `data/settings.json`。

## 常见问题

**启动时报“没找到 QQ 窗口”**
先登录 QQ 并打开聊天主界面；窗口标题必须能被识别为 `QQ`。

**模型未就绪**
在「AI 大脑」页点「刷新状态」，确认 Ollama 已启动、模型名与 `/api/tags` 列表一致；可点「预热模型」。

**语音消息没有转成文字**
先确认「回复设置」里的「语音转文字」已打开。QQ 语音依赖右键菜单：脚本会从消息列表倒数找最后一条**对方**语音，只在气泡附近 110px 内点「转文字」，不会点另一条语音旁边的按钮；已转写过的气泡会直接复用文字。如果仍失败，查看日志里是否有“没有找到可识别的语音气泡”“右键菜单里没识别到「转文字」选项”，并确认 QQ 窗口没有被最小化。

**有消息但不回复**
先看日志里有没有“接管会话列表外的活跃聊天”。如果当前聊天是临时会话/新朋友，QQ 会话列表里可能没有它，旧版会直接跳过；现在会按台账接管。再检查联系人是否被单独关闭/静音，以及日志是否显示“没有未回复消息，跳过（台账）”。

**对方发表情包不回复 / 回复答非所问**
先确认「回复设置」里的「自动配表情包」已打开；它控制“对方发表情包/图片时回一张”。旧版这里只读 `reply.sticker`，只开「文字回复补表情」（`reply_sticker`）时纯表情包不会回，现在会自动兼容。  
QQ 新版商城表情在无障碍树里是 `GroupControl.lottie`，不是 `ImageControl`；旧代码读不到它，会以为对方没发消息。现在历史读取、截图定位和视觉识别都已覆盖这种控件。  
再看「表情包仓库」的「先读懂表情包」是否打开：日志应出现“表情包识别：ocr/ai/ai+search · 画面描述”。如果显示“没有定位到可识别的表情包图片”，确认 QQ 窗口没有最小化；如果 AI 很慢，可在 `data/settings.json` 把 `reply.sticker.vision_model` 设为 `qwen3.5:4b`，或把 `vision_timeout` 调低。  
AI 不确定时才会联网查梗；联网关闭或查询词无意义时会跳过，不会影响文字回复。

**识别联系人不准**
会话列表现在优先走 UIA，名字/预览是精确值；开发者页「只读探针」的 `sessions.source` 应为 `uia`，运行页窗口信息旁也会显示「识别：UIA/OCR」。若显示 `ocr` 或为空，说明无障碍树没读到（QQ 版本/权限变化），先点「从窗口读取」核对，再手动添加备注；日志里的「识别交叉校验」会记录 UIA 与 OCR 的差异。发送消息会临时借用剪贴板并在结束后归还你原来复制的内容。

**识别增强显示“模型未安装”**
在「AI 大脑」页确认 `qwen2.5:1.5b` 已下载；没有的话会回退到 `qwen2.5:0.5b`。OCR 的 v5 模型放在 `models\ocr\ch_PP-OCRv5_rec_mobile.onnx`，缺失时会自动回退内置 v4，不影响识别和回复。

**回复重复 / 不回复**
重复回复现在由「消息级签名认领」兜底：每条对方消息回复成功即记账认领，下一轮只回未认领的新消息，批次增量长大不会重回旧消息；日志里出现「这些消息都已回过（消息级去重）」即表示去重生效。若仍重复，检查 `data/reply_state.json` 是否被手动改坏或磁盘写入失败。
新版按“最近一次自动回复的位置 + 持久化台账”去重，并默认开启「启动补回」。启动时和运行中都会把最近一次自动回复之后收到的对方消息补发，即使最后一条是自己发的手动消息也不会跳过；已经回复过的那一段不会重复回。若对方重发同一句且上一轮回复已不可见，300 秒内仍会按已回处理。

**分不清你我 / 回了系统提示**
消息归属现在按「外层气泡类名最浅深度优先」判断（`message-container--self` = 我、`--others` = 对方），引用/回复卡片里内嵌的类名不会再污染判断；类名读不到时按气泡贴左/贴右兜底。系统灰条（「已在其他设备处理」「撤回了一条消息」「加入/退出群聊」「语音/视频通话」等）一律不当成聊天内容，不会触发自动回复。开发者页「只读探针」可看最近 10 条的 role（me/them）核对归属是否正确。

**实时性与纯标点**
扫描循环只负责发现新消息（约 0.6s 一轮），回复派给独立线程，AI 生成/发送不会挡住监听；同一联系人同时只有一个在途回复。UIA 读取限时 6s，QQ 卡顿时自动交 OCR 兜底，不会整轮停摆。纯标点消息（？ ！ 。 …… 等）UIA 与 OCR 两路都保留，语义识别也不会因“太短”跳过。

**想回滚旧版**
旧版完整目录已清理，只保留清理前的源码压缩包 `D:\Apps\QQAutoReply-backups\src-before-cleanup-20261208.zip`。注意旧版配置与本版 schema 不同，不能直接复制回 `data\settings.json`。

## 从 GitHub 克隆后

仓库只含源码与内置小表情，**不含任何个人数据**：`data/`（联系人/台账/统计）、`logs/`、`screenshots/`、模型权重 `models/`、个人 QQ 收藏表情 `desktop/ui/assets/qq_favorites/`、`.venv/` 与 `node_modules/` 均被 `.gitignore` 排除。克隆后需要：

1. 建虚拟环境并装依赖：`python -m venv .venv` → `.venv\Scripts\pip install -r requirements.txt`
2. 界面依赖：`cd desktop && npm install`
3. OCR 模型：把 `ch_PP-OCRv5_rec_mobile.onnx`（或 server 版）放进 `models\ocr\`，缺失时自动回退内置 v4
4. AI 模型：本机 Ollama 拉取所需模型（见「AI 大脑」页）
5. 首次启动会自动创建 `data/`；联系人、人设、台账全部从零配置；收藏表情可用 `/api/stickers/sync` 重新同步

## 开发

```powershell
# 只启动后端
D:\Apps\QQAutoReply\.venv\Scripts\python.exe -m catdesk.server --port 47830

# 启动界面
cd D:\Apps\QQAutoReply\desktop
npm start
```

主要 API：`/api/state`、`/api/settings`、`/api/start`、`/api/stop`、`/api/send`、`/api/draft`、`/api/test`、`/api/contact`、`/api/contacts/scan`、`/api/list`、`/api/rules`、`/api/stickers`、`/api/stickers/sync`、`/api/stickers/add`、`/api/stickers/delete`、`/api/sticker/status`、`/api/models`、`/api/models/import`、`/api/models/pull`、`/api/models/pull/status`、`/api/models/warm`、`/api/models/unload`、`/api/models/switch`、`/api/memory`、`/api/recognizer`、`/api/recognizer/test`、`/api/recognizer/warm`、`/api/stats`、`/api/logs/open`、`/api/quit`。

## 开发者选项

侧栏「开发者」进入。开关只保存在界面本地（localStorage），默认关闭。打开后可用的工具：

- **运行诊断**：进程 PID、端口、运行时长、线程数、日志级别、各数据文件路径与大小、依赖版本、引擎 running / dry_run / 代际 / 待处理 / 冷却剩余 / 最近识别结果。
- **只读探针**：读取当前 QQ 窗口句柄、是否最小化、UIA 标题、窗口矩形、布局来源（uia / ratio）、会话列表行、最近 10 条聊天记录，全部以 JSON 展示；**只读，不会发送任何消息**。排查「为什么没识别到消息 / 为什么没回复」时先跑它。
- **日志级别**：运行时切换后端日志级别（INFO / DEBUG / WARNING / ERROR），DEBUG 会记录每一条 HTTP 请求，排查完记得切回 INFO。
- **打开 DevTools / 重新加载界面 / 截图 QQ 窗口**：DevTools 也可以直接按 F12 或 Ctrl+Shift+I。
- **清空回复台账**：让引擎忘掉「已回复过」，下次启动会重新检查未回消息；只影响 `data/reply_state.json`，不动统计。

也可以用 `electron.exe D:\Apps\QQAutoReply\desktop --dev` 启动，直接落在开发者页。
