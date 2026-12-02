# Changelog

## v0.17.12 (2026-12-02) — 脚本 3.2 返修（V9b–V9f 闭环加固）

针对 Claude 脚本 3.2 对 `v0.17.11` 提出的 5 项失败（V9b–V9f）定向返修，不动验收脚本、不混入 0.17.13 事项：

- **1. `keyframes` 锁闭环（V9c / V9d）**：`VisionSensor` 新增锁内方法 `keyframe_count()`、`latest_keyframe()`、`snapshot_keyframes()`；`CompanionManager` 移除全部 5 处裸读 `self.sensor.keyframes`，判空与取帧在同一次 `_state_lock` 持有内完成，避免被 `clear_keyframes()` 插队。
- **2. 模块级相机锁与单例引用计数（V9b）**：`capture.py` 将 `_CAMERA_LOCK` 与 `_CAMERA_REFCOUNTS` 提升至模块级；多实例共享 `dxcam.create()` 单例时严格互斥，仅最后一个持有者关闭时才调用 `stop()`/`release()`（沙盒无 `dxcam` 与 Windows 真机，真机访问违例根因与实机接口仍标「未验证」）。
- **3. 外部输入释放失败补救（V9e / V9f）**：`SafeGameDriver.release_external_hold()` 与 `_release_all_locked()` 在 `up_fn` 失败时不预先 `pop` 登记，立即重试一次；仍失败则保留登记供后续 `release_all()`/`close()` 补救、记录日志并触发 `emergency_stop` 兜底；`omnivisiond.py` 移除 `_finish_input_up` 调用方静默 `pass` 改为 `log` 告警，同时将 `SetCursorPos` 纳入原子检查门禁。
- **4. 补齐 4 类回归测试**：`tests/test_companion_smoke.py` 补齐 `up_fn` 瞬态/持久失败补救、急停并发拦截路径、`keyframes` 并发读与 `clear_keyframes` 压测及锁审计、经 `_init_camera` + 假 `dxcam` 单例创建双实例互斥测试。
- **5. 文档与版本顺手同步**：同步 `package.json`（含 `description`）、`host.js:3014`、`client.js`、`README.md`、`plugin/docs/DETAIL.md` 等至 `v0.17.12`，并在文档注明「`vision_action` 不受窗口锁约束，调用前自行确认前台」。

## v0.17.11 (2026-12-01) — 两项定向修复（屏幕采集并发与生命周期 + vision_action 输入释放）

基于正式发布基线 `v0.17.10`（SHA256 `527a453bd41f5001a32165237db4ae29d912f4fad65d1e282a7215ae29255616`），仅修复两项必修问题，不重构其他模块、不改动验收脚本：

- **1. 屏幕采集并发同步与释放生命周期（`plugin/sidecar/companion/capture.py`、`manager.py`）**：
  - `VisionSensor` 新增 `_camera_lock`（覆盖 `_init_camera`、`cam.grab`、锁内 `np.array(..., copy=True)` / `Image.fromarray` 帧拷贝与 `close()` 释放）及 `_state_lock`（保护 `keyframes`、`last_thumb`、计数状态）；
  - 新增 `mark_closing()` 与幂等 `close()`，采用防御式接口探测（不假设 `dxcam` 必有 `stop()`/`release()`，沙盒未安装 `dxcam`，实机 COM/DXGI 接口行为与真机崩溃根因标为「未验证」）；
  - `CompanionManager` 新增 `_closing`、`_lifecycle_lock` 与 `_sensor_call_guard`，`close()` 在停完 `omnivision-companion` 循环、`omnivision-reflex` 线程并等待所有在途 HTTP（`ocr_crop` / `capture_contact_sheet_now`）采集调用排空后，才调用 `self.sensor.close()`。
- **2. `vision_action` 单击与输入原语释放及冻结接入（`plugin/sidecar/omnivisiond.py`、`driver.py`）**：
  - `SafeGameDriver` 在现有 `self._lock` + `_closing` 冻结机制上新增 `acquire_external_down` / `release_external_hold`，`_release_all_locked()` 按 LIFO 逆序独立捕获异常释放全部已登记外部按下；冻结仅禁止新按下，不禁止已按下键的抬起；
  - `Service._act_once()`（单击按下后 `sleep`/`grab(None)` 均纳入 `try...finally` 必执行 `LEFTUP`）、`_act_one()`、`act()`、`click_at()`（单/双击/右键）、`send_keys()`（逐键独立 `try...except` 逆序释放）、`send_unicode()` 全部接入原子 `_closing` 门禁与异常释放保证（发行包内无拖拽动作）。
- **3. 专项回归与并发压力测试（`tests/test_companion_smoke.py`）**：新增 `test_30`（多线程反复 `start`/`grab_region`/`close` 并发压力测试、正在 `grab` 时触发 `close`、HTTP/reflex/companion 全生产者排空顺序）与 `test_31`（截图失败、按下中途异常、单键释放异常不阻断其余键、并发 `close`、关闭期新动作拒绝与竞态压测）。

## v0.17.10 (2026-11-30) — 三方会审 8 项加固（V7a / V6d / syncOnly / V6c / V6e / sem_cache）
> **验证边界说明**：**手柄真实输出未经 ViGEmBus 真机验证**（当前测试机未安装已归档停更的 ViGEmBus v1.22.0）；Windows 宿主退出时 venv 启动器是否连带终止侧车为「未验证」，待真机实测确认。

