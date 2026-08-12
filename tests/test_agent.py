import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import parse_thought


def test_parse_call_tool():
    text = """
    THOUGHT: I need to retrieve the employee profile.
    ACTION: call_tool
    TOOL: get_employee_profile
    INPUT: {"employee_id": "EMP-2026-0847"}
    """

    result = parse_thought(text)

    assert result["type"] == "call_tool"
    assert result["tool"] == "get_employee_profile"
    assert result["input"]["employee_id"] == "EMP-2026-0847"