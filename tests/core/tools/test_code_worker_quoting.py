"""A value in $`...` is literal text wherever it lands in the bash command, or refused.

The real V8 worker builds the command; a recording runner takes it, so
nothing runs.
"""
import json

import pytest

from tests.core.tools.test_code_mode import Runner
from tests.core.tools.test_code_mode_repl import command_answer, runs

X = "$(id) `id` it's"
QUOTED = "'$(id) `id` it'\\''s'"
OPEN = "\\$(id) \\`id\\` it's"
IN_DOUBLE = "\\$(id) \\`id\\` it's"


def raw(text):
    """Text spliced into a template as written."""
    return "${$.raw(" + json.dumps(text) + ")}"


def sent(template, *values, host=""):
    """The command $`template` sends, @ standing for each value, or why it was refused."""
    runner = Runner(command_answer(0))
    for value in values:
        template = template.replace("@", "${" + json.dumps(value) + "}", 1)
    out = runs(f"let m = 'sent'; try {{ await $`{template}`.host({json.dumps(host)}) }} catch (e) {{ m = e.message }}\nm", runner=runner)
    return runner.calls[0][1]["command"] if runner.calls else out[0]


def refused(said, why):
    return said.startswith("cannot interpolate into this") and why in said


@pytest.mark.parametrize("template, command", [
    ("cat <<EOF\nit's @\nEOF\ncat @", f"cat <<EOF\nit's {OPEN}\nEOF\ncat {QUOTED}"),
    ("cat <<'EOF'\nit's @\nEOF\ncat @", f"cat <<'EOF'\nit's {X}\nEOF\ncat {QUOTED}"),
    ("cat <<-EOF\n\tit's @\n\tEOF\ncat @", f"cat <<-EOF\n\tit's {OPEN}\n\tEOF\ncat {QUOTED}"),
    ("cat <<A - <<\"B\"\n@\nA\n@\nB\ncat @", f"cat <<A - <<\"B\"\n{OPEN}\nA\n{X}\nB\ncat {QUOTED}"),
    ("git commit -m \"$(cat <<'EOF'\n@\nEOF\n)\" -- @", f"git commit -m \"$(cat <<'EOF'\n{X}\nEOF\n)\" -- {QUOTED}"),
    ("echo 'a <<EOF' \"b << c\"\ncat @", f"echo 'a <<EOF' \"b << c\"\ncat {QUOTED}"),
    ("cat <<<@\ncat @", f"cat <<<{QUOTED}\ncat {QUOTED}"),
    ("echo $((1 << 2))\n((n = 1 << 2))\ncat @", f"echo $((1 << 2))\n((n = 1 << 2))\ncat {QUOTED}"),
    ("printf $'\\\\t@' \"@\" '@'", f"printf $'\\\\t$(id) `id` it\\'s' \"{IN_DOUBLE}\" {QUOTED}"),
    ("echo \"[$(cat @)] @\"", f"echo \"[$(cat {QUOTED})] {IN_DOUBLE}\""),
    ("# don't\ncat @", f"# don't\ncat {QUOTED}"),
    ("echo \"$@\"", f"echo \"\\${IN_DOUBLE}\""),
])
def test_a_value_is_literal_text_where_it_lands(template, command):
    assert sent(template, *[X] * template.count("@")) == command


@pytest.mark.parametrize("template, value, why", [
    ("cat <<EOF\n$(date) @\nEOF", "x", "quote the delimiter (<<'EOF')"),
    ("cat <<'EOF'\n@\nEOF", "a\nEOF\nid", "would end the heredoc there"),
    ("cat <<'EOF'\n@\nb\nEOF", "a\nEOF", "would end the heredoc there"),
    ("echo \"$(cat <<'EOF'\n@\nEOF\n)\"", "EOF) ; id", "would end the heredoc there"),
    ("cat <<@", "EOF", "Write the delimiter out"),
    ("echo $((@ + 1))", "a[$(id)]", "Only a whole number"),
    ("echo ok # @", "a\nid", "would end the comment"),
])
def test_a_value_the_shell_could_run_is_refused_and_nothing_is_sent(template, value, why):
    said = sent(template, value)
    assert said.startswith("cannot interpolate into this") and why in said


@pytest.mark.parametrize("before, after, own", [
    ("echo ", "", "'$(id)'"),
    ("echo \"", "\"", "\\$(id)"),
    ("echo $'", "'", "$(id)"),
    ("cat <<EOF\n", "\nEOF", "\\$(id)"),
    ("echo \"$(echo ", ")\"", "'$(id)'"),
])
def test_a_backslash_that_would_escape_a_values_quoting_is_refused_and_a_pair_is_not(before, after, own):
    # The pieces of $.raw text join before the value is placed.
    for odd in (raw("\\"), raw("\\\\\\"), raw("a\\") + raw("\\") + raw("\\")):
        assert refused(sent(before + odd + "@" + after, "$(id)"), "the \\ right before the value")
    for pair in ("\\\\", raw("\\\\"), raw("\\") + raw("\\")):
        assert sent(before + pair + "@" + after, "$(id)") == before + "\\\\" + own + after


@pytest.mark.parametrize("template, command", [
    ("echo '" + raw("\\") + "@'", "echo '\\$(id) `id` it'\\''s'"),
    ("cat <<'EOF'\n" + raw("\\") + "@\nEOF", f"cat <<'EOF'\n\\{X}\nEOF"),
    ("echo " + raw("\\ ") + "@", f"echo \\ {QUOTED}"),
    ("echo @" + raw("\\"), f"echo {QUOTED}\\"),
])
def test_a_backslash_that_does_not_reach_the_value_is_sent_as_it_is(template, command):
    assert sent(template, X) == command