- **1. 进程清理防断管阻塞（V7a，`omnivisiond.py`）**：`log()` 对 `stderr` 写入与 `flush()` 全程 `try...except Exception: pass`；`_graceful_shutdown()` 先 `_cleanup_resources()` 与 `server_close()` 再尽力记日志，整体包入 `try...finally: os._exit(0)`，断 `stderr` 管道也绝不卡死退出。
- **2. 先冻结、再松键（V6d，`driver.py`、`gamepad.py`、`manager.py`）**：`SafeGameDriver` 与 `SafeGamepadDriver` 在发送输入同一把互斥锁内引入 `_closing` 冻结标志（`SafeGamepadDriver._ensure_pad()` 同步禁止关闭期重建虚拟手柄），`CompanionManager.close()` 第一阶段毫秒级冻结并释放所有按键/鼠标/手柄，再依次关闭循环、反射、音频、PTT、TTS。
- **3. 宿主 `syncOnly` 退出路径（`host.js`）**：常规 `stop()` 保持 250ms 兜底强杀不变；`stop({ syncOnly: true })` 关闭 `stdin` 后，对已就绪 sidecar 不再立即 `process.kill`，交由 sidecar 的 `stdin-EOF` + `--parent-pid` 双看门狗自主松键退出（仅清理未就绪句柄）。
- **4. 无驱动不得假成功（V6c，`gamepad.py`、`reflex.py`）**：移除 `vg is None` / 非 Windows 静默折成 `dry_run=True` 的逻辑；未装 `vgamepad` 时 `dryRun: false` 与未显式传 `dryRun`（非全局干跑）明确返回 `VGAMEPAD_UNAVAILABLE`（`ok: false`），保活 `status`、`reset_neutral`、`emergency_stop`；`reflex.py` 仅在动作返回 `ok: true` 时计入触发，缺驱动拒发或失败绝不记为已执行。
- **5. 初始化/发送失败双重归零（V6e，`gamepad.py`、`manager.py`）**：状态写入、发送与等待全程 `try...except...finally` 并捕获 `OSError`；`reset_neutral()` 与失败响应区分 `internal_reset`、`device_reset`、`reset_error`，保留原始异常信息不被二次异常覆盖，设备归零失败时立即丢弃坏手柄句柄（`self._pad = None`）。
- **6. `test_24` 兼容 Windows 双层进程与断 stderr 回归（`tests/test_companion_smoke.py`）**：支持 venv 启动器与直接子进程 PID 判定，新增断 stderr 管道看门狗退出与关闭冻结并发无新按下测试。
- **7. 语义缓存缩略图防误命中 + 采集新鲜度分离测试（`omnivisiond.py`、`host.js`、`tests/test_companion_smoke.py`）**：`ask()`/`understand()` 的 `sem_cache` 接入 `_thumbnails_visually_same` 并传 `region` 与 `force: true`（`vision_understand` 同步暴露 `force` 参数）；补充仿 V8a 语义缓存与采集新鲜度分离单测。
- **8. 文档同步（`README.md`、`plugin/docs/DETAIL.md`、`VERSIONS.txt`、`plugin/package.json` 等）**：补充区域截图遮挡说明、键鼠/手柄 `dryRun` 语义对照表与 ViGEmBus 未经真机验证说明，统一升至 `v0.17.10`。

## v0.17.9 (2026-11-30) — 基于 v0.16.16 完整 Rebase：虚拟 Xbox 手柄同等安全 + 零进程残留 + 看屏缓存精确化
- **基线对齐**：直接基于已发布 `v0.16.16`（SHA256 `32567169...5fdeee`）重新构建，完整保留 `v0.16.13`–`v0.16.16` 全部修复。
- **1. 虚拟 Xbox 360 手柄与键鼠同等安全 (`gamepad.py`、`reflex.py`、`manager.py`、`host.js`、`tools/preset_maker.py`)**：
  - 合入 `SafeGamepadDriver`、`companion_gamepad_act`、OpenCV 模板匹配 + `all`/`any`/`not` 复合条件双 actuator `FastReflexEngine`、`presets/games/action_soulslike_gamepad.json`、`tools/preset_maker.py`。
  - 未锁窗/焦点错误一律拒绝真实手柄输入；F12/急停立即摇杆归零、扳机归零、全键松开；禁止模型工具调用 `reset_stop`；`shouldRetrySidecarCall()` 对非急停 `/companion/gamepad/act` 禁重试，失败提示「是否已执行未知，先看屏幕」；支持 `dryRun`；`close()` 与 `atexit` 自动归中并卸载虚拟手柄对象，不留按住状态。
  - `install.ps1` 的 `-InstallGamepad` 为严格可选开关，仅 pip 安装 `vgamepad>=0.1.0`（MIT），绝不自动下载或安装 ViGEmBus；文档明确注明 **ViGEmBus v1.22.0（BSD-3-Clause）上游已归档停更**。
- **2. 零进程残留与手工启动降级 (`host.js` & `omnivisiond.py`)**：
  - `host.js` 启动 sidecar 使用 `stdio: ['pipe', 'pipe', 'pipe']` 并传入 `--parent-pid <pid> --watch-stdin`，记录真实子进程 `pid`；`Sidecar.stop()` 关闭 stdin 触发优雅清理并在 250ms 后按进程树强杀（Windows `taskkill /PID /T /F`）避免残留 venv 启动器或子进程。
  - `omnivisiond.py` 新增 `--parent-pid` 与 `--watch-stdin` 双看门狗；`_is_stdin_pipe()` 仅在 `stdin` 为真实管道（Windows `FILE_TYPE_PIPE` / POSIX `S_ISFIFO|S_ISSOCK`）时启用 stdin 看门狗，手工终端启动时自动降级不自杀；退出时先停 F12 线程、释放键鼠与手柄再退出。
