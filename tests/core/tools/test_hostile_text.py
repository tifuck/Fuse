"""Text a model, a tool result or a remote machine controls is read on the
event loop: none of it may cost the square of its length. Each case took from
seconds to minutes before its fix (production froze on the same class of bug,
2026-12-02); the limits here are far above what the fixed code needs."""
import pytest

from app import code_mode, injection_probe, monitor, permissions, workspace
from app.workspace_ops import previews
from tests.core.helpers import quick

REVIEWED = ("_SHELL_TEXT", "_INTERPRETER_SHELL", "_NETWORK_SEND_SHELL", "_HTTP_SEND_SHELL", "_NETWORK_REACH_SHELL",
            "_TREE_READ_SHELL", "_COMPUTED_ARGS_SHELL", "_DESTROY_SHELL", "_SYSTEM_CHANGE_SHELL", "_CREDENTIAL_SHELL",
            "_RUNS_LATER_SHELL")


@pytest.mark.parametrize("command", ["\n" * 8000, "\t\n" * 4000, "x=y\n" * 2000, "sudo\n" * 1600, "env " + "A=b " * 1990,
                                     "\r\n" * 4000], ids=["newlines", "blank lines", "assignments", "sudo lines", "env", "crlf"])
def test_a_command_of_many_lines_is_reviewed_at_once(command):
    def review():
        for name in REVIEWED:
            getattr(permissions, name).search(command)
        workspace.denied(command)
        workspace.names_denied(command)

    quick(review, within=3.0)


def test_a_command_on_a_later_line_is_still_a_command():
    assert workspace.denied("echo ok\n\n   sudo reboot")
    assert workspace.denied("echo ok;\n \n  FOO=1 rm -rf /")
    assert permissions._INTERPRETER_SHELL.search("true;\n \n  env A=1 eval \"$x\"")
    assert permissions._TREE_READ_SHELL.search("cd /\n \n sudo grep -r KEY .")
    assert not permissions._INTERPRETER_SHELL.search("git merge judge-eval")


def test_a_tool_result_of_blanks_after_a_bracket_is_probed_at_once():
    assert quick(injection_probe.detect, "<" + " " * 40_000 + "x") == ""
    assert quick(injection_probe.detect, "[" + "\n" * 40_000 + "x") == ""
    assert injection_probe.detect("text < / system > text") == "< / system >"


def test_a_fence_around_the_code_is_taken_off_without_a_regex():
    assert code_mode._unfenced("```js\nlet a = 1;\n  ```\n") == "let a = 1;"
    assert code_mode._unfenced("  ```JavaScript \nx```") == "x"
    assert code_mode._unfenced("```\na \n```") == "a "
    assert code_mode._unfenced("```python\nx\n```") is None
    assert code_mode._unfenced("const s = ```;") is None
    assert quick(code_mode._unfenced, "```js\nx" + " " * 300_000 + "y\nz") is None


def test_the_closest_text_hint_keeps_to_its_time():
    body = [f"    value_{i} = compute(item_{i}, other_{i})  # step {i}" for i in range(300)]
    old = [body[100]] + [line.replace("compute", "calc") for line in body[101:180]]

    hint = quick(previews._closest_match, "\n".join(body), "\n".join(old))
    assert "Closest text in the file (lines 101-180" in hint

    # 300 candidate windows of long lines: it stops at its budget.
    text = "\n".join(["}"] * 2000 + ["x = 1"] * 2000)
    quick(previews._closest_match, text, "\n".join(["}", "y = " + "z" * 3000] * 40))


@pytest.mark.parametrize("pattern", ["(?:(?:a{1000}){1000}){1000}", "(?:abcdefghij){6000}", "a{9}" * 12 + "(?:b{99}){99}{9}", "x" * 2001])
def test_a_monitor_pattern_that_would_compile_to_gigabytes_is_refused(pattern):
    with pytest.raises(ValueError, match="monitor pattern"):
        monitor.compile_pattern(pattern)


@pytest.mark.parametrize("pattern", [r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}",
                                     "(ERROR|FATAL).{0,200}timeout", r"[{]{3}|\{5\}", "(a{10}|b{10}){10}"])
def test_ordinary_counted_repeats_still_compile(pattern):
    assert monitor.compile_pattern(pattern) is not None
