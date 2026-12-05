"""AI 解读 JSON 解析容错测试（T llm_parse）。"""
from quantgpt.llm_service import _extract_json_object


def test_plain_json():
    assert _extract_json_object('{"rating":"A","score":88}') == {"rating": "A", "score": 88}


def test_json_fence():
    raw = '```json\n{"rating":"B","reason":"ok"}\n```'
    assert _extract_json_object(raw) == {"rating": "B", "reason": "ok"}


def test_fence_without_lang():
    raw = '```\n{"a":1}\n```'
    assert _extract_json_object(raw) == {"a": 1}


def test_prose_before_after():
    raw = '好的，分析如下：\n{"rating":"C","score":55}\n以上供参考。'
    assert _extract_json_object(raw) == {"rating": "C", "score": 55}


def test_brace_inside_string():
    raw = '提示 {"note":"包含 } 和 { 的文本","x":2} 结束'
    assert _extract_json_object(raw) == {"note": "包含 } 和 { 的文本", "x": 2}


def test_nested_object():
    raw = '[忽略] {"a":{"b":1},"c":2} [尾]'
    assert _extract_json_object(raw) == {"a": {"b": 1}, "c": 2}


def test_invalid_returns_none():
    assert _extract_json_object("这不是 JSON") is None
    assert _extract_json_object("") is None
    assert _extract_json_object("[1,2,3]") is None