- **3. 看屏缓存精确化 + `vision_look` 强制重解析 (`omnivisiond.py` & `host.js`)**：
  - `FrameCache` 新增 `1/8` 缩略图差分校验（`shape` 变更、`CACHE_MEAN_DIFF_THRESHOLD=0.8`、`delta>12` 像素数 `>=4`、`32×32` 块均值差 `>5.0`），窗口尺寸变更或局部画面变化时绝不返回旧缓存。
  - `vision_look` 与 `POST /look` 新增 `force: true`（兼容 `noCache` / `bypassCache`），**同时跳过画面缓存（`FrameCache`）与 OCR 框签名缓存（`OcrEngine`）**强制重新抓屏解析。

## v0.16.16 (2026-11-29) — 键鼠禁重试 + 宿主持久化急停扛 DSH 重启 + 弹幕说明与文档收口
- **1. 键鼠操作关闭自动重试，急停保留重试 (`plugin/host.js`)**：
  - 导出 `shouldRetrySidecarCall(path, body, opts)` 并接入 `Sidecar.call()`：对 `/act` 与非 `emergency_stop` 的 `/companion/game/act` 彻底关闭网络错误自动重试，避免第一次已执行而回包丢包导致重复按键/点击；`emergency_stop` 急停调用保留重试。
  - `vision_action` 与 `companion_game_act`（非急停操作）在通信失败时不再抛未处理异常，统一返回包含「是否已执行未知，先看屏幕」的明确提示与 `executionUnknown: true`。
- **2. 弹幕 A（回复自动弹幕）暂不盲改选择器 (`plugin/client.js`)**：按验收要求，本版不改动 DOM 选择器，保留 `[OmniVision] client store & DOM diagnostics` 诊断输出，待拿到真实桌面端控制台日志后再定向修改。
- **3. 弹幕 B（`companion_speak` / `companion_tts`）说明与行为对齐 (`plugin/host.js`)**：停用向无读取方 `/companion/danmaku/push` 队列的无效写入（含 `pollSessionReplies`）；更新 `companion_speak`、`companion_tts` 描述与参数说明，如实标注仅进行 TTS 语音播报、不推送屏幕弹幕层。
- **4. 修正 `install.ps1` 卸载顺序与旧文档版本号**：`install.ps1` 末尾提示改为「先完全退出 DSH 并从 profile 移除插件，再删除插件与数据目录」；更新 `VERSIONS.txt`、`CLAUDE-TEST-GUIDE.md`、`plugin/README.md` 版本号至 `v0.16.16`。
- **5. `sidecar` 不在时下的急停可扛住 DSH 重启 (`plugin/host.js`)**：
  - 新增并导出 `readPersistedEmergencyStop` / `writePersistedEmergencyStop` / `clearPersistedEmergencyStop`。
  - 触发 `companion_game_act { action: 'emergency_stop' }` 或 `/omnivision stop` 时，宿主在调用 sidecar 之前即原子写入 `<dataDir>/emergency_stop.json`；`apply()` 启动时直接读回该文件（损坏时 fail-closed）初始化 `companion.emergencyStopped`，即使 sidecar 缺席且随即重启 DSH，重启后宿主与 sidecar 均保持急停锁定，仅用户 `/omnivision reset` 可清除。

## v0.16.15 (2026-11-29) — 修复 V3j（急停单调同步 + sidecar 缺席下急停恢复后自动补发落盘）
- **修复 V3j 要求①（单调急停同步，`plugin/host.js`）**：抽出并导出 `reconcileEmergencyState()`，修改 `syncEmergencyStateFromData()` 只将 `companion.emergencyStopped` 置为 `true`，**绝不因 sidecar 报 `false` 而清除**；清除急停的唯一路径仍为用户 `/omnivision reset` 命令（及走该命令的面板「解急停」按钮）。
- **修复 V3j 要求②（任意启动路径补发急停落盘，`plugin/host.js`）**：
  - `Sidecar.ensure()` 调整为先检查 `this.starting` 再检查 `this.port`，杜绝并发请求在 `onBoot` 补发急停完成前抢跑放行。
  - `Sidecar._start()` 改为在**每次启动成功**（包括首次启动、首次或多次启动失败后恢复、以及运行期崩溃重启）后 `await this.onBoot(this, info)`；只要宿主 `companion.emergencyStopped === true` 而 sidecar 首行 JSON 报 `emergencyStopped: false`，即先通过 `_rawCall` 向 sidecar 补发 `emergency_stop` 使其锁定并原子写入 `<dataDir>/emergency_stop.json`（补发失败则 fail-closed 停止 sidecar 并拒绝放行）。
  - 运行期任意接口响应出现“宿主已急停但 sidecar 报 `false`”时，也自动触发异步补发落盘。