@pytest.mark.parametrize("inside, value", [
    ("echo " + raw("\\") + "@", "x"),
    ("echo " + raw("\\\\") + "@", "; id #"),
    ("echo \"" + raw("\\$") + "@\"", "(id)"),
    ("echo \"a" + raw("\\\\\"") + "@", "$(id)"),
    ("echo \"" + raw("\\`") + "echo @" + raw("\\`") + "\"", "; id"),
    ("echo " + raw("\\\"") + "@" + raw("\\\""), "$(id)"),
    ("echo \"@\"", "$(id)"),
])
def test_in_backticks_a_value_the_second_reading_could_unquote_is_refused(inside, value):
    assert refused(sent("echo \"" + raw("`") + inside + raw("`") + "\"", value), "Use $(…)")


def test_a_value_in_or_after_plain_backticks_still_goes_through():
    assert sent("echo " + raw("`") + "cat @" + raw("`") + " @", "$a b", X) == f"echo `cat '$a b'` {QUOTED}"
    assert sent("echo " + raw("`echo \\\\`") + " @", X) == f"echo `echo \\\\` {QUOTED}"


@pytest.mark.parametrize("before, after, own", [("echo ", "", "'$(id)'"), ("echo \"", "\"", "`$(id)")])
def test_a_powershell_backtick_that_would_escape_a_values_quoting_is_refused_and_a_pair_is_not(before, after, own):
    for odd in ("\\`", raw("```"), raw("a``") + raw("`")):
        assert refused(sent(before + odd + "@" + after, "$(id)", host="win"), "the ` right before the value")
    for pair in ("\\`\\`", raw("``"), raw("`") + raw("`")):
        assert sent(before + pair + "@" + after, "$(id)", host="win") == before + "``" + own + after


def test_a_powershell_backtick_in_single_quotes_is_text():
    assert sent("echo '" + raw("`") + "@'", "it's", host="win") == "echo '`it''s'"


@pytest.mark.parametrize("value", ["(calc)", "{env:PATH}"])
def test_a_powershell_dollar_before_a_value_in_double_quotes_is_a_dollar(value):
    def win(template, *values):
        return sent(template, *values, value, host="win")

    assert win('echo "$@"') == f'echo "`${value}"'
    assert win('echo "$$$@"') == f'echo "$$`${value}"'
    assert win('echo "$@@"', "") == f'echo "`${value}"'
    # One a backtick escapes already, or that is outside the quotes, stays as it is.
    assert win('echo "\\`$@"') == f'echo "`${value}"'
    assert win('echo "\\`\\`$@"') == f'echo "```${value}"'
    assert win('echo "$"@') == f"echo \"$\"'{value}'"


NL = "\\\n"  # Bash drops it wherever a \ still escapes.
JOIN = raw(NL)


@pytest.mark.parametrize("template, value, command", [
    (f"echo ${JOIN}@", "a", f"echo \\${NL}'a'"),
    (f"echo \"${JOIN}{JOIN}@\"", "(id)", f"echo \"\\${NL}{NL}(id)\""),
    (f"cat <<EOF\n${JOIN}@\nEOF", "(id)", f"cat <<EOF\n\\${NL}(id)\nEOF"),
    (f"cat <<EOF\nit's\nEO{JOIN}F\ncat @", X, f"cat <<EOF\nit's\nEO{NL}F\ncat {QUOTED}"),
    (f"cat <{JOIN}<{JOIN}- E{JOIN}OF\n\t@\n\tEOF\ncat @", X, f"cat <{NL}<{NL}- E{NL}OF\n\t{OPEN}\n\tEOF\ncat {QUOTED}"),
    (f"cat <<\"E{JOIN}OF\"\n@\nEOF\ncat @", X, f"cat <<\"E{NL}OF\"\n{X}\nEOF\ncat {QUOTED}"),
    (f"echo \"${JOIN}(cat @)\"", X, f"echo \"${NL}(cat {QUOTED})\""),
    (f"echo ${JOIN}'@'", X, f"echo ${NL}'$(id) `id` it\\'s'"),
    (f"echo a{JOIN}# @", "a\nid", f"echo a{NL}# 'a\nid'"),
    # In these it is text.
    (f"echo '${JOIN}@'", "(id)", f"echo '${NL}(id)'"),
    (f"echo $'${JOIN}@'", "(id)", f"echo $'${NL}(id)'"),
    (f"cat <<'EOF'\n${JOIN}@\nEOF", "(id)", f"cat <<'EOF'\n${NL}(id)\nEOF"),
])
def test_a_value_is_literal_text_around_a_line_continuation(template, value, command):
    assert sent(template, *[value] * template.count("@")) == command


@pytest.mark.parametrize("template, value, why", [
    (f"echo {JOIN}# @", "a\nid", "would end the comment"),
    (f"cat <<EOF\n${JOIN}(date) @\nEOF", "x", "quote the delimiter (<<'EOF')"),
    (f"cat <<EOF\nEO{JOIN}@\nEOF", "F\nid", "would end the heredoc there"),
    (f"echo ${JOIN}({JOIN}(@ + 1))", "a[$(id)]", "Only a whole number"),
    (f"cat <<E{JOIN}@", "OF", "Write the delimiter out"),
])
def test_a_line_continuation_hides_no_place_where_a_value_could_run(template, value, why):
    assert refused(sent(template, value), why)
