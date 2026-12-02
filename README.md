# OmniVision Companion (`@local/dsh-omnivision` v0.17.12)

面向 **DeepSeek Harness (DSH)** 与 **DeepSeek-V4.1-Flash 原生多模态** 的开源全感官桌面伴侣底座——让你的鲸鱼娘真正拥有**看屏、听剧、陪玩/单机代打、鼠标穿透弹幕**能力，同时 100% 保持你原有的人设与说话风格。

> 默认发行包仅约 **24 MB**（内置 PP-OCRv4 与 OmniParser 图标轻量模型，不含 228 MB 语音模型，按需可选下载）。

---

## ⚠️ 重要安全警告（反作弊与键鼠控制边界）

* **严禁用于含内核级反作弊的联机网游**：本插件的游戏操作模块（`companion_game_act` / `companion_reflex`）底层调用 Windows DirectInput Set-1 硬件扫描码（`SendInput`）与相对鼠标位移，**仅限单机游戏、视觉小说、模拟经营或明确允许自动化的本地场景**。对带反作弊保护的在线竞技/网游启用自动键鼠可能导致输入被屏蔽或账号封禁，后果由使用者自行承担。
* **四重防误触安全护栏（默认全部开启）**：
  1. **前台窗口白名单锁**：仅在锁定的目标窗口处于前台焦点时执行键鼠操作，切窗自动松开所有按键并中止。
  2. **硬编码时长与步数上限**：单键长按硬上限 `5000ms`，连招序列硬上限 `20 步 / 30000ms`。
  3. **快反射默认干跑（`dryRun: true`）**：本地 20–60 FPS 快反射引擎启动时默认只检测记录、不发送真实按键，确认规则无误后需显式传入 `dryRun: false` 或命令加 `live` 才真正按键。
  4. **全局一键急停（`F12`）**：按下键盘 `F12`、点击悬浮面板红色「一键急停」按钮或执行 `/omnivision stop`，立即松开所有按键并切回 `passive` 待机；恢复需显式执行 `/omnivision reset`。

---

## 🔒 隐私与本地数据说明

* **采集范围可控**：
  * **画面采集**（`dxcam` DXGI / PIL 回退）仅在你主动调用工具或开启伴侣模式时抓取，强烈建议在面板中填写**窗口标题关键词**（如 `PotPlayer`、`Edge` 或游戏名），切出该窗口时自动停止采集与操作。
  * **系统音频内录**（Windows WASAPI Loopback）仅在 `watch`（陪追剧）模式下运行，只监听系统扬声器输出，不调用麦克风，且音频切片仅在内存中进行本地离线识别（`sherpa-onnx` SenseVoiceSmall 或 `faster-whisper`），**不上传原始音频文件**。
* **数据流向透明**：
  * 本地 OCR、静帧差分（64×40）、系统音频转写均在你的个人电脑本地完成。
  * 仅在命中画面变化或新台词时，按你设定的每小时预算上限（默认 120 帧/小时）将 2×2 宫格图路径与转写文本注入当前 DSH 会话，交由你自己配置的模型处理。
  * 所有本地截图默认落在 `<DataDir>\frames`，可随时手动清空。

---

## ✨ 核心能力一览

* **陪追剧 / 看番（`watch` 模式）**：
  * **2×2 时间戳宫格图**（1280×720）：将过去 14 秒内变化最大的 4 帧拼成 1 张图，Token 成本直降 75%，静止画面零发图。
  * **免虚拟声卡听觉流**：Windows 原生 WASAPI Loopback + 本地 **SenseVoiceSmall int8** 实时中/英/日/粤转写（可读性接近字幕级别）。
  * **人设解耦 + `[SILENT]` 静默协议**：不写死任何性格；平淡片段自动回复 `[SILENT]` 跳过播报，不吵不剧透。
* **单机游戏代打 / 陪玩（`game_turn` / `game_action` 模式）**：
  * **慢节奏游戏（回合/卡牌/Galgame）**：DeepSeek-V4.1-Flash 原生直看高清帧 + 按需 `vision_ocr_crop` 2× 放大核对极小数值，告别全屏 OCR 幻视。
  * **动作游戏快慢双系统**：慢系统负责高层策略，本地 `FastReflexEngine`（20–60 FPS）加载 `presets/games/*.json` 处理低血喝药/闪避等毫秒级反射。