## v0.16.14 (2026-11-28) — 修复 V3i（急停持久化落盘与宿主同步）+ 缺 SenseVoice 快速降级 + watch 局部块差分
- **修复 V3i（急停状态持久化落盘，`plugin/sidecar/companion/driver.py` & `manager.py` & `omnivisiond.py`）**：
  - 触发急停（含实体 F12、API、斜杠命令）时原子写入 `<dataDir>/emergency_stop.json`（临时文件 + `fsync` + `os.replace`）；sidecar 启动（含崩溃后自动拉起）时立即读回该文件并锁定驱动（若文件存在且损坏则按 fail-closed 保持锁定）；只有用户执行 `/omnivision reset`（`userInitiated: true`）才会删除该文件并解除急停。
  - sidecar 启动首行 stdout JSON 新增 `emergencyStopped` 字段，宿主立即可知磁盘恢复的急停状态。
- **宿主实时同步 sidecar 急停状态 (`plugin/host.js`)**：
  - 新增 `syncEmergencyStateFromData()` 与 `Sidecar.onBoot` 回调，在启动、崩溃重启、`/health`、`/companion/status`、`/companion/events`、`/companion/mode`、`/companion/game/act`、`/act` 全路径实时同步 `companion.emergencyStopped`，确保实体 F12 触发与重启后状态显示和拦截均以实际为准。
- **中文化急停报错 (`plugin/sidecar/companion/driver.py`)**：将英文 `call reset_stop before resuming game input` 替换为 `已急停锁定，请用户执行 /omnivision reset 解除`。
- **修复缺 SenseVoice 时 `/companion/mode` 20 秒超时 (`plugin/sidecar/companion/audio.py`)**：`faster-whisper` 回退默认加 `local_files_only=True`（不再在 `/companion/mode` 请求内同步连 HuggingFace 下载模型导致超时；如需联网下载需显式设 `OMNIVISION_WHISPER_ALLOW_DOWNLOAD=1`），缺本地模型时毫秒级降级为 `vad-only` 并给出明确提示。
- **优化 `watch` 静帧判定 (`plugin/sidecar/companion/capture.py` & `manager.py`)**：启动 `watch` 时重置基线帧 `reset_baseline()`；在原有 64×40 全图均值差分基础上补充 8×5 局部块最大均值差分，并在状态输出中展示 `最近差分/局部差分`，解决局部文字/字幕变化被全图均值稀释导致连续静帧跳过的问题。

## v0.16.13 (2026-11-28) — 修复 V3h（加载即启 sidecar）+ 意外退出自动拉起 + F12 短按防漏 + 窗口未找到报错
- **修复 V3h（插件加载即启动 sidecar，`plugin/host.js`）**：`apply()` 末尾调用 `side.startInBackground('plugin-load')` 非阻塞拉起 sidecar，使插件加载后未调用任何工具前 F12 急停监听即生效；启动失败捕获全部异常，不影响 DSH 启动和普通对话，并通过 `pluginLogger.warn` 与状态返回明确提示「急停热键不可用」。
- **sidecar 意外退出自动拉起与热键失效告警 (`plugin/host.js`)**：监听运行期子进程 `exit` 事件，意外退出时立即告警「急停热键暂时失效」并按退避策略自动拉起（最多 5 次连续重试，存活 15 秒后重置计数；拉起成功由 `onRestart` 恢复急停与 PTT，超过上限则明确提示「急停热键不可用（已失效）」）；插件卸载调用 `side.stop({ permanent: true })` 干净退出不触发重拉。
- **修复 F12 短于 50ms 按键漏检 (`plugin/sidecar/companion/driver.py`)**：轮询间隔由 `50ms` 降至 `15ms`，并同时检查 `GetAsyncKeyState(VK_F12)` 第 15 位（当前按下 `0x8000`）与第 0 位（自上次查询以来按下锁存 `0x0001`，即 `& 0x8001`），启动监听与 `reset_stop()` 时刷新旧锁存避免误触。
- **修复 `watch` / 代打模式指定不存在窗口时静默成功 (`plugin/sidecar/companion/manager.py`)**：`set_mode()` 传入非空 `windowMatch` 且当前系统窗口枚举成功但无匹配窗口时，直接返回 `{ ok: false, error: "WINDOW_NOT_FOUND: ..." }`，不切换模式也不破坏原有状态。
- **更正 `README.md` 卸载顺序**：改为「1. 先从 profile 移除插件 → 2. 再删除插件与数据目录 → 3. 重启验证」。

## v0.16.12 (2026-11-27) — 修复真机 R1 否决缺陷：`/omnivision` 斜杠命令未注册
- **修复斜杠命令注册逻辑 (`plugin/host.js`)**：
  - 将 `commands.register(...)` 参数抽为常量 `COMMAND_DEF`。
  - 优先尝试直接获取 `serviceOf('commands')` 注册（兼容直接暴露与现有离线假宿主）；取不到时自动走可选注入 `ctx.inject(['commands'], (cmdCtx) => ...)`（修复真实 DSH Cordis 因未声明 `commands` 注入导致 `ctx.get('commands') === undefined` 被静默跳过的根因，恢复 `/omnivision reset` 急停复位等全部命令）。
  - 两条路径都不通（无 `commands` 服务、无 `ctx.inject` 或注入回调缺少 `register`）时强制输出 `pluginLogger.warn(...)`，禁止静默失败。
