# 第三方组件与许可（THIRD-PARTY NOTICES）

本项目的自有代码采用 **MIT License**（见根目录 `LICENSE`）。以下组件及模型为第三方作品，各自遵循其适用许可。根目录 MIT 声明不覆盖第三方作品；本清单为当前披露记录，尚不代表全部第三方资产及其分发义务已完成核查。

---

## Python 依赖

| 组件 | 用途 | 许可 | 说明 |
|---|---|---|---|
| [RapidOCR](https://github.com/RapidAI/RapidOCR)（`rapidocr_onnxruntime`） | PP-OCRv4 文字识别 | Apache-2.0 | 本项目使用其 det/cls/rec 推理管线 |
| [ONNX Runtime](https://github.com/microsoft/onnxruntime)（`onnxruntime`） | 所有 ONNX 模型推理 | MIT | |
| [uiautomation](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows) | Windows UIA 结构树 | Apache-2.0 | |
| [OpenCV](https://github.com/opencv/opencv-python)（`cv2`） | 图像处理 | Apache-2.0 | |
| [Pillow](https://github.com/python-pillow/Pillow)（`PIL`） | 截图/图像编码 | HPND（历史 MIT 系） | |
| [NumPy](https://github.com/numpy/numpy) | 数值计算 | BSD-3-Clause | |
| [PyYAML](https://github.com/yaml/pyyaml)（`yaml`） | 配置解析 | MIT | |
| [dxcam](https://github.com/ra1nty/DXcam)（可选） | DXGI 高速抓屏 | MIT | `-InstallCompanionExtras` 按需安装 |
| [PyAudioWPatch](https://github.com/s0d3s/PyAudioWPatch)（可选） | WASAPI 回环内录 | MIT | 同上 |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（可选） | 本地语音转写 | Apache-2.0 | 同上 |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper)（可选兜底） | 本地语音转写备选 | MIT | 同上 |

## 模型权重

| 模型 | 用途 | 许可 | 来源 |
|---|---|---|---|
| PP-OCRv4（det / rec / cls） | 文字识别 | Apache-2.0 | [RapidOCR models](https://github.com/RapidAI/RapidOCR) |
| OmniParser `icon_detect`（旧版 YOLOv8，社区 ONNX 导出） | UI 图标检测 | AGPL-3.0（上游权重；具体 ONNX 授权链待核查） | [上游模型卡](https://huggingface.co/microsoft/OmniParser-v2.0) / [模型许可证](https://huggingface.co/microsoft/OmniParser-v2.0/blob/main/icon_detect/LICENSE) |
| SenseVoiceSmall（int8） | 中文/多语语音转写 | Apache-2.0 | [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（模型分发） |

**模型分发方式（本仓库当前基线）：** `models/rapidocr/` 的 OCR 权重与 `models/omniparser-icon/` 的图标权重已随仓库提供，安装器从本地包复制到数据目录；默认发行包包含这些轻量模型。SenseVoiceSmall 语音模型不在默认包内，由 `install.ps1 -InstallCompanionExtras` 按需下载（`-SkipSenseVoiceModel` 可跳过）。

**许可说明更正（2026-12-05）：** 旧版 `icon_detect` 的上游许可不是 MIT，早期对应条目的 MIT 标记及“模型权重不打包”的笼统描述不准确。本仓库的 `models/omniparser-icon/model.onnx` 为社区导出版本（见 `plugin/docs/DETAIL.md`），其原始权重来源、转换记录、适用许可及对应分发义务仍需核查。本次文档更正不构成对当前或历史分发合规性的确认，也不改变权重、安装方式或运行行为。

## 架构参考（仅思路，无代码）

- [dsh-screen-attention](https://github.com/EXarchive/dsh-screen-attention)：DirectML 推理后端选择、硬编码扫描码边界等设计思路（AGPL-3.0，本项目**未链接其代码**，仅学习架构）
- [screen-use](https://github.com/tongriyaotxt/screen-use)：策略链（UIA → 视觉兜底）思路
- [dsh-dsgirl](https://github.com/xiazhiyehuo/dsh-dsgirl)：`hear` 的「人声/音乐/环境音」语义判断思路
- [dsh-feiyu-commander](https://github.com/yuanstarstar/dsh-feiyu-commander)：SenseVoice 模型复用路径思路

## 声明

- 本项目仅用于**单机/离线游戏与允许自动化的场景**；严禁用于含内核级反作弊的联机游戏。
- 本项目不包含任何第三方 API Key；语音合成等服务需用户自备凭据。
