# Contributing to OmniVision Companion

欢迎提交 PR 贡献游戏预设（`presets/games/*.json`）、语音后端模板（`presets/tts/*.json`）或功能改进！

## 提交前必跑自测（无需 Windows 或 GPU）

```bash
python3 tests/test_companion_smoke.py
node tests/test_host_syntax.mjs
```

所有单元测试、HTTP 路由集成测试、JS 词法检查与 JSON 预设校验全部通过后再发起 Pull Request。