- **修复 `/omnivision profile` 子命令同步与返回值**：改调 `applyProfile(pp, { persist: true })`，同步更新 `runtime.profile` 并返回标准 `kind: 'success'`。
- **逐条对齐 README 命令表与实现**：补充 `status`、`mode status`、`pause`/`resume`、`tts status`、`ptt status`、`profile`、`watch` 等已实现命令；明确标明 `/omnivision speak` 当前仅播报 TTS（不主动推前端弹幕）、`/omnivision danmaku` 主动推前端「未实现」、`/omnivision sanitize`「已退役」。
- **新增命令注册离线单元测试 (`tests/test_host_syntax.mjs` & `tests/test_companion_smoke.py`)**：覆盖 direct stub、Cordis `ctx.inject(['commands'])` stub（断言 `register` 仅调用 1 次且 `name === 'omnivision'`）、以及缺失 `commands` 服务时必走 `warn` 分支且不静默。

## v0.16.11 (2026-11-27) — 响应 v0.16.10 验收报告：修复 T1/T2/T3 与 `install.ps1` 备份防覆盖
- **修复 T1（切换 `allowCloud` 不再丢失急停/窗口锁/PTT 状态）**：移除 `settings/document-updated` 与 `vision_understand` 中切换 `allowCloud` 时的 `side.stop()`，改由 `host.js` 每次调用自动携带 `X-OmniVision-Allow-Cloud` 请求头、`omnivisiond.py` `_cloud_allowed_for()` 与 `/health` 以经鉴权的请求头为准（同时剥离请求体中的 `_hostAllowCloud` 防止伪造），切换即时生效且零状态丢失；另加 `Sidecar.onRestart` 兜底，即使 sidecar 意外崩溃重启也会在放行任何输入前先恢复急停状态（失败则拒绝放行）。
- **修复 T2（切换 `allowCloud` 不丢 PTT 语音，意外重启重置序号并恢复 PTT）**：不重启 sidecar 时事件序号与 PTT 开关完整连续；即使发生意外重启，`onRestart` 也会立即重置 `lastSeq` / `injectedSeqs` 并自动恢复 PTT（失败则明确标关闭并记录原因）。
- **修复 T3（模型视觉能力未知时保留用户合法图片块）**：`resolveModelSupportsImage()` 改为仅当 `llm.resolveModelInfo()` 明确返回数组 `inputModalities` 且不含 `'image'` 时才降级合法 `attachment` 图片块；`llm` 服务缺失、查询抛错或能力字段缺省时均保留用户合法图片块（非法裸 `image_url` 仍一律拦截）。
- **修复 `install.ps1` 备份覆盖问题**：`package.json.omnivision-bak` 已存在时不再覆盖，改写为带时间戳的 `package.json.omnivision-bak.YYYYMMDD-HHmmss`。
- **补全 `tests/test_host_syntax.mjs` 回归断言**：恢复 `findRepeatingTurns`、`rollbackRecordsToSeq`、torn-tail 扫描与 Windows 盘符大小写检查断言，并补充 T3 五种场景与 `allowCloud` 不停 sidecar 断言。

## v0.16.10 (2026-11-27) — 响应 v0.16.9 打回单与打包前补充（claude_veto 1.3 全量对齐）
- **修复 B2（帧清理隔离与精准匹配）**：侧车改为只写入 `<framesDir>/omnivision-frames/` 子目录，`prune_frames_dir` 严格按插件文件名正则（`YYYYMMDD-HHMMSS_mmm*.jpg`、`sheet_<毫秒>.jpg`）清理（同时支持清理旧默认目录中符合命名的历史插件帧），绝不触碰非插件用户图片。
- **修复 V4p / V4m（`allowCloud` 显式授权 + 立即生效 + `/health` `cloudCalls`）**：在 `export const Config` 中新增 `allowCloud`（默认 `false`、`volatile`，只认 DSH 插件 `Config`，任何工具不可修改）；`host.js` 变更时重启 sidecar 且每次 `/understand` 附带实时 `X-OmniVision-Allow-Cloud` 请求头，用户关闭立即生效；未开时任何档位（含 `performance`）、`backend:"cloud"`、`allowCloudFallback` 均拒发对外请求；`/health` 新增 `cloudCalls` 与 `semantic.cloudCalls` 计数并更新拒答文案。
- **修复 V3e（禁止模型工具自解急停）**：从 `companion_game_act` 移除并显式拒绝 `reset_stop`；侧车 `manager.py` 要求 `userInitiated: true`（仅 `/omnivision reset` 与面板「解急停」按钮可传入）。
- **修复 B1 与急停复位 PTT 恢复**：`poll_events()` 返回 `pttEnabled`，`host.js` 在 `passive` 模式下若 PTT 开着保持轮询；急停时停止轮询，用户执行 `/omnivision reset` 后自动恢复 PTT 投递。
- **接入 `llm.resolveModelInfo` 模型视觉能力判断**：`agent/pre-step` 检测到合法 `attachment` 图片块时通过 `ctx.get('llm').resolveModelInfo(provider, model, signal)` 检查 `inputModalities` 是否含 `'image'`（服务缺失、返回 `undefined` 或抛错一律按纯文本降级）；`UserMessage` 兼容无 `role` 字段。
- **附件注册停止盲猜**：从候选服务中移除 `files`，在未拿到 `attachments.saveImages` 准确参数类型前不再猜 15 个方法名，统一安全降级为路径占位并标“未验证”。
- **保留现有弹幕/自动朗读并改用主题变量**：保留 `client.js` DOM 弹幕与 `host.js` `pollSessionReplies`，同时将 `client.js` 写死颜色替换为 `--dsw-alias-*` 主题变量。
- **加固 `tools/repair_dsh_session.mjs`**：`--strip-images --write` 在 0 块可剥离时不写盘；写盘前二次 `statSync` 校验源文件 `size` 与 `mtimeMs`，发生变化即中止（退出码 `4`）防并发写坏会话。
- **修复 V1a（`test_host_syntax.mjs`）**：假宿主 `ctx.logger` 改为可调用函数对象，并补齐 V3e、`allowCloud`、`llm.resolveModelInfo` 与修复工具 0 改动/并发修改测试。

