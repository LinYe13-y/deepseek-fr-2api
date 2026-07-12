"""Unit tests for the prompt-building helpers in main.py."""

import main
from main import ChatMessage, Tool, ToolFunction, ToolChoice, ToolChoiceFunction, build_prompt, build_tools_prompt


def test_build_prompt_single_user_message():
    msgs = [ChatMessage(role="user", content="Hello")]
    assert build_prompt(msgs) == "[User]\nHello"


def test_build_prompt_orders_and_labels_all_roles():
    msgs = [
        ChatMessage(role="system", content="be nice"),
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hey"),
    ]
    result = build_prompt(msgs)
    assert result == "[System]\nbe nice\n\n[User]\nhi\n\n[Assistant]\nhey"
    # ordering is preserved
    assert result.index("[System]") < result.index("[User]") < result.index("[Assistant]")


def test_build_prompt_none_content_becomes_empty_string():
    msgs = [ChatMessage(role="user", content=None)]
    assert build_prompt(msgs) == "[User]\n"


def test_build_prompt_assistant_with_tool_calls():
    tool_calls = [
        {"id": "call_1", "type": "function",
         "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}}
    ]
    msgs = [ChatMessage(role="assistant", content="calling tool", tool_calls=tool_calls)]
    result = build_prompt(msgs)
    assert "[Assistant]\ncalling tool" in result
    assert "[Tool Calls]" in result
    assert "get_weather" in result


def test_build_prompt_tool_result_includes_tool_call_id():
    msgs = [ChatMessage(role="tool", content="sunny", tool_call_id="call_42")]
    result = build_prompt(msgs)
    assert "[Tool Result (id=call_42)]" in result
    assert "sunny" in result


def test_build_prompt_unknown_role_uses_role_as_label():
    msgs = [ChatMessage(role="developer", content="config")]
    assert build_prompt(msgs) == "[developer]\nconfig"


def test_build_prompt_empty_list():
    assert build_prompt([]) == ""


def _weather_tool():
    return Tool(function=ToolFunction(
        name="get_weather",
        description="Get the weather",
        parameters={
            "type": "object",
            "properties": {
                "city": {"type": "string"},
                "unit": {"type": "string"},
            },
            "required": ["city"],
        },
    ))


def test_build_tools_prompt_lists_tool_and_params():
    prompt = build_tools_prompt([_weather_tool()])
    assert "=== TOOL INSTRUCTIONS ===" in prompt
    assert "=== END TOOL INSTRUCTIONS ===" in prompt
    assert "1. get_weather: Get the weather" in prompt
    assert "- city: string (required)" in prompt
    # unit is not required -> no (required) marker
    assert "- unit: string\n" in prompt


def test_build_tools_prompt_without_tool_choice_has_optional_hint():
    prompt = build_tools_prompt([_weather_tool()])
    assert "If no tool is needed, reply normally" in prompt


def test_build_tools_prompt_with_tool_choice_forces_tool():
    choice = ToolChoice(function=ToolChoiceFunction(name="get_weather"))
    prompt = build_tools_prompt([_weather_tool()], choice)
    assert "You MUST use the tool 'get_weather'" in prompt


def test_build_tools_prompt_missing_description_defaults():
    tool = Tool(function=ToolFunction(name="noop"))
    prompt = build_tools_prompt([tool])
    assert "1. noop: No description" in prompt


def test_build_tools_prompt_numbers_multiple_tools():
    t1 = Tool(function=ToolFunction(name="a", description="first"))
    t2 = Tool(function=ToolFunction(name="b", description="second"))
    prompt = build_tools_prompt([t1, t2])
    assert "1. a: first" in prompt
    assert "2. b: second" in prompt
