"""OmniVision v0.17.9 Companion Engine — Rebased on v0.16.16 with full gamepad safety parity,
template/compound reflex, parent-lifecycle cleanup, and accurate vision_look cache."""
from .capture import VisionSensor
from .audio import SystemAudioListener
from .driver import SafeGameDriver, SCAN_CODES
from .gamepad import SafeGamepadDriver, GAMEPAD_BUTTON_NAMES
from .reflex import FastReflexEngine, eval_condition, eval_color_ratio_rule, eval_template_match_rule
from .tts import TTSEngine, is_silent_text, split_sentences
from .ptt import PushToTalkEngine, PTT_VK_CODES
from .manager import CompanionManager

__all__ = [
    "VisionSensor",
    "SystemAudioListener",
    "SafeGameDriver",
    "SCAN_CODES",
    "SafeGamepadDriver",
    "GAMEPAD_BUTTON_NAMES",
    "FastReflexEngine",
    "eval_condition",
    "eval_color_ratio_rule",
    "eval_template_match_rule",
    "TTSEngine",
    "is_silent_text",
    "split_sentences",
    "PushToTalkEngine",
    "PTT_VK_CODES",
    "CompanionManager",
]