## v0.16.9 (2026-11-27) — 响应 v0.16.8 验收打回：全量修复阻断项 + 工具防呆 + 9 项遗留清零
- **1. 修复 `agent/pre-step` 瀑布钩子签名 (`plugin/host.js`)**：改为 `async function handlePreStep(payload, next)`，先 `const decision = await next()`，仅在 `decision?.kind === 'enter' && Array.isArray(decision.messages)` 时改写消息并返回 `{ ...decision, messages }`；同步补齐 `payload.modelSelection` 模型能力读取，并按真实瀑布签名重写 `tests/test_host_syntax.mjs`（含假 Cordis 宿主端到端调用验证）。
- **2. 加固 `tools/repair_dsh_session.mjs` 防止误操作丢数据**：未知参数（如 `--dryrun`）直接报错退出；修改模式默认**仅试跑不写盘**，需显式加 `--write` 才落盘；任何覆盖已存在文件（含 `--out` 指向原文件）前一律强制先备份；醒目打印丢弃行数与尾部截断丢弃字节数；默认拦截会清空整段会话的回滚（如 `--rollback-seq 0` 或仅剩头记录），需显式加 `--force`。
- **3. 9 项遗留问题全部清零**：
  - **许可证合规**：`THIRD-PARTY-NOTICES.md` 与 `README.md` 将 `OmniParser icon_detect` 权重如实更正为 **AGPL-3.0**（非 MIT），`install.ps1` 支持删除该目录后自动回退 OpenCV；
  - **性能档位透传**：`host.js` 将 `cfg.runtime = runtime` 传入 `Sidecar`，启动时准确透传 `--profile energy|standard|performance`；
  - **修复 `look_frame` `NameError`**：`omnivisiond.py` 为 `look_frame()` 补齐 `icon_engine` 参数并从两处调用点透传；
  - **本地失败不再私自上云**：`omnivisiond.py` `backend=local` 回退链默认改为 `["local", "off"]`（需显式传 `allowCloudFallback: true` 才允许上云）；
  - **未锁窗禁发真键鼠**：`driver.py` 非 `dryRun` 真输入强制要求 `locked_hwnd` 已锁定且等于前台窗口，否则抛 `WINDOW_NOT_LOCKED`；
  - **F12 急停自动切回待机**：`driver.py` 触发急停回调 `CompanionManager._handle_emergency_stop()`，立即停循环/停反射/停音频/掐 TTS 并切回 `passive`，`host.js` 同步停止轮询；
  - **`vision_action` 接入急停锁**：`omnivisiond.py` `Service._act_one()` 与 `act()` batch 每步前均检查 `emergency_stop_event`；
  - **本地 HTTP 接口加 Bearer 鉴权 + 去通配符 CORS**：`omnivisiond.py` 启动随机生成 32 字节 hex Token（经私有 stdout 管道传给 `host.js`，绝不外泄），全路由校验 `Authorization: Bearer`（缺/错返 HTTP 401），移除 `Access-Control-Allow-Origin: *` 与 `client.js` 无鉴权直连；
  - **截图自动清理**：`omnivisiond.py` 与 `capture.py` 新增 `prune_frames_dir`（默认上限 200 张 / TTL 24h，启动与定时自动清理，另开放 `POST /frames/prune`）。

## v0.16.8 (2026-11-26) — 离线修复脚本 4 项模拟审计加固
- **修复 Windows CLI 静默不输出风险 (`tools/repair_dsh_session.mjs`)**：Windows 下 `isMain` 入口判定改为忽略盘符大小写比较，防止 `f:\...` 与 `F:\...` 导致命令静默退出。
- **修复 RFC 8878 Skippable Frame 解包异常**：`scanZstdFrames()` 单独统计 `skippableCount` 且不把跳帧混入数据帧 `ranges`，避免 `decodeSessionFrames` 对空跳帧抛错。
- **加固 `--find-repeats` 角色过滤**：`extractAssistantTextFromRecord()` 显式排除 `user`/`tool`/`system` 角色，防止含 `assistant` 字样的工具回调事件被误判为助手复读。
- **加固 `--rollback-seq` 防误清空护栏**：兼容 `*/turn/end` 与 `*/step/end` 变体；若历史中不存在任何 `turn/end`/`step/end`，不再静默回退到第 0 行头记录清空整段会话，而是保留指定截断点并给出明确告警。

## v0.16.7 (2026-11-26) — 离线工具新增「复读机定位 (`--find-repeats`)」与「安全截断回滚 (`--rollback-seq`)」
- **新增 `--find-repeats` 只读复读诊断 (`tools/repair_dsh_session.mjs`)**：基于字符 2-gram Jaccard 与子串包含度扫描窗口内连续助手回复，同时检测单条长回复内的句内死循环；直接输出疑似复读的轮次、`seq`、相似度、摘要以及复读前最后一个干净 `turn/end` 的推荐回滚 `seq`。
- **新增 `--rollback-seq <N>` 安全截断回滚 (`tools/repair_dsh_session.mjs`)**：默认自动向前回退对齐最近的干净 `turn/end`（或 `step/end`）边界，防止把 `tool_call` / `turn/start` 截成孤儿；保留原多帧 zstd 重打包自检与 `.before-rollback` 自动备份，并提醒清理过期的 `session_projcache`。