* **100% 向后兼容 `v0.14` 视觉层**：完整保留 `vision_look`、`vision_understand`、`ui_tree`、`vision_action`、`vision_watch`、`vision_profile`、`vision_status`。（注：**`vision_action` 不受窗口锁约束，调用前自行确认前台**；仍受全局急停与关闭冻结约束。）

---

## 🚀 5 分钟安装与升级（Windows 11 x64 + DSH ≥ 0.2.2）

解压本压缩包后，在目录内打开 PowerShell：

### 1. 标准轻量安装（默认约 24 MB，不含语音模型）
```powershell
powershell -ExecutionPolicy Bypass -File install.ps1 -Profile desktop
```

### 2. 完整伴侣安装（按需安装 `dxcam` / `pyaudiowpatch` / `sherpa-onnx` 并自动从国内镜像下载 ~228 MB SenseVoiceSmall 中文语音模型）
```powershell
powershell -ExecutionPolicy Bypass -File install.ps1 -Profile desktop -InstallCompanionExtras
```
> 如只需装 Python 扩展但不想自动下载 228 MB 语音模型，可追加 `-SkipSenseVoiceModel`。

### 3. 自定义数据盘（不占 C 盘）与复用已有 venv
```powershell
powershell -ExecutionPolicy Bypass -File install.ps1 `
  -Profile desktop `
  -DataDir "F:\dsh-data\omnivision-v15\data" `
  -PluginDir "F:\dsh-data\omnivision-v15\plugin" `
  -VenvDir "F:\dsh-data\omnivision\venv" `
  -InstallCompanionExtras
