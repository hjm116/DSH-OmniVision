# 第三方组件与许可（THIRD-PARTY NOTICES）

本项目的自有代码采用 **MIT License**（见根目录 `LICENSE`）。以下组件及模型为第三方作品，各自遵循其适用许可。根目录 MIT 声明不覆盖第三方作品；本清单为当前披露记录，尚不代表全部第三方资产及其分发义务已完成核查。

---

## Python 依赖

| 组件 | 用途 | 许可 | 说明 |
|---|---|---|---|
| [RapidOCR](https://github.com/RapidAI/RapidOCR)（`rapidocr_onnxruntime`） | PP-OCRv4 文字识别 | Apache-2.0 | 本项目使用其 det/cls/rec 推理管线 |
| [ONNX Runtime](https://github.com/microsoft/onnxruntime)（`onnxruntime`） | 所有 ONNX 模型推理 | MIT | |
| [uiautomation](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows) | Windows UIA 结构树 | Apache-2.0（审查样本 2.0.29） | 运行时可选，所查安装器未主动安装 |
| [OpenCV](https://github.com/opencv/opencv-python)（`cv2`） | 图像处理 | OpenCV 库 Apache-2.0；打包脚本 MIT；FFmpeg 等另计 | 通常由 RapidOCR 依赖引入，实际 wheel 的原生组件及告知须按版本核对 |
| [Pillow](https://github.com/python-pillow/Pillow)（`PIL`） | 截图/图像编码 | MIT-CMU（审查样本 12.3.0 / 13.0.0；历史版本另核） | [13.0.0 原文](https://github.com/python-pillow/Pillow/blob/13.0.0/LICENSE) |
| [NumPy](https://github.com/numpy/numpy) | 数值计算 | BSD-3-Clause | |
| [PyYAML](https://github.com/yaml/pyyaml)（`yaml`） | 配置解析 | MIT | |
| [dxcam](https://github.com/ra1nty/DXcam)（可选） | DXGI 高速抓屏 | MIT | `-InstallCompanionExtras` 按需安装 |
| [PyAudioWPatch](https://github.com/s0d3s/PyAudioWPatch)（可选） | WASAPI 回环内录 | Apache-2.0（审查样本 0.2.12.9） | [原文](https://github.com/s0d3s/PyAudioWPatch/blob/v0.2.12.9/LICENSE.txt)；含 PortAudio，原生组件另核 |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（可选） | 本地语音转写 | Apache-2.0 | 通过 `-InstallCompanionExtras` 按需安装 |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper)（可选兜底） | 本地语音转写备选 | MIT；模型、VAD 及原生依赖另核 | 运行时可选，所查安装器未主动安装 |
| [edge-tts](https://github.com/rany2/edge-tts)（较新发行附件） | 在线语音合成 | LGPL-3.0-only AND MIT（审查样本 7.4.2，按文件适用） | [原文](https://github.com/rany2/edge-tts/blob/7.4.2/LICENSE)；服务与输出条款另核 |
| [vgamepad](https://github.com/yannbouteiller/vgamepad)（v0.17.10 可选） | 虚拟手柄 | MIT（主体）；ViGEmClient MIT、ViGEmBus BSD-3-Clause | 可间接携带并启动旧 MSI，见下文 |

## 模型权重与字典

以下字节指纹、张量比对与发行附件对照来自 2026-12-05 Codex 独立静态审查；并不表示本轮文档修改重新执行了所有实验，也不证明全部授权义务已经履行。

### 随仓库及四个已审查的公开发行附件交付

| 路径（相对仓库根目录） | 字节数 | SHA256 | 许可与来源 |
|---|---:|---|---|
| `models/omniparser-icon/model.onnx` | 12,136,163 | `199626646b896fc40be49f30185f8c03a7ad066c24cb9ab73c17d0c6f3521f2c` | [Xenova 社区导出](https://huggingface.co/onnx-community/OmniParser-icon_detect/blob/eca925a31e6ffd99d25cd50de9c344f2bd5f239c/onnx/model.onnx)（2024-11-01）；证据指向 Microsoft OmniParser v1 的 [AGPL-3.0 检测权重](https://huggingface.co/microsoft/OmniParser/blob/9a02350f935534e9c9c29d0e6f28e4d1aff36a5c/icon_detect/LICENSE) |
| `models/omniparser-icon/config.json` | 28 | `3d387ccf81a4b898737d99ea69009e756e92e06de55fbc71b5323c9e9a942435` | [社区配置原件](https://huggingface.co/onnx-community/OmniParser-icon_detect/blob/c85c12777c40d51f22246579d37eef1126f3c311/config.json)；未找到独立许可文本 |
| `models/rapidocr/ch_PP-OCRv4_det_infer.onnx` | 4,745,517 | `d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9` | PP-OCRv4 mobile det，Apache-2.0 |
| `models/rapidocr/ch_PP-OCRv4_rec_infer.onnx` | 10,857,958 | `48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b` | PP-OCRv4 mobile rec，Apache-2.0 |
| `models/rapidocr/ch_ppocr_mobile_v2.0_cls_infer.onnx` | 585,532 | `e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c` | PP-OCR mobile v2.0 方向分类，Apache-2.0 |
| rec ONNX 内嵌 `metadata_props.character` | 26,249 | `28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7` | 与 [PaddleOCR v2.7.3 字典](https://github.com/PaddlePaddle/PaddleOCR/blob/v2.7.3/ppocr/utils/ppocr_keys_v1.txt) 字节一致，Apache-2.0 |

**图标模型归属与边界：** 上游权重 Microsoft，社区 ONNX 和配置由 Xenova 发布。参见 [v1 模型卡](https://huggingface.co/microsoft/OmniParser/blob/9a02350f935534e9c9c29d0e6f28e4d1aff36a5c/README.md)、[v1 权重对照](https://huggingface.co/microsoft/OmniParser/blob/9a02350f935534e9c9c29d0e6f28e4d1aff36a5c/icon_detect/model.safetensors)、[上游模型许可](https://huggingface.co/microsoft/OmniParser/blob/9a02350f935534e9c9c29d0e6f28e4d1aff36a5c/icon_detect/LICENSE)。独立审查确认社区制品与本库同字节；时间及张量证据指向 v1。原社区目录未发现独立 LICENSE，确切 checkpoint、转换命令、转换权及对应源码交付方式仍须核实。此前 v2.0 溯源及 MIT 标记有误。随本次文档更新提供 [GNU AGPL v3 全文](licenses/AGPL-3.0.txt)（GNU FSF 标准文本，与所存许可原件仅末尾换行差异），不表示已经取得额外授权或履行全部对应源码义务。是否为独立作品集合、组合作品及对应源码范围仍须评估；用户选装或外置下载本身不能证明义务已隔离。

**OCR 归属：** 权重来自 Baidu / 适用 PaddleOCR 权利人，转换及打包归 RapidOCR Authors；三份 ONNX 与 RapidOCR 1.4.4 wheel 及 ModelScope v3.10.0 注册资产同字节。参见 [固定模型注册表](https://github.com/RapidAI/RapidOCR/blob/14d12ff9cc7f7c8354871e49811bd9fbde4860b0/python/rapidocr/default_models.yaml#L311-L370)、[固定模型许可与署名说明](https://github.com/RapidAI/RapidOCR/blob/14d12ff9cc7f7c8354871e49811bd9fbde4860b0/python/MODEL_LICENSES.md)、[PaddleOCR 原许可](https://github.com/PaddlePaddle/PaddleOCR/blob/v2.7.3/LICENSE) 与 [RapidOCR 1.4.4 原许可](https://github.com/RapidAI/RapidOCR/blob/v1.4.4/LICENSE)。保留原文：[PaddleOCR Apache-2.0](licenses/PaddleOCR-Apache-2.0.txt)、[RapidOCR Apache-2.0](licenses/RapidOCR-Apache-2.0.txt)。目前仅确认与上游转换制品一致，首次下载入口和历史修改记录仍待确认；如有修改，需保留实际修改记录及适用告知。RapidOCR 模型许可说明不自动覆盖字体、字典等其它资源，内嵌 PaddleOCR 字典以其独立字节对照及上游许可作为依据。

### 按需下载或用户提供

SenseVoiceSmall 官方权重来自 Alibaba Group / iic（FunAudioLLM / FunASR），[官方模型卡](https://huggingface.co/FunAudioLLM/SenseVoiceSmall) 的 `license_link` 明确指向 [FunASR 模型许可协议](https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE)，不同于 sherpa-onnx 推理库的 Apache-2.0。ONNX 转换发布者为 csukuangfj / k2-fsa；固定修订 `2365baeacb507f821a0c8120fcee3d484dba7a07` 的 [转换 LICENSE](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/blob/2365baeacb507f821a0c8120fcee3d484dba7a07/LICENSE) 实际指向 [FunASR README 的许可章节](https://github.com/modelscope/FunASR?tab=readme-ov-file#license)。转换件及词表的授权范围仍待确认。

| 下载资产 | 字节数 | SHA256（审查日样本） |
|---|---:|---|
| [model.int8.onnx](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/blob/2365baeacb507f821a0c8120fcee3d484dba7a07/model.int8.onnx) | 239,233,841 | `c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51` |
| [tokens.txt](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/blob/2365baeacb507f821a0c8120fcee3d484dba7a07/tokens.txt) | 315,894 | `f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc` |

独立审查报告记录固定 HF 修订、HF main 及镜像在审查日返回相同文件；历史用户缓存尚未核验。词表可从官方 tokenizer 重现，但专门适用于词表的授权范围仍待确认。[FunASR v1.0 历史文本](https://github.com/modelscope/FunASR/blob/75ddde7acd49cb6940de339cf7de24297f0826c2/MODEL_LICENSE) 早于 [v1.1 现行参考文本](https://github.com/modelscope/FunASR/blob/58830eca4012644aac0c3218c3ccc7d98f003fda/MODEL_LICENSE)；后者要求注明出处与作者并保留模型名，并有其他条款。首次授予与修订的具体适用、商业使用解释及转换授权范围待确认，参见 [仍待解释的议题](https://github.com/QwenAudio/SenseVoice/issues/334)。不将本说明视为商业授权保证。

faster-whisper 是可选兜底：审查样本的 Systran small/base/tiny 模型卡标 MIT，OpenAI Whisper 权重为 MIT；Silero VAD、tokenizer、PyAV/FFmpeg、CTranslate2 原生二进制及用户自定义权重需分别登记。较新附件默认限制模型联网下载，显式配置及既有缓存仍会影响实际使用件。GPT-SoVITS、Fish-Speech、CosyVoice 预设指向用户配置的服务，并不等于随包分发这些服务端模型或音源；服务、具体权重、参考音频与声线的许可另核。

## 分发与历史发行说明（2026-12-05）

仓库基线为 `06f5a8058e50a27a6364fa472a6da717c912637e`，其插件版本字段为 0.15.3。四个实际附件均有与其 Tag 不同的文件；八个自动生成源码归档则与对应 Tag 文件树一致（独立审查结果）。不得以 Tag 源码推断自定义 ZIP 全部内容。

| 公开附件 | Tag 指向 | 附件 SHA256 |
|---|---|---|
| v0.15.3 | `8efc1b94800adeeaf67ea812e5960c764e3056d4` | `c75d81a970007f1ca2e71e58023560af20b56f22bef3ebcb793a4a356b62e71d` |
| v0.16.15 | `61dd4a2f9b70770b9b65c30e6651b3dc6ddc8dce` | `c2c77b6d3f4371133b15b7bc5949f4cf7b7ac8950c8543b8dc1665562ef253ee` |
| v0.16.16 | `06f5a8058e50a27a6364fa472a6da717c912637e` | `32567169e30ae2ff53a016b72f8df35532f6f9496155fd1a882d847508f5deee` |
| v0.17.10 | `06f5a8058e50a27a6364fa472a6da717c912637e` | `527a453bd41f5001a32165237db4ae29d912f4fad65d1e282a7215ae29255616` |

四个实际附件均包含上述图标及 OCR 权重，未包含 SenseVoiceSmall 模型和词表；审查未见 AGPL、Apache-2.0 完整许可文本。v0.15.3 附件误标图标 MIT、语音 Apache-2.0，并笼统声称权重未随包；三个较新附件已披露图标 AGPL 等，但仍缺交付材料。此次仅更正仓库披露，不改变历史附件或 Tag；公开分发处置、构建输入及对应源码义务待负责人确认。根目录许可材料尚未证明随安装后资产保留。

安装器将随包模型复制到数据目录，OCR 模型也可能覆盖 venv 中的副本。较新附件缺图标权重时可能保留旧数据目录模型；SenseVoiceSmall 的可变 main 下载入口、大小/存在性检查和缓存复用没有固定版本、SHA256 及配对验证，`-SkipSenseVoiceModel` 只跳过下载，不保证运行时忽略缓存。未来需要单独核查新装、升级与实际加载件。

**v0.17.10 可选手柄安装提示：** 该附件 `-InstallGamepad` 调用未锁定的 `vgamepad>=0.1.0`。独立审查确认 vgamepad 0.1.0 与 0.2.0 的源码发行件随附 ViGEmBus 1.17.333 MSI，并在未检测到驱动且满足上游条件时可能启动系统安装程序。OmniVision ZIP 本身不含 MSI；实际用户环境未实机验证。vgamepad 主体 [MIT](https://github.com/yannbouteiller/vgamepad/blob/v0.2.0/LICENSE)，ViGEmClient [MIT](https://github.com/nefarius/ViGEmClient/blob/master/LICENSE)，ViGEmBus [BSD-3-Clause（1.17.333）](https://github.com/nefarius/ViGEmBus/blob/setup-v1.17.333/LICENSE)。此前“不会自动安装驱动”不能保证整条依赖安装链；若不希望触发，请暂勿使用该可选安装路径。驱动版本与同意边界须另行整改及实机验收。

**依赖及非模型资产边界：** 默认发行附件未包含 Python wheel、Node 依赖树、系统字体或宿主。实际 Python 直接/传递依赖及 DLL 由安装环境决定（包括 OpenCV/FFmpeg、Shapely/GEOS、NumPy/OpenBLAS 等），离线 wheelhouse 需单独审查。Node 侧由 DSH profile 提供 schema、React 与其它宿主组件，实际版本与许可依赖 profile lock 和宿主构建。预设、提示词、SVG、字体及外部脚本来源仍待核对。CI 目前不是资产许可证发布门禁。上述说明不构成全部依赖、历史发行或具体法律义务的验收通过。

## 架构参考（原项目声明为思路借鉴，来源待完整核查）

- [dsh-screen-attention](https://github.com/EXarchive/dsh-screen-attention)：DirectML 推理后端选择、硬编码扫描码边界等设计思路（[固定修订根许可 MIT](https://github.com/EXarchive/dsh-screen-attention/blob/35cf0c3b44a67176f476aba4488ccd2aa609aec7/LICENSE)；其权重等资产可能另有许可，具体来源另核）
- [screen-use](https://github.com/tongriyaotxt/screen-use)：策略链（UIA → 视觉兜底）思路
- [dsh-dsgirl](https://github.com/xiazhiyehuo/dsh-dsgirl)：`hear` 的「人声/音乐/环境音」语义判断思路
- [dsh-feiyu-commander](https://github.com/yuanstarstar/dsh-feiyu-commander)：SenseVoice 模型复用路径思路

独立审查的源码抽样没有发现达到其所设连续相同行阈值的片段，不等于已证明所有实现来源。共同模型/字典可追溯至 RapidOCR/PaddleOCR，实际获取路径及文档所提外部脚本 `qwen-ask.py` 仍需核查。

## 声明

- 本项目仅用于**单机/离线游戏与允许自动化的场景**；严禁用于含内核级反作弊的联机游戏。
- 本项目不包含任何第三方 API Key；语音合成等服务需用户自备凭据。