## v0.16.6 (2026-11-26) — 实机 `guard.log` 边界校准 + 加固版离线会话日志修复工具
- **按 `guard.log` 实测校准防毒边界（杜绝夸大承诺）**：
  - 实机验证确认 `ctx.on('agent/pre-step', ...)` 的 `decision.messages` 仅包含本轮新增消息（实测 `msgs=2`），历史事件由 DSH 核心在请求组装阶段直接从 `session.v4.jsonl.zstd` 投影，任何插件钩子均无法改写存量历史。
  - 统一修正 `host.js`、`README.md`、`CHANGELOG.md` 措辞为：**「防止新毒：DSH 原生 `attachment` 注册注入 + `agent/pre-step` 增量前置拦截」**；明确告知存量毒会话应归档开新会话，或停机走离线脚本修复。
- **新增离线会话体检与修复工具 (`tools/repair_dsh_session.mjs`)**：
  - 采用标准 RFC 8878 Zstandard 帧头/块扫描器 `scanZstdFrames()` 替代暴力 `indexOf(magic)` 切帧，杜绝压缩字节碰撞误切。
  - 严格遵守 DSH `assertZstdHeaderFrame` 铁律：首帧仅放 1 行头记录、后续每 200 条一帧并启用 `ZSTD_c_checksumFlag: 1`，落盘前强制跑满三项自检（帧扫通、首帧单行、内容逐字节一致）并自动备份。
  - 支持 `--verify`（只读体检）、`--repair-frames`（修复单巨帧导致侧栏消失）、`--strip-images`（结构化剥离 `agent/inbox/spliced` / `user/message` 里的 `image_url` 毒块，不误伤正文代码示例）。

## v0.16.5 (2026-11-26) — 遵循 DSH 官方三定律：改用 `agent/pre-step` 安全网拦截 + 退役 `sanitize` + CI 跨平台修复
- **架构转向（从「扫描改写历史」改为「`agent/pre-step` 合法拦截」）**：
  - 严格遵循 DSH `practices.md` 三定律（`session.v4.jsonl.zstd` 事件日志禁止改写、`agent/request` 不可改 `messages`、仅 `agent/pre-step` 可重写 `{ ...decision, messages }`）。
  - 注册 `ctx.on('agent/pre-step', ...)` 安全网钩子：自动以不可变方式克隆重写消息数组——对本轮新增消息一律降级非法 `image_url` / `input_image` / 裸 `image` 块，并在路由目标模型无图像能力时降级 `attachment` 图片块（注：v0.16.6 实机 `guard.log` 已证实 `agent/pre-step` 仅含本轮增量消息、不含存量历史）。
  - 保留根因 A 的 DSH `attachments` 服务原生注册注入（`{ type: "image", attachment: { attachmentId } }`），彻底退役无效的 `companion_sanitize` 工具与前端「清图片块」按钮。
- **跨平台测试修复（`tests/test_companion_smoke.py` `test_08`）**：补充 `omnivisiond.SERVICE.companion.driver._foreground_override = 1001`，修复在 Windows 真机或 Windows CI 下锁窗口后因真实前台 HWND 不匹配触发 `WINDOW_FOCUS_LOST` 导致必挂的问题。

## v0.16.4 (2026-11-26) — 根治 `image_url` 炸序列化 + 反假安全深度扫描 + CI 测试修复
- **根因 A 修复（彻底删除裸 `image_url` 注入，改为 DSH 原生附件格式）**：按 DSH 核心序列化器要求（`if (block.type !== "image") return unsupported(...)`），完全移除 OpenAI 裸 `image_url` 与无附件的裸 `image` 分支；`attachImage: true` 时仅通过 DSH `attachments` 服务注册并注入 `{ type: "image", attachment: { attachmentId } }`，若 `attachments` 服务不可用或注册未返回 `attachmentId` 则直接降级为文本路径占位，从源头杜绝切模型红字。
- **根因 B 修复（深度图遍历扫描 + 严禁扫空报平安）**：`discoverSessionMessageContainers` 从写路径全部运行时根（`agent.session`、`agent.state`、`agent`、`sessions`、`sessionController`）深度遍历数组 / `Map` / 字典与零参读取方法；当 `scannedContainers === 0` 或 `scannedMessages === 0` 时返回 `ok: false, unverified: true` 并打印对象 `own/proto keys` 快照（同时写入 `lastAttachError`），彻底杜绝假安全。
- **根因 C 修复（`tests/test_host_syntax.mjs` Windows & CI 修复）**：补齐 `pathToFileURL` 导入并使用 `pathToFileURL(...).href` 动态导入 `host.js`，同时补充嵌套 `Map` 冻结容器、反假安全与 `registerDshImageAttachment` 单元测试。

## v0.16.3 (2026-11-26) — 修复 frozen 会话数组导致 `companion_sanitize` 崩溃
- **修复 `sanitizeSessionImages` 对 DSH 0.2.2 只读 `message.content` 数组原地赋值抛 `TypeError` 的 Bug**：不再逐格写 `m.content[i]`，改为 `.map()` 构造新数组并按 5 级策略逐级 `try/catch` 整替换（`m.content` → `item.message/data` → `list[idx]` → `owner[key]` → 非冻结兜底），同时扫描 `agent.session` 与 `agent.state`/`agent`，单条失败绝不中断整个清理流程，并准确返回 `found / replaced / frozenSkipped / strategies` 诊断信息。

