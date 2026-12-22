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


def sent(template, *values):
    """The command $`template` sends, @ standing for each value, or why it was refused."""
    runner = Runner(command_answer(0))
    for value in values:
        template = template.replace("@", "${" + json.dumps(value) + "}", 1)
    out = runs(f"let m = 'sent'; try {{ await $`{template}` }} catch (e) {{ m = e.message }}\nm", runner=runner)
    return runner.calls[0][1]["command"] if runner.calls else out[0]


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