```
安装器会自动写入并校验 `omnivision.config.json`（包含 `dataDir` 与 `python` 绝对路径），并对 DSH profile 的 `bundles` 自动去重。

### 4. 完全重启 DSH 验证
**连系统托盘图标一起完全退出 DSH 后重新打开**，在对话中发送：
> `用 vision_status 看看视觉层状态`

看到输出中包含 `伴侣底座：模式 passive｜...` 且右下角出现悬浮胶囊即可开始使用。

---

## 🎮 常用斜杠命令与工具速查（逐条与 `host.js` 对齐）

| 命令 / 工具 | 状态 | 说明 |
| :--- | :--- | :--- |
| `/omnivision` 或 `/omnivision status` | 已实现 | 查看视觉层、云端授权状态（`allowCloud` / `cloudCalls`）、档位、截图清理与伴侣底座总览 |
| `/omnivision mode status` | 已实现 | 查看伴侣模式、窗口锁、预算、TTS/PTT、急停与 `agent/pre-step` 增量防毒统计 |
| `/omnivision mode watch <窗口关键词>` | 已实现 | 开启陪追剧模式（2×2 宫格 + WASAPI 音频转写） |
| `/omnivision mode game_turn <窗口关键词>` | 已实现 | 开启慢节奏单机游戏代打（回合/卡牌/Galgame） |
| `/omnivision mode game_action <窗口关键词>` | 已实现 | 开启快慢双系统动作游戏模式 |
| `/omnivision mode passive` | 已实现 | 切回待机，停止采集与音频监听并松开按键（若 PTT 开着则保持连麦轮询） |
| `/omnivision stop`（别名 `estop`；或键盘 `F12`） | 已实现 | 全局一键急停，立即释放所有按键、切回 `passive` 并锁定游戏驱动与 `vision_action` |
| `/omnivision reset`（别名 `unlock`） | 已实现 | **唯一合法解除急停入口**（模型工具无权解除）；若此前开着 PTT 会自动恢复连麦投递 |
| `/omnivision pause` / `/omnivision resume` | 已实现 | 手动无限期暂停 / 恢复自动推帧（不堵塞用户手动聊天） |
| `/omnivision bargein pause\|resume [秒数]` | 已实现 | 插话优先：暂停自动推帧指定秒数（默认 20 秒）并打断当前 TTS，或立即恢复 |
| `/omnivision preset list\|stop\|<id> [模式] [live]` | 已实现 | 查看/停止/启动 `presets/games/` 快反射预设（**默认 dryRun 仅记录**，末尾加 `live` 才真按键） |
| `/omnivision speak <话>` | 已实现（仅 TTS） | 按标点分句朗读文本并自动开启 TTS（自动忽略 `[SILENT]`）；**注**：主动推送到浏览器弹幕层当前未实现 |
| `/omnivision tts on\|off\|stop\|list\|status\|<预设>` | 已实现 | 开关语音播报、查状态、列出/切换 `edge_tts` / `gpt_sovits` / `fish_speech` / `cosyvoice` / `windows_sapi` 或打断朗读 |
| `/omnivision ptt on\|off\|status [热键]` | 已实现 | 开关/查询按住说话连麦插话（复用本地 SenseVoiceSmall，默认热键 `ralt`，可选 `rctrl/f8/f9/f10/xbutton1/xbutton2`） |
| `/omnivision profile energy\|standard\|performance` | 已实现 | 热切换性能档位并持久化（云端识图由插件 `Config.allowCloud` 独立控制） |
| `/omnivision watch on\|off\|status` | 已实现 | 开关/查询旧版余光差分监听（向后兼容 `v0.14`） |
| `/omnivision danmaku <话>` | **未实现** | 因 sidecar 启用 Bearer 鉴权并关闭 CORS，前端不再直连 `127.0.0.1`，主动推前端弹幕当前未实现（命令会明确提示；普通助手回复仍由前端 DOM 监听自动上弹幕） |
| `/omnivision sanitize` | **已退役** | DSH 会话日志不可运行时改写，仅输出 `tools/repair_dsh_session.mjs` 离线修复指引 |
| `vision_ocr_crop`（模型工具） | 已实现 | 对指定矩形 `[x,y,w,h]` 放大 2 倍局部跑 RapidOCR（专治小字/血条数字） |

---

## 🛡 图片直传防毒边界与离线会话修复

* **防止新毒（实时生效）**：开启 `attachImage: true` 时，插件仅通过 DSH 原生 `attachments` 服务注册 `{ type: "image", attachment: { attachmentId } }`（彻底禁用 OpenAI 裸 `image_url`）；同时挂载 `agent/pre-step` 增量前置拦截，对本轮新增消息自动降级非法图片块并在纯文本模型下放行文本占位。
* **存量毒会话边界（重要）**：实机 `guard.log` 已验证 `agent/pre-step` 的 `decision.messages` **仅包含本轮新输入**，历史消息由 DSH 核心直接从 `session.v4.jsonl.zstd` 事件日志投影，插件运行时无法改写存量历史。若旧会话已因历史裸 `image_url` 导致切回 DeepSeek 红字，**首选归档并新开会话**。
* **离线抢救工具（`tools/repair_dsh_session.mjs`）**：若确需抢救重要旧会话（或修复被误压成单巨帧导致从侧栏消失的日志），请先**完全退出 DSH（含系统托盘）**，再使用 DSH 自带的 Node 24 运行：
  ```powershell
  $node = "$env:USERPROFILE\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
  # 1) 只读体检（查首帧单行合规性、坏行与毒图片块分布）
  & $node tools/repair_dsh_session.mjs --verify "<会话目录>\session.v4.jsonl.zstd"
  # 2) 修复单巨帧导致侧栏消失（默认只试跑，确认后追加 --write 落盘并自动备份）
  & $node tools/repair_dsh_session.mjs --repair-frames "<会话目录>\session.v4.jsonl.zstd"
  & $node tools/repair_dsh_session.mjs --repair-frames --write "<会话目录>\session.v4.jsonl.zstd"
  # 3) 结构化剥离历史 image_url 毒块并合规多帧重打包（默认试跑，加 --write 落盘）
  & $node tools/repair_dsh_session.mjs --strip-images --write "<会话目录>\session.v4.jsonl.zstd"
  # 4) 复读机定位：自动标出开始复读的轮次、seq 与推荐回滚点
  & $node tools/repair_dsh_session.mjs --find-repeats "<会话目录>\session.v4.jsonl.zstd"
  # 5) 复读机抢救：安全截断回滚到指定 seq（默认试跑，加 --write 落盘；清空整段会话默认拦截）
  & $node tools/repair_dsh_session.mjs --rollback-seq <建议的seq> "<会话目录>\session.v4.jsonl.zstd"
  & $node tools/repair_dsh_session.mjs --rollback-seq <建议的seq> --write "<会话目录>\session.v4.jsonl.zstd"
  ```
  > 切勿在 DSH 运行时覆盖会话文件，也不要删除 `storages\session_projcache\sessions\<id>.json`（侧栏列表渲染依赖它；若缺失可用同 `seq` 的 `.lead-bak` 恢复）。

---

## 🎮 虚拟 Xbox 手柄驱动、看屏缓存改进与可视化预设工坊（v0.17.10，基于 v0.16.16 基线）

* **手柄与键鼠同等安全**：`companion_gamepad_act` 共享未锁窗/失焦拒绝（`WINDOW_NOT_LOCKED` / `WINDOW_FOCUS_LOST`）、急停落盘与单向同步、急停时摇杆归零/扳机归零/全键松开、断连禁止自动重发（失败提示「是否已执行未知，先看屏幕」）、`dryRun` 干跑、禁止模型工具自解急停，以及 `close()`/`atexit` 自动归中并销毁虚拟设备避免退出残留按住状态。
* **进程零残留与手工启动降级**：宿主启动 sidecar 时传入 `--parent-pid <pid> --watch-stdin`（管道）；正常退出或强杀 DSH 时 `omnivisiond.py` 立即停止 F12 线程、释放键鼠/手柄并退出（连同 Windows venv 启动器一起归零）。手工从终端启动 `omnivisiond.py` 时，默认不启用 `--watch-stdin`；即使显式传入 `--watch-stdin`，若 `stdin` 不是管道（如 TTY / 重定向文件 / `NUL`），也会自动降级为跳过 stdin 监听而不自杀。
* **看屏缓存精确化与 `vision_look` 强制重解析**：
  * `vision_look` 新增 `force: true`（后端兼容 `noCache` / `bypassCache`），**同时跳过画面缓存（`FrameCache`）与 OCR 框签名缓存（`OcrEngine`）**强制重新抓屏并全量解析。
  * **缩略图差分缓存失效阈值**（基于 `1/8` 灰度缩略图 `small_gray`，`SMALL_DIV = 8`）：
    * 尺寸变更：`cached_small.shape != cur_small.shape`（如改变窗口大小）→ 立即失效重解析；
    * 全图均值差：`mean(|cur - cached|) >= 0.8`（0–255 灰度）→ 立即失效重解析；
    * 局部像素变化点：灰度差 `> 12` 的像素数 `>= 4` → 立即失效重解析（容忍 1–3 px 光标闪烁）；
    * 块级变化：`4×4` 缩略图块（= `32×32` 屏幕像素）均值差 `> 5.0`（或与上一帧 `block_changes` 命中变化）→ 立即失效重解析。
* **区域截图遮挡边界**：`vision_look` / `vision_understand` / `watch` 底层抓取的是屏幕合成器对应矩形像素；**当目标窗口被其他上层窗口遮挡时，截图读取到的将是上层窗口画面**。如需读取后台窗口，请先将目标窗口置于前台，或直接传入已有历史帧 `frame`。
* **手柄真实输出验证边界**：**手柄真实输出未经 ViGEmBus 真机验证**（当前测试机未安装已归档停更的 ViGEmBus v1.22.0，仅完成离线模拟与 `dryRun` 验证；装机使用前请先实机验证兼容性）。
* **键鼠与手柄 `dryRun` 语义对照表**：
  | 调用方式 / 环境状态 | 键鼠 (`SafeGameDriver`) | 虚拟手柄 (`SafeGamepadDriver`) |
  | :--- | :--- | :--- |
  | 全局配置干跑（`OMNIVISION_DRY_RUN=1`）+ 省略 `dryRun` | 干跑记录（`dryRun: true`） | 干跑记录（`dryRun: true`） |
  | 单次显式传 `dryRun: true` | 干跑记录（受急停与关闭冻结拦截） | 干跑记录（受急停与关闭冻结拦截，无需装 `vgamepad`） |
  | 单次显式传 `dryRun: false`（无驱动 / 未装 `vgamepad`） | Windows 原生 `SendInput`（需先锁窗且在前台） | **明确失败返回 `VGAMEPAD_UNAVAILABLE`（`ok: false`）**，绝不静默折成干跑假成功 |
  | 生产默认（未设 `OMNIVISION_DRY_RUN=1`）+ 省略 `dryRun` | 真实输入（强制检查急停、关闭冻结、窗口锁与前台焦点） | 若未装 `vgamepad` 明确返回 `VGAMEPAD_UNAVAILABLE`；已装则走真实输入并执行同等安全锁 |
  | 无 `vgamepad` 时的保活接口 | — | `status`、`reset`/`neutral`/`release_all`、`emergency_stop` **保持可用**，不报 `VGAMEPAD_UNAVAILABLE` |
* **语义缓存（`sem_cache`）防误命中**：`vision_understand` 与 `ask` 现与 `vision_look` 复用同一套 `1/8` 灰度缩略图差分复核（`_thumbnails_visually_same`），并支持透传 `force: true` 绕过画面缓存、OCR 框缓存与语义缓存。
* **可视化 ROI / 模板预设工坊（`tools/preset_maker.py`）**：
  ```powershell
  python tools/preset_maker.py --image your_game_screenshot.png --out presets/games/my_game.json
  ```
* **手柄依赖说明（严格可选，`install.ps1` 默认不装，且绝不自动安装 ViGEmBus）**：
  | 依赖 | 推荐版本 | 许可证 | 安装方法 | 卸载方法 |
  | :--- | :--- | :--- | :--- | :--- |
  | **`vgamepad`**（Python 绑定） | `>=0.1.0` | **MIT** | 显式加 `-InstallGamepad` 运行 `install.ps1`，或在 venv 执行 `pip install "vgamepad>=0.1.0"` | 在 venv 执行 `pip uninstall -y vgamepad` |
  | **ViGEmBus**（Windows 内核驱动） | `v1.22.0`（**上游 Nefarius 已归档停更 / EOL**） | **BSD-3-Clause** | **不随包附带、不由脚本自动安装**；仅需真手柄输出（`dryRun: false`）时由用户自行安装并实机验证新版 Windows 兼容性 | Windows「设置 → 应用 → 已安装的应用」卸载 `Nefarius Virtual Gamepad Emulation Bus Driver` 并重启 |

---

## 🧩 社区共建

欢迎提交 PR 补充：
* `presets/games/*.json`：各类单机游戏的 ROI 快反射规则模板
* `presets/tts/*.json`：Edge-TTS / GPT-SoVITS / Fish-Speech / CosyVoice 语音后端配置模板

## 卸载
1. **先从 profile 移除插件**：完全退出 DSH（含系统托盘），在 DSH 插件管理器中移除 `@local/dsh-omnivision`（或从 `profiles/<profile>/package.json` 的 `dependencies` 与 `dsh.profile.bundles` 中删去该条目，并在该 profile 目录执行一次 `pnpm install`）；
2. **再删除插件与数据目录**：删除你的插件目录与数据目录（默认 `~/.dsh/omnivision` 或你指定的 `-PluginDir` / `-DataDir`）；
3. 重新启动 DSH，确认 DSH 正常启动且原有历史会话可正常打开。

---

## 📎 DSH 钩子与服务接口文档出处清单

| 接口 / 钩子 / 数据结构 | 使用位置 | 文档出处 / 验证状态 |
| :--- | :--- | :--- |
| `ctx.on('agent/pre-step', (payload, next) => Promise<PreStepDecision>)` | `host.js` | `/dsh/node_modules/@deepseek-ai/dsh-agent/src/runtime-types.ts`、`dsh-agent-loop/src/agent.ts`、`dsh-action-cards/src/index.ts`（DSH 0.2.2-rc.5 `app.asar` 静态抽取）；守则：`dsh-practices.md` |
| `PreStepDecision` / `ModelSelection { provider, model, reasoningEffort? }` | `host.js` | `/dsh/node_modules/@deepseek-ai/dsh-agent/src/runtime-types.ts` & `src/types.ts`（静态抽取）；注：`UserMessage` 是否带 `role` 字段 **未验证**（已兼容有无 `role`） |
| `ctx.get('llm')` / `llm.resolveModelInfo(provider, model, signal)` → `inputModalities` | `host.js` | 依据 DSH 自带包调用示例（经验收补充转述，**非类型声明**，返回对象完整类型 **未验证**；服务缺失、抛错或 `inputModalities` 缺省时保留用户合法图片块，仅明确声明数组且不含 `'image'` 时降级） |
| `ctx.on('settings/document-updated', ...)` (`mode: "emit"`) | `host.js`、`client.js` | `/dsh/node_modules/@deepseek-ai/dsh-api-remotes/lib/index.js`（静态抽取） |
| `{ type: 'image', attachment: { attachmentId } }` | `host.js` | `@deepseek-ai/dsh-llm-deepseek/lib/index.js` `serialize().input()`（静态抽取） |
| `session.v4.jsonl.zstd` 多帧结构与首帧单行断言 | `tools/repair_dsh_session.mjs` | `@deepseek-ai/dsh-session-persistence-jsonl` `src/zstd.ts` / `src/index.ts`（静态抽取） |
| `tools` / `commands` / `sessionController` / `attachments` 服务存在性 | `host.js` | `dsh-cordis-host-runner`、`dsh-command-feedback`、`dsh-api-session-controller`（静态抽取）；具体方法签名（`resolveAgent`、`commands.register`、`attachments.saveImages`、`agent.followup`、`sessions.flush`、`configEditor`）均 **未验证** |
| `client.js`: `ctx.slots.inject('shell.overlay', ...)` / `ctx.remote.*` / `ctx.get('sessions')` | `client.js` | 守则提及 `ctx.slots.inject`（`dsh-practices.md`）；其余具体方法签名沿用 `v0.14.0` 基线（**未验证**） |

## ☁️ 云端识图同意机制与已知功能边界（v0.17.10）

* **`allowCloud` 显式开关（默认 `false`）**：云端多模态识图只能由用户在 DSH 插件设置页或 `cordis.patch.yml` 的 `Config.allowCloud` 中手动设为 `true`，任何模型工具（包括 `vision_understand`、`vision_profile`）均无权开启或覆盖；切换即时生效（通过 `X-OmniVision-Allow-Cloud` 请求头下发，不重启 sidecar，不丢失急停/窗口锁/PTT 状态）。未开启时，三个性能档位（含 `performance`）均绝不发送图片到云端。
* **急停解除权限**：模型工具 `companion_game_act` 禁止调用 `reset_stop`；触发急停后只能由用户手动输入 `/omnivision reset` 或点击面板「解急停」解除，且解除后若 PTT 处于开启状态会自动恢复语音投递。
* **截图目录隔离与自动清理**：插件始终只写入并清理 `<framesDir>/omnivision-frames/` 子目录中符合插件命名规则的文件（`YYYYMMDD-HHMMSS_mmm*.jpg`、`sheet_<毫秒>.jpg`），同时可清理旧默认目录里符合插件命名的历史帧，绝不删除非插件生成的用户图片。
* **弹幕与状态同步现状**：面板「测弹幕」可用；`companion_speak` 与 `/omnivision speak` 仅做 TTS 语音播报，不推送屏幕弹幕层（已停用无读取方的队列写入）；桌面版助手回复自动弹幕（弹幕 A）选择器本版暂未改动，待收集 DevTools 控制台 `[OmniVision] client store & DOM diagnostics` 诊断输出后定向修复；因本地 sidecar 启用 Bearer 鉴权并移除通配符 CORS，`/omnivision danmaku` 与后台自动同步面板状态暂不可用。

## 📄 许可证说明（含 AGPL-3.0 提示）

* 本项目自有代码采用 **MIT License**（见 `LICENSE`）。
* 随包附带的可选图标检测权重 `models/omniparser-icon/model.onnx` 基于 Ultralytics YOLOv8，遵循 **AGPL-3.0** 协议（**非 MIT**）。若你的分发场景仅允许宽松开源协议，可在安装或再分发前直接删除 `models/omniparser-icon/`，插件会自动回退至 OpenCV 轮廓检测且不影响安装。完整清单见 `THIRD-PARTY-NOTICES.md`。
