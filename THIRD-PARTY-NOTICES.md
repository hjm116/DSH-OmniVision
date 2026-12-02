# Third-Party Notices

OmniVision Companion's own source code (`plugin/`, `tools/`, `presets/`, `tests/`, `install.ps1`) is licensed under the **MIT License** (see `LICENSE`).

Bundled and optional third-party models/dependencies remain governed by their respective upstream licenses:

| Component | Path / Delivery | License | Notes |
| :--- | :--- | :--- | :--- |
| **OmniParser `icon_detect` weights** | `models/omniparser-icon/model.onnx` (bundled, optional) | **AGPL-3.0** | Fine-tuned from Ultralytics YOLOv8 (`microsoft/OmniParser`). **NOT MIT.** Subject to AGPL-3.0 obligations if redistributed/served as part of a combined work. If you require strictly permissive MIT/Apache assets only, delete `models/omniparser-icon/` before installation or redistribution — OmniVision automatically falls back to OpenCV contour detection. |
| **RapidOCR / PP-OCRv4** | `models/rapidocr/*.onnx` (bundled) | **Apache-2.0** | PaddleOCR / RapidOCR ONNX inference weights. |
| **ONNX Runtime** | Installed via pip | **MIT** | CPU inference runtime. |
| **sherpa-onnx & SenseVoiceSmall** | Optional (`-InstallCompanionExtras`) | **Apache-2.0** / **FunAudioLLM Model License** | Downloaded on demand (~228 MB); not bundled in the release zip. |
| **dxcam** | Optional (`-InstallCompanionExtras`) | **MIT** | Windows DXGI Desktop Duplication capture. |
| **PyAudioWPatch** | Optional (`-InstallCompanionExtras`) | **MIT** | Windows WASAPI Loopback capture. |
| **edge-tts** | Optional (`-InstallCompanionExtras`) | **LGPL-3.0** | Optional runtime dependency; not bundled. |
| **Pillow / NumPy / OpenCV / uiautomation** | Installed via pip | **HPND / BSD-3-Clause / Apache-2.0** | Standard Python runtime dependencies. |
| **`vgamepad`** (Python binding) | Optional (`-InstallGamepad`, NOT bundled, NEVER installed by default) | **MIT** | Recommended `>=0.1.0`. Install: `install.ps1 ... -InstallGamepad` or `pip install "vgamepad>=0.1.0"`; uninstall: `pip uninstall -y vgamepad`. |
| **ViGEmBus Driver** (`Nefarius Virtual Gamepad Emulation Bus`) | Optional Windows kernel driver (NOT bundled, NEVER installed by `install.ps1`) | **BSD-3-Clause** | `v1.22.0` (**archived / EOL upstream by Nefarius**; verify compatibility on target Windows 11 build). Required only for live Xbox 360 emulation (`dryRun: false`); uninstall via Windows Settings → Installed Apps → `Nefarius Virtual Gamepad Emulation Bus Driver` + reboot. |