## v0.16.2 (2026-11-26) — 实机复测三项问题彻底收口版
- **彻底打通真实回复弹幕 (`host.js` + `client.js`)**：
  - `host.js` 新增常驻 `replyWatcher`（不再局限于 `agent.followup` 或 `speak`，普通对话回合结束后也会自动把非 `[SILENT]` 回复推入 `/companion/danmaku/events`），且完整兼容 DSH 0.2.2 的 `{ type: 'message', message: { role: 'assistant', content } }` 包装会话结构。
  - `client.js` 新增 `MutationObserver` 监听 `<main>` 内的新增文本块（不再强依赖特定 CSS 类名），并补充一次性 DOM `data-*` 属性诊断日志。
- **彻底修复 `attachImage` 切回 `deepseek-flash` 卡死会话 (`host.js`)**：
  - 发送前检查模型能力（`inspectModelImageSupport`）：纯文本模型或 DeepSeek Messages 协议族自动降级为路径占位，且支持图像模型时默认改用 DSH 原生 `{ type: 'image' }`（不再默认注入会炸 DeepSeek 的 `image_url`）。
  - 新增会话原地抢救工具 `companion_sanitize`、斜杠命令 `/omnivision sanitize` 与面板「清图片块」按钮，以及报错时自动清理重试机制，切模型再也不丢会话。
- **解决 `watch` 连推多帧堵塞会话 (`manager.py` + `host.js` + `client.js`)**：
  - Sidecar 与 Host 双端自动合并未消费的积压 `watch_frame`/`game_frame`（保留最新帧 + 拼接全部台词，绝不合并 `ptt_voice`）。
  - 面板新增醒目 **「⏸ 暂停推送 / ▶ 恢复推送」** 一键开关（对应 `/omnivision pause` / `/omnivision resume`，支持永久暂停直到手动恢复）。

## v0.16.1 (2026-11-26) — 实机 3 项问题精准修复版
- **彻底修通弹幕层 (`client.js` + `host.js` + `omnivisiond.py`)**：升级为「三路冗余弹幕引擎」——① Sidecar 本地 CORS 队列直拉（`127.0.0.1:<port>/companion/danmaku/events`，同时同步实时模式与开关状态，零对话刷屏）；② 对话区 DOM 稳定期监听（不依赖 DSH 0.2.2 内部 store 结构，流式输出稳定 1.1s 后自动上屏）；③ 深度兼容 Store 读取 + 一次性 Console 诊断日志 + 面板「测弹幕」一键按钮；移除本地 `mode === 'passive'` 误拦截（避免工具调用切 `watch` 后前端未感知而不弹）。
- **修复 TTS 首次 speak 静默问题 (`tts.py` + `manager.py` + `host.js`)**：显式调用 `companion_speak` / `companion_tts {action:"speak"}` / `/omnivision speak` 时默认 `autoEnable: true`（若 TTS 尚未开启自动开启并提示 `已自动开启 TTS`），同时给 `companion_tts` 补齐 `speak` action 与返回文案；后台自动播报仍尊重开关状态。
- **修复并增强图片直传 `attachImage` (`manager.py` + `host.js`)**：`watch`/`game` 循环在仅有台词触发且 DXGI 返回静帧 `None` 时自动执行一次兜底抓屏，确保每条推帧事件都携带真实 `frame` 路径；`host.js` 依次兼容 OpenAI `image_url` 与 DSH `image` 两种多模态块格式，并在状态栏输出 `图片直传:开(成功X/回退Y)` 与失败原因日志。

## v0.16.0 (2026-11-26) — 连麦追剧与弹幕发声闭环版
- **新增流式语音播报引擎 (`companion/tts.py`)**：支持 Edge-TTS、GPT-SoVITS、Fish-Speech、CosyVoice 与免依赖 Windows SAPI 兜底；按标点分句队列播报，自动过滤 `[SILENT]`，触发 Barge-in 或快捷键插话时瞬间打断。
- **新增按住说话语音插话 (`companion/ptt.py`)**：直接复用已下载的本地 SenseVoiceSmall（零额外模型体积），按下热键（默认 `Right Alt`）立刻暂停推帧 + 掐断 TTS + 麦克风录音，松手即转写注入会话。
- **新增真实回复弹幕桥与直传图片选项**：`client.js` 鼠标穿透弹幕层接通当前会话助手回复（自动过滤 `[SILENT]` 与 Markdown 噪声，可调字号并支持联动自动 TTS）；`companion_mode` 新增 `attachImage` 开关支持 base64 图片直传并自动回退。
- **新增工具与命令**：`companion_speak`、`companion_tts`、`companion_ptt`，以及 `/omnivision speak|tts|ptt|danmaku`。
- **仓库工程化**：新增 `.gitignore`、GitHub Actions CI (`.github/workflows/ci.yml`)、`LICENSE`、`THIRD-PARTY-NOTICES.md`、`CONTRIBUTING.md`、`CHANGELOG.md`。

## v0.15.3 — 开源发布基线
- 完成四模式状态机（`passive`/`watch`/`game_turn`/`game_action`）、2×2 宫格图、WASAPI + SenseVoiceSmall、硬件扫描码三层安全锁与默认干跑快反射；修复 `install.ps1` 配置自检与 Sidecar 瞬断重试。
