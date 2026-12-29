# -*- coding: utf-8 -*-
"""HA Assist 语音助手应把“慧尖语音”识别为可控制家庭设备的对话代理。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_conversation_entity_declares_control_feature():
    src = (ROOT / "custom_components" / "huijian_ai" / "conversation.py").read_text(
        encoding="utf-8"
    )
    assert "def supported_features(self)" in src
    assert 'getattr(conversation, "ConversationEntityFeature", None)' in src
    assert 'getattr(feature, "CONTROL", 0)' in src
    # 保持旧 HA/测试桩兼容：缺失枚举时返回 0，不抛异常。
    assert "if feature is None:\n            return 0" in src
