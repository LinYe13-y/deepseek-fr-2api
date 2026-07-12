"""Unit tests for try_parse_tool_calls in main.py."""

import json

from main import try_parse_tool_calls


def test_plain_text_returns_no_tool_calls():
    text = "Just a normal answer."
    remaining, tool_calls = try_parse_tool_calls(text)
    assert remaining == "Just a normal answer."
    assert tool_calls is None


def test_bare_json_object_parsed():
    payload = json.dumps({
        "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}}
        ]
    })
    remaining, tool_calls = try_parse_tool_calls(payload)
    assert tool_calls is not None
    assert len(tool_calls) == 1
    tc = tool_calls[0]
    assert tc["id"] == "call_1"
    assert tc["type"] == "function"
    assert tc["function"]["name"] == "get_weather"
    assert tc["function"]["arguments"] == '{"city": "Paris"}'
    assert remaining == ""


def test_json_in_json_fenced_code_block():
    text = 'Here you go:\n```json\n{"tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]}\n```'
    remaining, tool_calls = try_parse_tool_calls(text)
    assert tool_calls is not None
    assert tool_calls[0]["function"]["name"] == "f"
    # fence markers are stripped from the remaining text
    assert "```" not in remaining


def test_json_in_plain_fenced_code_block():
    text = '```\n{"tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]}\n```'
    remaining, tool_calls = try_parse_tool_calls(text)
    assert tool_calls is not None
    assert tool_calls[0]["function"]["name"] == "f"


def test_missing_id_gets_generated():
    payload = '{"tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]}'
    _, tool_calls = try_parse_tool_calls(payload)
    assert tool_calls[0]["id"].startswith("call_")
    assert len(tool_calls[0]["id"]) > len("call_")


def test_missing_type_defaults_to_function():
    payload = '{"tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]}'
    _, tool_calls = try_parse_tool_calls(payload)
    assert tool_calls[0]["type"] == "function"


def test_dict_arguments_serialised_to_string():
    payload = json.dumps({
        "tool_calls": [
            {"function": {"name": "f", "arguments": {"city": "Paris", "n": 3}}}
        ]
    })
    _, tool_calls = try_parse_tool_calls(payload)
    args = tool_calls[0]["function"]["arguments"]
    assert isinstance(args, str)
    assert json.loads(args) == {"city": "Paris", "n": 3}


def test_missing_arguments_defaults_to_empty_object_string():
    payload = '{"tool_calls": [{"function": {"name": "f"}}]}'
    _, tool_calls = try_parse_tool_calls(payload)
    assert tool_calls[0]["function"]["arguments"] == "{}"


def test_missing_name_defaults_to_empty_string():
    payload = '{"tool_calls": [{"function": {"arguments": "{}"}}]}'
    _, tool_calls = try_parse_tool_calls(payload)
    assert tool_calls[0]["function"]["name"] == ""


def test_invalid_json_returns_original_text():
    text = "{not valid json"
    remaining, tool_calls = try_parse_tool_calls(text)
    assert tool_calls is None
    assert remaining == "{not valid json"


def test_json_object_without_tool_calls_key_ignored():
    text = '{"content": "hi"}'
    remaining, tool_calls = try_parse_tool_calls(text)
    assert tool_calls is None
    assert remaining == '{"content": "hi"}'


def test_tool_calls_not_a_list_ignored():
    text = '{"tool_calls": "nope"}'
    remaining, tool_calls = try_parse_tool_calls(text)
    assert tool_calls is None


def test_multiple_tool_calls_parsed():
    payload = json.dumps({
        "tool_calls": [
            {"function": {"name": "a", "arguments": "{}"}},
            {"function": {"name": "b", "arguments": "{}"}},
        ]
    })
    _, tool_calls = try_parse_tool_calls(payload)
    assert [tc["function"]["name"] for tc in tool_calls] == ["a", "b"]


def test_leading_and_trailing_whitespace_stripped():
    payload = '   {"tool_calls": [{"function": {"name": "f", "arguments": "{}"}}]}   '
    _, tool_calls = try_parse_tool_calls(payload)
    assert tool_calls is not None
    assert tool_calls[0]["function"]["name"] == "f"
