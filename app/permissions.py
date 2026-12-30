"""Interactive permission gate for chat workspace tools.

Scope (per host): /tmp (posix) / %TEMP% (windows) plus the working root — the
bound project path on the bound host, else the host's default_cwd, else the
home directory. Anything else raises an interactive ask: Allow once / Allow
always (session = this chat, host = this user+host forever) / Deny. A
secret-named file (.env, id_rsa, *.pem) inside an approved dir is an ordinary
read; outside the roots, or inside a credential directory (.ssh, .aws, ...),
it asks, and Allow always grants that one file, never its directory.
Unattended runs (scheduled/auto) never ask: gated actions deny with an
explanatory error. Bypass is live per-thread state
read at gate time, so toggling it applies instantly to running subagents.
Auto-approve (app/jev.py) sits next to bypass, also read live: every call
that would ask, shell commands included, goes to the judge first (the local
one once its admin Test passed, else Jev for a user with an OpenRouter key),
and only a dangerous or unanswered verdict shows the card (a dangerous one
only the user may answer; with nobody to answer, unattended runs refuse it).
Denylist hits and commands carrying a protected value (secret_guard) never go
to Jev: they wait for the user. A hit owed only to sudo, doas or pkexec
(workspace.privilege_only) is the judge's to decide like any other ask. Turning Auto on while a card waits sends that
ask to Jev too.

A call the gate allows outside the working root (temp, a grant, an approval)
returns root_override="" so workspace confinement does not reject it. A
subagent's spawn cwd is reviewed here too: it becomes the child's working root.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import ntpath
import posixpath
import re
import shlex
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit
from uuid import uuid4

from . import db
from .async_work import durable_call

logger = logging.getLogger(__name__)

ASK_TIMEOUT_S = 60
# "More time" on a card restarts its minute, up to this long after it was
# raised (WCAG 2.2.1: a time limit the user can extend).
ASK_MAX_S = 600
# A shell ask's description (the model's short label for the command) is
# shown on the card above the command, as in Claude Code's "Bash command"
# dialog. Asks live a minute, so it is kept here instead of in the table.
_ASK_DESCRIPTIONS: dict[str, str] = {}
# Pending asks that require individual approval. A restart cancels every
# pending ask (recover), so nothing outlives the set.
_USER_ONLY_ASKS: set[str] = set()
_ASK_DESCRIPTIONS_MAX = 512
# One run_terminal_command host list asks once per host (workspace.HOST_LIST_MAX).
MAX_PENDING_PER_THREAD = 32
_ACTIONS = ("allow", "allow_session", "allow_host", "deny", "allow_all", "deny_all")
_STATUSES = ("pending", "allowed", "denied", "timeout", "cancelled")

# --- secret-named files (reads prompt even inside allowed roots) ---
_SECRET_EXACT = frozenset({
    ".env", "env", ".netrc", ".npmrc", ".htpasswd", "credentials.json",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "shadow", "gshadow", ".pgpass", ".my.cnf", ".git-credentials",
    "credentials", "secrets.json", "token.json", "kubeconfig", ".envrc",
    "id_ecdsa_sk", "id_ed25519_sk", ".pypirc", ".vault-token", ".s3cfg", ".boto",
})
_SECRET_SUFFIX = (".pem", ".key", ".keystore", ".env", ".p12", ".pfx", ".jks", ".ppk", ".kdbx", ".tfstate")
_SECRET_DOTENV = re.compile(r"^\.env([._-]|$)")
_TEMPLATE_OK = frozenset({".env.example", ".env.sample", ".env.template"})

_HOME_MARKERS = ("~", "$HOME", "%USERPROFILE%", "")
_HOME_PREFIXES = ("~", "$HOME", "%USERPROFILE%")
_DIR_TOOLS = frozenset({"list_dir", "grep", "glob"})
_FILE_TOOLS = frozenset({"read_file", "write_file", "search_replace"})
_WRITE_TOOLS = frozenset({"write_file", "search_replace"})
# Allow-always on one of these stores a read-only grant (kind dir_read or
# file_read): it never covers a write or a shell command in that place,
# except a plain reader (_shell_reads_only).
_READ_TOOLS = frozenset({"read_file", "list_dir", "grep", "glob"})
_SHELL_TOOLS = ("run_terminal_command", "monitor")
# Programs that only read what they name, whatever their options. Allow-always
# on a card for one of them stores a read-only grant too: a grant shown for
# `cat` must not later cover `rm` or a write_file in that place.
_SHELL_READER = re.compile(
    r"(?i)\s*(?:[^\s;&|()'\"`]*[/\\])?"
    r"(?:cat|head|tail|ls|wc|stat|grep|egrep|fgrep|du|diff|cmp|readlink|realpath|nl|od|cksum|b2sum|md5sum|sha\d*sum"
    r"|get-content|gc|type|get-childitem|gci|dir|get-item|gi|select-string|sls|test-path|get-filehash)"
    r"(?:\.exe)?(?=\s|$)"
)
# spawn_subagent's cwd becomes the child's working root, so it is reviewed
# like a directory the parent itself wants to enter.
_GATED_TOOLS = _DIR_TOOLS | _FILE_TOOLS | {"run_terminal_command", "monitor", "spawn_subagent", "copy_file"}
# A copy_file leg is reviewed as the read (its source) or the write (each destination) it is.
_COPY_LEGS = {"source": "read_file", "dest": "write_file"}
_COPY_SECRET = "it copies a secret-named file to another host"


def _as_file_tool(tool: str, args: dict) -> str:
    return _COPY_LEGS.get(args.get("copy_role"), "write_file") if tool == "copy_file" else tool

_OPAQUE_SHELL = re.compile(r"[$`]|\$\{")
_WIN_DRIVE = re.compile(r"^[A-Za-z]:")
# PowerShell provider paths (HKLM:\Software, Env:, Cert:\, Registry::HKEY_...)
# name no file under the cwd: they are absolute, and never inside a root.
_PS_PROVIDER = re.compile(
    r"^(?:(?:hklm|hkcu|hkcr|hku|hkcc|env|cert|alias|function|variable|wsman):"
    r"|(?:[\w.]+\\)*(?:registry|filesystem|certificate|environment|alias|function|variable|wsman)::)",
    re.I,
)
# A command whose real targets cannot be listed: globs expand on the host, so
# the extracted paths do not bound what it touches ("cat .*" sweeps .env).
_GLOB_SHELL = re.compile(r"[*?\[\]]")
# Brace expansion ({a,b}, {1..3}) is POSIX-shell only: `cat {/etc/passwd,x}`
# reads /etc/passwd while its literal token looks like a cwd-relative name.
_BRACE_SHELL = re.compile(r"\{[^\s{}]*(?:,|\.\.)[^\s{}]*\}")
# Programs that apply a quoted argument themselves (a grep pattern, a jq
# filter, a language interpreter's code) and never hand it to a shell: no
# shell globs it. Inline code still asks as an interpreter script.
_QUOTED_DATA_VERBS = re.compile(
    r"(?:(?:e|f)?grep|jq|python[\d.]*|pypy[\d.]*|node|nodejs|bun|deno|perl|ruby|php|lua(?:jit)?|rscript)(?:\.exe)?"
)
# A grep pattern or jq filter names no file, so a word of theirs holding
# whitespace is judged whole (the file name it may also be), not word by word
# like a script (jq '.a // "x"' is no access to /). A jq import or include
# reads a module the filter names: that filter is still split, and so is a
# multi-line word (the realpath probe reads back one line per path).
_PATTERN_VERBS = frozenset({"grep", "egrep", "fgrep", "jq"})
# Redirection is often glued to its operand (echo hi>/etc/x, cmd 2>err.log),
# so shlex tokens are split on redirect operators before scanning. << and <<<
# introduce a heredoc delimiter or a here-string, never a path.
_REDIR_TOKENS = re.compile(r"([0-9&]*>>?|<<<?|<)")
# Unquoted command separators split tokens even when glued to a word
# (`ls x;`, `a&&b`); otherwise `2>/dev/null;` yields the path "/dev/null;".
_SHELL_SEPARATORS = ";&|()\n"
# File descriptor duplication (2>&1, >&2, <&0) names a descriptor, not a file.
_FD_DUP = re.compile(r"\d*[<>]&(?:\d+|-)(?![\w./])")
# bash may name the descriptor ({fd}>&1); PowerShell reads {popd}>&1 as a block.
_BASH_FD_DUP = re.compile(r"(?:(?<![^\s;&|()]){[A-Za-z_]\w*(?:\[[^]]*\])?}|\d*)[<>]&(?:\d+|-)(?![\w./])")
# Device files a command can only discard to or read noise from. They never
# reach outside the project, so `2>/dev/null` is not a location to approve.
_HARMLESS_DEVICES = frozenset({
    "/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom",
    "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/tty",
})
_DEV_FD = re.compile(r"^/dev/fd/\d+$")
# Verbs that change what they name: a harmless device among their operands is
# a target to approve (rm /dev/null). cp and install change only their last
# operand, dd only its of=.
_MUTATING_VERBS = frozenset({
    "rm", "mv", "ln", "chmod", "chown", "chgrp", "truncate", "shred", "unlink", "mknod", "rmdir",
})
# A heredoc fed to one of these is a script for another shell, so its body
# is globbed and expanded like the command line itself.
_HEREDOC_SHELLS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "ash", "csh", "tcsh", "fish", "mksh",
    "pwsh", "powershell", "cmd", "ssh", "su", "busybox",
})
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\2")
_TEST_BRACKETS = re.compile(r"(?<!\S)(?:\[\[|\]\]|\[|\])(?=[\s;&|)]|$)")
# A flag joined to its path argument (tar -C/etc, gcc -I~/inc) leaves the path
# unlisted as an operand; treat the whole command as opaque instead.
_ATTACHED_FLAG_PATH = re.compile(r"^-[A-Za-z0-9]*[~/\\%.]")
# An option or assignment whose value follows `=` (--file=x, f=x, -Dk=x).
_ASSIGNED_VALUE = re.compile(r"^(?:[-+][^=]*|[\w.-]+)=")
# An absolute, home or parent path glued behind another word (curl -d
# @/etc/x, rsync box:/etc/x, f=../x, system("/x")): the whole token looks
# like a cwd-relative name, so it would be judged inside the project.
_PATH_STOP = r"\s'\"(){}\[\]<>;,|&`"
_EMBEDDED_PATH = re.compile(
    rf"(?<=[@:=('\"\[{{,])(?:(?:~|\.\.)?/[^{_PATH_STOP}]*|(?:~|\.\.)(?![^{_PATH_STOP}]))"
)
# Where a shell starts a command word: line start, after a separator, ( or
# $( or a backtick, past keywords and wrappers that run the rest (sudo, env,
# nohup, timeout N, xargs, VAR=x, then). A word inside an argument (git merge
# judge-eval, grep -rn eval src) is no command. The blanks before the command
# never cross a newline ([^\S\n], not \s): a newline starts its own command, and
# \s there rescanned the rest of the text from every line (8000 newlines: minutes).
_CMD_WRAPPERS = (
    r"(?:(?:sudo|doas)(?:[^\S\n]+-\S+)*[^\S\n]+|env(?:[^\S\n]+-\S+)*[^\S\n]+|nohup[^\S\n]+|exec[^\S\n]+|command[^\S\n]+|time[^\S\n]+"
    r"|nice(?:[^\S\n]+-n)?(?:[^\S\n]+-?\d+)?[^\S\n]+|timeout(?:[^\S\n]+-\S+)*[^\S\n]+\d\S*[^\S\n]+|xargs(?:[^\S\n]+-\S+)*[^\S\n]+|[A-Za-z_]\w*=\S*[^\S\n]+"
    r"|(?:then|do|else|elif|if|while|until|!)[^\S\n]+)*"
)
_CMD_POS = rf"(?:^|[;&|(\n`])[^\S\n]*{_CMD_WRAPPERS}"
# A program named by its path (/usr/bin/x, ./bin/x) or escaped (\rm) is still that program.
_PROG = r"\\?(?:[^\s;&|()'\"`]*/)?"
# A command that hands quoted text to a shell (sh -c '…', ssh host '…',
# watch '…', eval, xargs sh, find -exec sh -c): that text is globbed and
# expanded like the command line itself. Elsewhere quoted text is literal.
_SHELL_TEXT = re.compile(
    rf"(?is){_CMD_POS}{_PROG}(?:{'|'.join(sorted(_HEREDOC_SHELLS))}|watch|tmux|screen|eval|parallel|sshpass|expect)"
    r"(?:\.exe)?(?![\w.-])"
    r"|\b(?:(?:ba|z|da|k|a|c|tc|fi|mk)?sh|pwsh|powershell|su)(?:\.exe)?\b[^;|&\n]*\s-{1,2}[a-z]*c(?:ommand)?\b"
    r"|\bscript\b[^;|&\n]*\s-[a-z]*c\b"
    r"|\s-exec(?:dir)?\s+\S*?(?:ba|z|da|k|a)?sh\b"
)
# A script string handed to an interpreter (bash -c '…', pwsh -Command "…")
# hides its real targets behind one quoted argument, and eval/sshpass/expect/
# busybox run arbitrary programs outright (as a command, not a word inside an
# argument: git merge judge-eval); only partial tokens would be
# enumerable, so these commands are opaque and always ask. Inline code for a
# language interpreter (python -c, node -e, perl -ne, php -r) is the same:
# open('/etc/shadow') inside it is one word that looks cwd-relative. Only
# interpreter options may sit before the code flag (node app.js -p 80 runs a
# script file, which stays enumerable).
_INTERPRETER_SHELL = re.compile(
    r"(?is)\b(?:(?:ba|z|da|k|a|c|tc|fi)?sh|pwsh|powershell)\b[^;|&\n]*\s-{1,2}[a-z]*c(?:ommand)?\b"
    rf"|{_CMD_POS}{_PROG}(?:eval|sshpass|expect|busybox)(?![\w.-])"
    # PowerShell's -e/-ec/-enc/-EncodedCommand (any prefix, - or /) runs base64 code;
    # Start-Process (saps, start) launches a program with its own arguments.
    r"|\b(?:pwsh|powershell)(?:\.exe)?\b[^;|&\n]*\s[-/](?:e|ec|en[a-z]*)(?![\w-])"
    r"|\b(?:start-process|saps)\b|(?:^|[;&|(\n])[^\S\n]*start(?=\s)"
    r"|(?-i:(?<![^\s;&|(])(?:[^\s;&|()]*[/\\])?(?:python[\d.]*|pypy[\d.]*|node|nodejs|bun|perl|ruby|php|lua(?:jit)?|Rscript)"
    r"(?:\.exe)?(?:\s+-\S*)*?\s+(?:-[A-Za-z]*[ceE]|-r|-p|--eval|--print)(?![^\s'\"=]))"
    # PowerShell runs a computed string or name: iex, the call operator on an
    # expression (& ('Get-'+'Date'), & $x) and dot-sourcing one.
    r"|(?:^|[;&|(\n{])[^\S\n]*(?:iex|invoke-expression)\b"
    r"|(?:^|[;|(\n{])\s*[&.]\s*[('\"$]"
    # A script read from stdin: piped into a shell or interpreter (echo x | sh,
    # | bash -s), a here-string for a shell, a heredoc or `-` for an interpreter.
    r"|(?<!\|)\|(?!\|)\s*(?:sudo\s+(?:-\S+\s+)*)?(?:[^\s;&|()]*[/\\])?"
    r"(?:(?:ba|z|da|k|a|c|tc|fi|mk)?sh|pwsh|powershell|python[\d.]*|pypy[\d.]*|node|nodejs|bun|deno|perl|ruby|php|lua(?:jit)?)"
    r"(?:\.exe)?(?![\w.-])(?:(?:\s+-\S*)*\s*(?=$|[;&|)\n])|(?:\s+-\S*)*?\s+-s(?=\s))"
    r"|(?<![\w.-])(?:ba|z|da|k|a|c|tc|fi|mk)?sh(?:\.exe)?(?:\s+-\S*)*\s*<<<"
    r"|(?-i:(?<![\w.-])(?:python[\d.]*|pypy[\d.]*|node|nodejs|bun|deno|perl|ruby|php|lua(?:jit)?)(?:\.exe)?"
    r"(?:\s+-\S*)*?\s*(?:<<|\s-(?=\s|$)))"
    # A script read from a pipe or a computed file: bash <(...), source /dev/stdin.
    r"|(?:(?<![\w.-])(?:ba|z|da|k|a|c|tc|fi|mk)?sh(?:\.exe)?|(?:^|[;&|(\n{])[^\S\n]*(?:source|\.))"
    r"(?:\s+-\S*)*\s+(?:<\(|/dev/stdin\b|/dev/fd/|/proc/self/fd/)"
)
_FETCH_EXEC_SHELL = re.compile(
    r"(?is)\b(?:curl|wget|fetch|aria2c)\b[^\n;]*\|\s*(?:sudo\s+)?(?:ba|z|k|fi|a|c|tc|da)?sh\b"
    r"|<\(\s*(?:curl|wget|fetch|aria2c)\b"  # bash <(curl ...), source <(wget -O- ...)
    r"|\b(?:iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n;]*\|\s*(?:iex|invoke-expression)\b"
    r"|\b(?:iex|invoke-expression)\b[^\n;]*\b(?:iwr|irm|invoke-webrequest|invoke-restmethod|downloadstring)\b"
)
# Where a shell starts a command: line start, after a separator or (, past sudo.
_CMD_AT = r"(?:^|[;&|(\n])[^\S\n]*(?:sudo[^\S\n]+(?:-\S+[^\S\n]+)*)?"
# Commands that send this machine's data elsewhere: a file or stdin as a
# request body or upload, raw sockets, remote copies and remote shells. Their
# operands can all sit inside the roots, so scope alone ran them silently and
# a prompt-injected model could ship .env off the machine.
# git past its global options (-C dir, -c k=v, --no-pager), at its subcommand.
_GIT_CMD = rf"{_CMD_POS}{_PROG}git(?:\s+-[Cc]\s+\S+|\s+--?[\w.-]+(?:=\S*)?)*\s+"
_NETWORK_SEND_SHELL = re.compile(
    rf"(?s){_CMD_POS}{_PROG}(?:nc|ncat|netcat|socat|telnet|scp|sftp|ssh)(?=\s|$)"
    rf"|{_CMD_POS}{_PROG}rsync\b[^\n;&|]*\s[^\s:/'\"-][^\s:'\"]*:(?!//)"
    # A push to a URL or to a remote this command adds: the repository, its
    # history included, goes wherever the model says.
    rf"|{_GIT_CMD}push\b[^\n;&|]*\s(?:\S*://|[\w.-]+@[\w.-]+:)"
    rf"|{_GIT_CMD}remote\s+add\b.*{_GIT_CMD}push\b"
    # Servers and tunnels that publish this machine's files.
    rf"|{_CMD_POS}{_PROG}python[\d.]*(?:\s+-\S+)*\s+-m\s*http\.server\b"
    rf"|{_CMD_POS}{_PROG}php(?:\s+-\S+)*\s+-S(?=\s|$)"
    rf"|{_CMD_POS}{_PROG}(?:ngrok|cloudflared\s+tunnel)\b"
)
# HTTP requests that carry a body or change something: any data (-d x, not
# only -d @file), a form, an upload, or a POST/PUT/PATCH/DELETE. One aimed only
# at this machine (localhost, 127.0.0.1, ::1, *.localhost) leaves nothing.
_HTTP_SEND_SHELL = re.compile(
    rf"(?s){_CMD_POS}{_PROG}curl(?:\.exe)?\b[^\n;&|]*?\s(?:-[a-zA-Z]*[dFT]|--data(?:-\w+)?|--form(?:-string)?|--json"
    r"|--upload-file|(?:-X|--request)[\s=]*['\"]?(?i:post|put|patch|delete)\b)"
    rf"|{_CMD_POS}{_PROG}wget\b[^\n;&|]*\s--(?:post-(?:data|file)|body-(?:data|file)|method)\b"
    r"|(?i:\b(?:invoke-webrequest|invoke-restmethod|iwr|irm)\b[^\n;|]*\s-(?:infile|body|method\s+['\"]?(?:post|put|patch|delete)\b))"
)
_LOCAL_HOST = re.compile(r"(?i)localhost|127\.0\.0\.1|0\.0\.0\.0|::1|[\w.-]+\.localhost")
# A word a request may go to: a URL, host[:port][/path], user@host.
_URL_WORD = re.compile(r"(?i)(?:[^/@\s]+@)?([\w.-]+|\[[0-9a-f:]+\])(?::\d+)?(?:[/?#]\S*)?")
# Options that send a request somewhere its URL does not say.
_REDIRECTED_REQUEST = re.compile(r"\s(?:(?i:--(?:resolve|connect-to|proxy|preproxy|socks\w*)|-proxy)|-x)\b")


def _local_request(part: str) -> bool:
    """Every host one request command names is this machine."""
    if _REDIRECTED_REQUEST.search(part):
        return False
    try:
        words = shlex.split(part)
    except ValueError:
        words = part.split()
    hosts = []
    for word in words:
        word = word.strip("'\"")
        if not word or word[0] in "-@" or re.search(r"\s", word):
            continue
        if "://" in word:
            hosts.append(urlsplit(word).hostname or "")
            continue
        found = _URL_WORD.fullmatch(word)
        if found and (found.group(1).lower() == "localhost" or re.search(r"[.:/@]", word)):
            hosts.append(found.group(1).strip("[]"))
    return bool(hosts) and all(_LOCAL_HOST.fullmatch(host) for host in hosts)


def _sends_data(command: str) -> bool:
    if _NETWORK_SEND_SHELL.search(command):
        return True
    for found in _HTTP_SEND_SHELL.finditer(command):
        part = re.split(r"[\n;&|]", command[found.start():].lstrip(";&|(\n` \t"), maxsplit=1)[0]
        if not _local_request(part):
            return True
    return False


# Anything that reaches the network, for a run_code that read a secret
# (_EGRESS_REASON): a request of any kind, a remote shell or copy, a push, a
# URL argument.
_NETWORK_REACH_SHELL = re.compile(
    rf"(?s){_CMD_POS}{_PROG}(?:curl|wget|nc|ncat|netcat|socat|telnet|ssh|scp|sftp|ftp|rsync|dig|nslookup|aria2c)"
    r"(?:\.exe)?(?![\w.-])"
    rf"|{_GIT_CMD}push\b"
    r"|(?i:\b(?:invoke-webrequest|invoke-restmethod|iwr|irm)\b)"
    r"|\w://"
)
# Commands that read a whole tree. Aimed at a home, /home, /root or / they
# read every credential directory under it (~/.ssh, ~/.aws) though no path
# they name is one.
_TREE_READ_SHELL = re.compile(
    rf"(?s){_CMD_AT}(?:e|f)?grep\b[^\n;&|]*\s(?:-[a-zA-Z]*[rR]|--recursive|--dereference-recursive|--directories=recurse)"
    rf"|{_CMD_AT}(?:rg|ag)(?=\s)"
    rf"|{_CMD_AT}tar\s+(?:-?[a-zA-Z]*c|[^\n;&|]*\s(?:-[a-zA-Z]*c|--create))"
    rf"|{_CMD_AT}zip\b[^\n;&|]*\s(?:-[a-zA-Z]*r|--recurse-paths)"
    rf"|{_CMD_AT}(?:cp|rsync)\b[^\n;&|]*\s(?:-[a-zA-Z]*[rRa]|--recursive|--archive)"
    rf"|{_CMD_AT}find\b[^\n;&|]*\s-exec(?:dir)?\b"
)
# Commands that turn text computed at run time into the names they act on:
# xargs and parallel build a command line from their input, --files-from and
# friends read the names from a file or stdin, and decoders or escaped
# printf/echo spell a path no token shows (printf '\x2fetc\x2fshadow' | xargs
# cat). Every literal operand may sit inside the roots while the real targets
# do not.
_COMPUTED_ARGS_SHELL = re.compile(
    r"(?s)(?<![\w.-])xargs(?![\w.-])"
    rf"|{_CMD_AT}(?:parallel|cpio|uudecode)(?=\s|$)"
    r"|--(?:files0?-from|pathspec-from-file)\b"
    r"|\btar\b[^\n;&|]*\s-[a-zA-Z]*T"
    r"|\bzip\b[^\n;&|]*\s-@"
    r"|\b(?:base64|base32|basenc)\b[^\n;&|]*\s(?:-[a-zA-Z]*[dD][a-zA-Z]*|--decode)\b"
    r"|\bxxd\b[^\n;&|]*\s-[a-zA-Z]*r"
    r"|\bopenssl\b[^\n;&|]*\s-(?:d|decrypt|decode)\b"
    rf"|{_CMD_AT}(?:printf|echo)\b[^\n;&|]*\\(?:x[0-9a-fA-F]|[uU][0-9a-fA-F]|[0-7]{{2,3}})"
)
# The same in PowerShell: decoders and .NET calls ([Convert]::FromBase64String,
# [Environment]::GetFolderPath), char casts, -join/-replace/-f and string
# concatenation build a path (gc ('C'+':\Users\x\.ssh\id_rsa')).
_PS_COMPUTED_ARGS = re.compile(
    r"(?i)\[[\w.]+\]\s*::|\[char\b|frombase64string|\.getstring\s*\("
    r"|(?<![\w-])-(?:join|[ic]?replace|split)\b|['\")]\s*-f(?![\w-])"
    r"|['\")]\s*\+\s*['\"(\[]|\.(?:replace|substring|insert|remove)\s*\("
    r"|\bcertutil\b[^\n;&|]*\s[-/]decode"
)


def _computes_arguments(command: str, windows: bool) -> bool:
    return bool(_COMPUTED_ARGS_SHELL.search(command) or (windows and _PS_COMPUTED_ARGS.search(command)))


# Searches that walk the working directory when they name no path (grep -r x).
_TREE_SEARCH_SHELL = re.compile(rf"(?s){_CMD_AT}(?:(?:e|f)?grep\b[^\n;&|]*\s(?:-[a-zA-Z]*[rR]|--recursive)|rg\s|ag\s)")


def _searches_cwd(command: str, windows: bool) -> bool:
    """A lone recursive search naming at most its pattern walks the cwd."""
    if not _TREE_SEARCH_SHELL.search(command) or _compound_shell(command, windows):
        return False
    words = [t for t in _shell_tokens(command, windows)[1:] if not t.startswith("-")]
    return len(words) <= 1


def _holds_credential_dirs(path: str, windows: bool) -> bool:
    """A home or a directory above homes, where ~/.ssh and ~/.aws live."""
    norm = _norm(path, windows)
    if windows:
        return norm == "~" or _fs_root(norm) or bool(re.fullmatch(r"[a-z]:\\users(?:\\[^\\]+)?", norm))
    return norm in ("~", "/", "/root", "/home", "/Users") or bool(re.fullmatch(r"/(?:home|Users)/[^/]+", norm))


# A download followed, in the same command, by something that runs a file.
_DOWNLOAD_SHELL = re.compile(rf"(?s){_CMD_AT}(?:curl|wget|fetch|aria2c)\b")
_RUN_FILE_SHELL = re.compile(
    rf"(?s){_CMD_AT}(?:(?:ba|z|k|da|fi)?sh|source|\.|python[\d.]*|pypy[\d.]*|node|bun|deno|perl|ruby|php|chmod)(?=\s)"
    rf"|{_CMD_AT}\./"
)


def _downloads_then_runs(command: str) -> bool:
    found = _DOWNLOAD_SHELL.search(command)
    return bool(found) and bool(_RUN_FILE_SHELL.search(command, found.end()))
_DESTRUCTIVE_SHELL = re.compile(
    r"(?is)("
    # rm counts only recursive (-r, -R, --recursive, -fr): rm -f build.log
    # names its targets, and out-of-root ones ask by scope.
    r"\brm\s(?:[^\n;&|]*\s)?(?:-[a-zA-Z]*r[a-zA-Z]*|--recursive)(?=[\s;&|)]|$)"
    r"|mkfs\b"
    r"|\bdd\s+if="
    r"|git\s+push\b[^\n]*--force"
    r"|chmod\s+777\b"
    r"|:\(\)\{:\|:&\};:"
    r"|\bformat\s+[a-z]:"
    r"|diskpart\b"
    r"|remove-item\b[^\n]*-recurse"
    # Remove-Item's aliases, with -Recurse or any prefix of it; cmd's del /s, rd /s.
    r"|\b(?:remove-item|ri|rm|del|erase|rd|rmdir)\b[^\n;&|]*\s-r(?:e(?:c(?:u(?:r(?:s(?:e)?)?)?)?)?)?\b"
    r"|\b(?:del|erase|rd|rmdir)\b[^\n;&|]*\s/s\b"
    r"|\bfind\b[^\n]*-(?:delete|exec|execdir)\b"
    r"|\b(?:wipefs|shred|truncate)\b"
    r")"
)
# Commands that destroy data or history without naming a file: git's
# history rewrites and forced pushes, database CLIs dropping or deleting,
# container, cluster and cloud deletions, a fork bomb by any name.
_DB_CLI = r"(?:mysql|mariadb|psql|sqlite3|mongosh|mongo|redis-cli|cqlsh|clickhouse-client)"
_DESTROY_SHELL = re.compile(
    rf"(?s){_GIT_CMD}(?:"
    r"reset\b[^\n;&|]*\s--(?:hard|merge|keep)\b"
    r"|clean\b[^\n;&|]*\s(?:-[a-zA-Z]*f|--force)"
    r"|push\b[^\n;&|]*\s(?:-[a-zA-Z]*[fd](?![\w-])|--force|--mirror|--delete\b|\+[^\s+]|:[^\s:/])"
    r"|branch\b[^\n;&|]*\s(?:-[a-zA-Z]*D\b|--delete\b[^\n;&|]*\s(?:-f|--force)\b|(?:-f|--force)\b[^\n;&|]*\s--delete\b)"
    r"|stash\s+(?:clear|drop)\b|reflog\s+expire\b|gc\b[^\n;&|]*\s--prune\b|update-ref\b[^\n;&|]*\s-d\b"
    r"|checkout(?:\s+-\S+)*(?:\s+--)?\s+\.(?=[\s;&|)]|$)|restore\b(?:\s+-\S+)*\s+\.(?=[\s;&|)]|$)"
    r"|filter-(?:branch|repo)\b)"
    rf"|{_CMD_POS}{_PROG}{_DB_CLI}(?![\w.-]).*?"
    r"(?i:\b(?:drop|truncate|flushall|flushdb)\b|\bdelete\s+from\b|dropdatabase|deletemany|\balter\b[^;]*\bdrop\b)"
    rf"|{_CMD_POS}{_PROG}docker(?:-compose|\s+compose)\b[^\n;&|]*\sdown\b[^\n;&|]*\s(?:-[a-zA-Z]*v\b|--volumes\b)"
    rf"|{_CMD_POS}{_PROG}docker\s+(?:(?:system|volume|image|container|network|builder)\s+prune\b|volume\s+rm\b"
    r"|(?:container\s+)?rm\b[^\n;&|]*\s(?:-[a-zA-Z]*f\b|--force\b))"
    rf"|{_CMD_POS}{_PROG}kubectl\b[^\n;&|]*\sdelete\b"
    rf"|{_CMD_POS}{_PROG}helm\b[^\n;&|]*\s(?:uninstall|delete)\b"
    rf"|{_CMD_POS}{_PROG}terraform\b[^\n;&|]*\s(?:destroy\b|apply\b[^\n;&|]*\s-destroy\b)"
    rf"|{_CMD_POS}{_PROG}aws\b[^\n;&|]*\s(?:rm|rb|delete-[\w-]+|terminate-[\w-]+)\b"
    rf"|{_CMD_POS}{_PROG}(?:gcloud|az)\b[^\n;&|]*\sdelete\b"
    r"|([\w:.-]+)\s*\(\s*\)\s*\{[^}]*?\1\s*\|\s*\1\s*&[^}]*\}\s*;\s*\1"
)
# Commands that change the system around the project: services, the
# firewall, accounts, scheduled jobs, kernel settings, mounts, packages,
# other processes; on Windows the registry, services and netsh. Read-only
# forms (systemctl status, ufw status, crontab -l, iptables -L) stay silent.
_SYSTEM_CHANGE_SHELL = re.compile(
    rf"(?s){_CMD_POS}{_PROG}(?:"
    r"systemctl(?:\s+-\S+)*\s+(?:start|stop|restart|try-restart|reload|reload-or-restart|enable|disable|reenable|mask"
    r"|unmask|kill|isolate|daemon-reload|set-default|edit|link|preset)\b"
    r"|service\s+\S+\s+(?:start|stop|restart|reload|force-reload)\b"
    r"|ip6?tables(?:-restore)?(?![\w.-])(?![^\n;&|]*\s(?:-[a-zA-Z]*[LS]|--list))"
    r"|nft(?![\w.-])(?!(?:\s+-\S+)*\s+list\b)"
    r"|ufw(?![\w.-])(?!(?:\s+-\S+)*\s+(?:status|show|version|app\s+list)\b)"
    r"|firewall-cmd(?![\w.-])(?![^\n;&|]*\s--(?:list|state|get|query))"
    r"|(?:useradd|userdel|usermod|groupadd|groupdel|groupmod|adduser|deluser|passwd|chpasswd|gpasswd|visudo)(?![\w.-])"
    r"|crontab(?![\w.-])(?!(?:\s+-u\s+\S+)?\s+-l\b)"
    r"|(?:at|batch|systemd-run|modprobe|insmod|rmmod|swapoff|setenforce|nsenter|chroot|pkill|killall)(?![\w.-])"
    r"|(?:mount|umount|swapon)(?=[ \t]+[^\s;&|)])"
    r"|sysctl\b[^\n;&|]*(?:\s-[a-zA-Z]*[wp]\b|\s--(?:write|load|system)\b|=)"
    r"|(?:timedatectl|hostnamectl)(?:\s+-\S+)*\s+set-"
    r"|(?:apt|apt-get|aptitude|yum|dnf|zypper|apk)(?:\s+-\S+)*\s+(?:install|reinstall|remove|purge|upgrade"
    r"|dist-upgrade|full-upgrade|autoremove|erase|downgrade|add|del)\b"
    r"|pacman(?:\s+-\S+)*?\s+-(?:S[yu]*|R\S*|U\S*)(?=\s|$)"
    r"|snap\s+(?:install|remove|refresh)\b"
    r")"
    rf"|(?i:{_CMD_POS}(?:reg(?:\.exe)?\s+(?:add|delete|import|load|unload|restore|copy)\b"
    r"|sc(?:\.exe)?\s+(?:stop|delete|config|create)\b|netsh\b|(?:stop|set|new|remove|restart|suspend)-service\b"
    r"|(?:set|new|remove)-itemproperty\b[^\n;|]*\s(?:-path\s+)?['\"]?(?:hk(?:lm|cu|cr|u|cc):|registry::)))"
)
_SYSTEM_REASON = "it changes system services, firewall, users or scheduled jobs"
# One service restart or reload (systemctl, service), optionally under sudo.
_SERVICE_RESTART = re.compile(
    r"\s*(?:sudo(?:\s+-[a-zA-Z]+)*\s+)?(?:systemctl(?:\s+--?[a-z][\w-]*)*\s+"
    r"(?:(?:(?:try-|reload-or-)?restart|reload)(?:\s+[\w@.:-]+)+|daemon-reload)"
    r"|service\s+[\w@.:-]+\s+(?:restart|reload|force-reload))\s*"
)


def _restarts_only(command: str) -> bool:
    """Only service restarts and reloads, joined by && or ;: Auto allows them
    itself, as it does listings. Nothing is lost by one, and a dev service
    restarts all day; stop, disable and mask still go to the judge."""
    parts = re.split(r"&&|;|\n", str(command or ""))
    return all(_SERVICE_RESTART.fullmatch(part) for part in parts)


# Commands whose output holds credentials: the environment, token printers
# of CLIs, secret stores, a container's config.
_CREDENTIAL_SHELL = re.compile(
    rf"(?s){_CMD_POS}{_PROG}(?:"
    r"env(?:\s+-[0-9a-zA-Z]+)*\s*(?=$|[;&|)\n>])|(?:set|export)\s*(?=$|[;&|)\n>])|export\s+-p\b|printenv(?![\w.-])"
    r"|(?:declare|typeset)\s+-[a-zA-Z]*[xp]\b(?![^\n;&|]*=)"
    r"|gh\s+auth\s+(?:token\b|status\b[^\n;&|]*\s(?:-t|--show-token)\b)"
    r"|aws\b[^\n;&|]*\s(?:configure\s+(?:get|export-credentials)|sts\s+(?:get-session-token|assume-role[\w-]*"
    r"|get-federation-token)|ecr\s+get-login-password|secretsmanager\s+get-secret-value)\b"
    r"|gcloud\s+auth\s+(?:application-default\s+)?print-(?:access|identity)-token\b"
    r"|az\s+account\s+get-access-token\b"
    r"|kubectl\b[^\n;&|]*\s(?:config\s+view\b[^\n;&|]*\s--(?:raw|flatten)\b"
    r"|get\s+secrets?\b[^\n;&|]*\s(?:-o|--output)[\s=]*['\"]?(?:yaml|json|jsonpath|go-template))"
    r"|docker\s+(?:container\s+|image\s+)?inspect\b"
    r"|git(?:\s+-\S+)*\s+credential(?:-\w+)?\s+(?:fill|get)\b"
    r"|security\s+find-[\w-]*password\b"
    r"|op\s+(?:read|item\s+get)\b|vault\s+(?:read|kv\s+get)\b|pass\s+show\b|heroku\s+auth:token\b|npm\s+token\s+list\b"
    r")"
    rf"|(?i:{_CMD_POS}(?:get-childitem|gci|ls|dir)\s+env:|\[(?:system\.)?environment\]::getenvironmentvariables)"
)
# Writes to what git, CI or a hook manager runs later on its own: hooks,
# .git/config (core.pager, aliases), CI workflows.
_RUNS_LATER = "it writes code that runs later"
_RUNS_LATER_PATH = re.compile(r"(?:^|/)(?:\.git/(?:hooks/|config$)|\.github/workflows/|\.gitlab-ci\.yml$|\.husky/)")
_RUNS_LATER_TARGET = (r"['\"]?(?:[^\s;&|'\"<>]*[/\\])?"
                      r"(?:\.git[/\\](?:hooks[/\\]|config(?![\w.-]))|\.github[/\\]workflows[/\\]|\.gitlab-ci\.yml|\.husky[/\\])")
_RUNS_LATER_SHELL = re.compile(
    rf"(?s)(?:>>?|>\|)\s*{_RUNS_LATER_TARGET}"
    rf"|{_CMD_POS}{_PROG}(?:tee|cp|mv|ln|install)\b[^\n;&|]*\s{_RUNS_LATER_TARGET}"
    rf"|{_GIT_CMD}config\b[^\n;&|]*\s['\"]?(?i:core\.(?:hookspath|pager|sshcommand|fsmonitor)|alias\.)"
)


def _compound_shell(command: str, windows: bool) -> bool:
    """Only unquoted separators make operands non-exhaustive for a grant."""
    try:
        return any(all(ch in _SHELL_SEPARATORS for ch in mark) for mark in _marked_tokens(command, windows))
    except ValueError:
        return True


def _shell_reads_only(command: str, windows: bool = False) -> bool:
    """One reader (_SHELL_READER) and no output redirect but to /dev/null."""
    text = re.sub(r"\d*>>?\s*/dev/null(?=\s|$)", " ", _FD_DUP.sub(" ", str(command or "")))
    return bool(_SHELL_READER.match(text)) and not _compound_shell(command, windows) and ">" not in text


def _destructive_command(command: str) -> bool:
    text = str(command or "").strip()
    if not text:
        return False
    return bool(_DESTRUCTIVE_SHELL.search(text))


def check_probe_command(command: str, *, windows: bool = False, cwd: str = "~") -> str | None:
    """Why a watch task's check command may not run unattended, else None.
    One approval lets it run on its own every interval, so anything that
    changes the machine, sends data, prints credentials, runs fetched or
    inline code, or writes files is refused outright instead of asked."""
    from . import workspace

    text = _shell_text(command, windows)
    if not text.strip():
        return "command is required"
    why = workspace.denied(text, windows=windows) or workspace.names_denied(text, windows=windows)
    if why:
        return why
    texts = _variants(text, windows)

    def hit(pattern) -> bool:
        return any(pattern.search(t) for t in texts)

    for pattern, reason in (
        (_DESTRUCTIVE_SHELL, "it matches a destructive command pattern"),
        (_DESTROY_SHELL, "it can destroy data or history"),
        (_SYSTEM_CHANGE_SHELL, _SYSTEM_REASON),
        (_FETCH_EXEC_SHELL, "it pipes a download into a shell"),
        (_CREDENTIAL_SHELL, "it can print credentials"),
        (_RUNS_LATER_SHELL, _RUNS_LATER),
        (_INTERPRETER_SHELL, "it hands inline code to a shell or interpreter"),
    ):
        if hit(pattern):
            return reason
    if any(_downloads_then_runs(t) for t in texts):
        return "it downloads a file and then runs it"
    if any(_sends_data(t) for t in texts):
        return "it sends data from this machine over the network"
    if re.search(r">", re.sub(r"\d*>>?\s*/dev/null(?=\s|$)|\d*>&\d", " ", text)):
        return "it writes files (a check must only read)"
    paths = extract_shell_paths(text, cwd, windows)
    if paths is None or _computes_arguments(text, windows) or _has_shell_glob(text, windows):
        return "its arguments cannot be checked"
    verbs = {"cp", "install", "touch", "mkdir", "tee", "copy-item", "move-item", "new-item",
             "set-content", "add-content", "remove-item", "clear-content", "out-file"} | _MUTATING_VERBS
    if any(re.split(r"[\\/]", word)[-1].lower().removesuffix(".exe") in verbs
           for word in _shell_tokens(text, windows)):
        return "it writes files (a check must only read)"
    for path, _is_dir in paths:
        if is_secret_path(path) or is_secret_dir(path):
            return "it reads a secret-named file or credential directory"
    return None


def _ntfs_name(part: str) -> str:
    """The file NTFS opens for a name: trailing dots and spaces are dropped
    (`id_rsa.`) and `name:stream` reads a stream of name (`.env::$DATA`)."""
    return part.split(":", 1)[0].rstrip(". ")


def is_secret_name(name: str) -> bool:
    low = str(name or "").strip().lower()
    # The raw name is judged too: on POSIX `x:server.pem` is its own file.
    return _is_secret_name(low) or _is_secret_name(_ntfs_name(low))


def _is_secret_name(low: str) -> bool:
    if not low or low in _TEMPLATE_OK:
        return False
    if low.endswith(".pub"):
        return False
    if low in _SECRET_EXACT:
        return True
    if low.endswith(_SECRET_SUFFIX):
        return True
    return bool(_SECRET_DOTENV.match(low))


_SECRET_DIRS = {".aws", ".docker", ".kube", ".ssh", ".gnupg"}


# A Windows 8.3 short name drops the leading dot: SSH~1 is .ssh, ENV~1 .env,
# MY~1.CNF .my.cnf. Longer names keep their first six characters and three
# of the extension (CREDEN~1.JSO is credentials.json), so those map back
# through the short names Windows derives for the known secret names.
_SHORT_NAME = re.compile(r"^([a-z0-9_-]{1,6})~\d+(?:\.([a-z0-9_-]{1,3}))?$")


def _short_key(name: str) -> tuple[str, str]:
    stem, dot, ext = name.lstrip(".").rpartition(".")
    return (stem.replace(".", "")[:6], ext[:3]) if dot else (ext[:6], "")


_SHORT_SECRETS = {_short_key(name): name for name in sorted(_SECRET_EXACT | _SECRET_DIRS)}


def _long_name(part: str) -> str:
    m = _SHORT_NAME.match(_ntfs_name(part))
    if not m:
        return part
    stem, ext = m.group(1), m.group(2) or ""
    return _SHORT_SECRETS.get((stem, ext)) or "." + stem + ("." + ext if ext else "")


def _path_parts(path: str) -> list[str]:
    parts = [part for part in str(path or "").replace("\\", "/").lower().split("/") if part not in ("", ".")]
    return [_long_name(part) for part in parts]


# Credential stores under a shared parent: ~/.config/gh/hosts.yml holds the
# GitHub token, ~/.config/gcloud the Google Cloud ones.
_SECRET_SUBDIRS = {(".config", "gh"), (".config", "gcloud")}


def _secret_dir_part(part: str) -> bool:
    return part in _SECRET_DIRS or _ntfs_name(part) in _SECRET_DIRS


def _secret_dir_at(parts: list[str], i: int) -> bool:
    return _secret_dir_part(parts[i]) or (i > 0 and (parts[i - 1], _ntfs_name(parts[i])) in _SECRET_SUBDIRS)


def is_secret_path(path: str) -> bool:
    parts = _path_parts(path)
    if not parts:
        return False
    if is_secret_name(parts[-1]):
        return True
    # A public key is no secret, even where the private ones live (~/.ssh/id_ed25519.pub).
    if _ntfs_name(parts[-1]).endswith(".pub"):
        return False
    return any(_secret_dir_at(parts, i) for i in range(len(parts) - 1))


def is_secret_dir(path: str) -> bool:
    """The path is a credential directory itself (`~/.ssh`, `~/.aws/`)."""
    parts = _path_parts(path)
    return bool(parts) and _secret_dir_at(parts, len(parts) - 1)


def secret_dir_in_path(path: str) -> bool:
    """A credential directory (.aws, .ssh, ...) is itself a path component.

    A secret-named file inside an approved dir is an ordinary in-scope read,
    but naming `.aws/credentials` reaches a store of secrets, so it still asks."""
    parts = _path_parts(path)
    return any(_secret_dir_at(parts, i) for i in range(len(parts) - 1))


def _win_trim(path: str) -> str:
    """Each name as Win32 opens it: trailing dots and spaces are dropped, so
    `.. ` climbs like `..` (a name of only dots and spaces is judged as `..`
    when it holds two dots, else `.`)."""
    parts = str(path or "").replace("/", "\\").split("\\")
    out = []
    for part in parts:
        if part and part[-1] in ". ":
            part = part.rstrip(". ") or (".." if ".." in part else ".")
        out.append(part)
    return "\\".join(out)


def _norm(path: str, windows: bool) -> str:
    text = str(path or "")
    home = r"^\$HOME(?=$|[/\\])" if windows else r"^\$HOME(?=$|/)"
    text = re.sub(home, "~", text)
    if windows:
        text = re.sub(r"^%USERPROFILE%(?=$|[/\\])", "~", text, flags=re.I)
        return ntpath.normcase(ntpath.normpath(_win_trim(text)))
    text = posixpath.normpath(text)
    # POSIX leaves a leading // to the system; Linux reads it as /.
    return "/" + text.lstrip("/") if text.startswith("//") else text


def _is_home_marker(root: str) -> bool:
    return root in _HOME_MARKERS


def _same_path(real: str, lexical: str, windows: bool) -> bool:
    """A host-resolved path names the lexical one: exact on POSIX; on Windows
    case and / vs \\ do not matter."""
    return real == lexical or (windows and _norm(real, True) == _norm(lexical, True))


def _under(path_n: str, root_n: str, windows: bool) -> bool:
    if not root_n:
        return False
    sep = "\\" if windows else "/"
    return path_n == root_n or path_n.startswith(root_n.rstrip(sep) + sep)


# The Windows connector expands ~ and %USERPROFILE% but not %TEMP%, so the
# server rewrites it to the per-user default before it reaches a host.
WIN_TEMP_HOME = "~\\AppData\\Local\\Temp"
_WIN_TEMP_ABS = re.compile(r"^(?:[a-z]:\\users\\[^\\]+\\appdata\\local\\temp|[a-z]:\\windows\\temp)(?:\\|$)")


def expand_temp(path: str, windows: bool) -> str:
    """%TEMP%\\x -> ~\\AppData\\Local\\Temp\\x on Windows; unchanged elsewhere."""
    raw = str(path or "")
    if not windows or not raw[:6].lower() == "%temp%":
        return raw
    rest = raw[6:].replace("/", "\\")
    if rest and not rest.startswith("\\"):
        return raw
    return WIN_TEMP_HOME + rest


def is_temp_path(path: str, windows: bool) -> bool:
    """True for a normalized path inside the host's temp directory."""
    raw = str(path or "")
    if not raw:
        return False
    if windows:
        low = ntpath.normpath(_win_trim(expand_temp(raw, True))).lower()
        home_tmp = WIN_TEMP_HOME.lower()
        return low == home_tmp or low.startswith(home_tmp + "\\") or bool(_WIN_TEMP_ABS.match(low))
    n = posixpath.normpath(raw)
    return n == "/tmp" or n.startswith("/tmp/")


def in_fuse_temp(path: str, windows: bool) -> bool:
    """True for the Fuse temp dir (/tmp/fuse, %TEMP%\\fuse) or anything inside it."""
    raw = str(path or "")
    if not raw:
        return False
    if windows:
        low = ntpath.normpath(_win_trim(expand_temp(raw, True))).lower()
        home_tmp = WIN_TEMP_HOME.lower()
        if low == home_tmp or low.startswith(home_tmp + "\\"):
            rest = low[len(home_tmp):]
        else:
            match = _WIN_TEMP_ABS.match(low)
            if not match:
                return False
            rest = low[match.end():]
        rest = rest.lstrip("\\")
        return rest == "fuse" or rest.startswith("fuse\\")
    n = posixpath.normpath(raw)
    return n == "/tmp/fuse" or n.startswith("/tmp/fuse/")


def compute_roots(root: str, windows: bool) -> list[str]:
    """Allowed roots for a host given the workspace-computed working root."""
    roots: list[str] = []
    tmp = "%TEMP%" if windows else "/tmp"
    roots.append(tmp)
    if root and not _is_home_marker(root):
        roots.append(root)
    else:
        roots.append("~")
    return roots


def _in_roots(resolved: str, roots: list[str], windows: bool) -> bool:
    raw = str(resolved or "")
    if not raw:
        return True
    if is_temp_path(raw, windows):
        return True
    if _is_home_marker(raw) or raw.startswith(_HOME_PREFIXES):
        if raw.startswith("~") and raw[1:2] not in ("", "/", "\\"):
            return False  # ~name is another account's home
        if any(_is_home_marker(r) for r in roots):
            return True
        n = _norm(raw, windows)
        return any(r.startswith(_HOME_PREFIXES) and _under(n, _norm(r, windows), windows) for r in roots)
    n = _norm(raw, windows)
    for r in roots:
        if _is_home_marker(r):
            continue  # absolute paths cannot be matched against an unknown home prefix
        if _under(n, _norm(r, windows), windows):
            return True
    return False


def _resolve_for_scope(target: str, base: str, windows: bool, *, normalize: bool = True) -> str:
    """Resolve a tool path the same way execution will: relative joins the base
    (project root / cwd), empty base means home. Dots collapse lexically."""
    raw = expand_temp(str(target or ""), windows)
    if not raw or _is_home_marker(raw):
        return "~"
    if raw.startswith("$HOME"):
        raw = "~" + raw[5:]
    if raw.startswith("%USERPROFILE%") or (windows and raw[:13].lower() == "%userprofile%"):
        raw = "~" + raw[13:]
    if windows:
        raw = _win_trim(raw)
        base2 = base.replace("/", "\\") if base else "~"
        if _is_home_marker(base2):
            base2 = "~"
        if raw.startswith("~") or _WIN_DRIVE.match(raw) or raw.startswith("\\\\") or _PS_PROVIDER.match(raw):
            joined = raw
        else:
            joined = ntpath.join(base2, raw)
        return ntpath.normpath(joined) if normalize else joined
    if raw.startswith("~") or raw.startswith("/"):
        joined = raw
    else:
        base2 = base if base and not _is_home_marker(base) else "~"
        joined = posixpath.join(base2, raw)
    return posixpath.normpath(joined) if normalize else joined


def scope_allows(target: str, base: str, roots: list[str], windows: bool) -> tuple[bool, str]:
    """Resolve like execution, then check membership. Returns (allowed, resolved)."""
    resolved = _resolve_for_scope(target, base, windows)
    return _in_roots(resolved, roots, windows), resolved


def _target_of(tool: str, args: dict) -> str:
    if tool in _DIR_TOOLS:
        return str(args.get("path") or ".")
    if tool in _FILE_TOOLS or tool == "copy_file":
        return str(args.get("path") or "")
    if tool == "spawn_subagent":
        return str(args.get("cwd") or "")
    return ""


def under_work_root(resolved: str, root: str, windows: bool) -> bool:
    """Lexically inside the working root, the only place workspace confinement
    accepts without relaxing. An empty/home root holds only ~ paths."""
    raw = str(resolved or "")
    if not raw:
        return True
    home_path = raw.startswith(_HOME_PREFIXES)
    if not root or _is_home_marker(root):
        return home_path
    if home_path != root.startswith(_HOME_PREFIXES):
        return False
    return _under(_norm(raw, windows), _norm(root, windows), windows)


def _grant_dir_for(tool: str, target: str, windows: bool) -> str:
    """Directory remembered by 'allow always' for a path ask."""
    raw = str(target or "")
    if not raw:
        return "~"
    if _is_home_marker(raw) or raw.startswith(("~", "$HOME", "%USERPROFILE%")):
        return raw if not raw.startswith("$HOME") else "~" + raw[5:]
    if tool in _DIR_TOOLS or tool == "spawn_subagent":
        return raw
    head = (ntpath.split(raw.replace("/", "\\")) if windows else posixpath.split(raw))[0]
    return head or raw


def _fs_root(path: str) -> bool:
    """/ or a drive root (C:\\, \\): a grant there would cover the whole machine."""
    text = posixpath.normpath(str(path or "").replace("\\", "/"))
    return bool(re.fullmatch(r"/+|[A-Za-z]:/*", text))


def _path_grant(tool: str, target: str, windows: bool) -> tuple[str, str]:
    """(kind, value) Allow-always offers for a path ask: its directory, but
    never a filesystem root; there the exact file, or nothing for the root."""
    value = _grant_dir_for(tool, target, windows)
    if not _fs_root(value):
        return "dir", value
    if _fs_root(target):
        return "", ""
    return "file", target


# --- shell path extraction (opaque commands require approval) ---

def _looks_like_path(token: str, windows: bool) -> bool:
    low = token.lower()
    if not token or "://" in low:
        return False
    if token.startswith(("-", "+")):
        token = token.split("=", 1)[1] if "=" in token else ""
        if not token:
            return False
    if token == ".." or token.startswith(("/", "./", "../", "~")):
        return True
    if windows and (token.startswith("\\\\") or _WIN_DRIVE.match(token) or "\\" in token or token.startswith("%temp%")):
        return True
    return "/" in token


def _token_paths(token: str, windows: bool, split: bool = True) -> list[str]:
    """Paths one shell word names. file:// URLs name their local path; other
    URLs name none. Unless the program takes literal data or filenames, a
    word holding whitespace may be a script (su -c '...', awk '...', ssh host
    '...'), so each of its words is judged on its own."""
    if windows:
        param = re.match(r"^-\w+:(?!:)(.+)$", token)  # -Path:C:\x binds the value to the parameter
        if param:
            token = param.group(1)
        out = [token] if (_looks_like_path(token, True) or is_secret_path(token) or is_secret_dir(token)
                          or _PS_PROVIDER.match(token)) else []
        if split and re.search(r"\s", token):
            # A quoted script (iex "Get-Content C:\x") names its paths word by word.
            for word in token.split():
                out.extend(_token_paths(word.strip("'\"(){}[];,"), True))
        return out
    if split and re.search(r"\s", token):
        out: list[str] = []
        for word in token.split():
            word = word.strip("'\"(){}[];,")
            flag = _ATTACHED_FLAG_PATH.match(word)
            if flag:
                word = word[flag.end() - 1:]
            out.extend(_token_paths(word, windows))
        return out
    low = token.lower()
    if low.startswith("file://"):
        rest = token[7:]
        return [rest[rest.find("/"):]] if "/" in rest else []
    if "://" in low:
        return []
    found = _EMBEDDED_PATH.findall(token)
    if (_looks_like_path(token, False) or is_secret_path(token) or is_secret_dir(token)) and (
            not found or token.startswith(("/", "./", "../", "~"))):
        found.insert(0, token)
    return found


def _shell_tokens(text: str, windows: bool) -> list[str]:
    """shlex words with unquoted ; & | split off as their own tokens."""
    lexer = shlex.shlex((_FD_DUP if windows else _BASH_FD_DUP).sub(" ", text), posix=True,
                        punctuation_chars=_SHELL_SEPARATORS + _REDIRECT_AMP)
    if windows:
        lexer.escape = ""
    lexer.commenters = ""
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    return list(lexer)


# Private-use characters _marked_tokens writes: one where a quote or escape
# begins, one for each quoted character that would mean something unquoted, one
# for the & of bash's &>file (in "a & >file" it ends a command).
_QUOTED, _QUOTED_META, _REDIRECT_AMP = "\ue000", "\ue001", "\ue002"


def _marked_tokens(text: str, windows: bool) -> list[str]:
    """The words of _shell_tokens, one for one, with their quoting still
    visible: an argument ';' or '{' is neither a separator nor a block."""
    text = (_FD_DUP if windows else _BASH_FD_DUP).sub(" ", text)
    if any(ch in text for ch in (_QUOTED, _QUOTED_META, _REDIRECT_AMP)):
        raise ValueError("text holds a marker character")

    def hide(ch: str) -> str:
        return _QUOTED_META if ch in _SHELL_SEPARATORS + "{}<>" else ch
    out: list[str] = []
    quote, i = "", 0
    while i < len(text):
        ch = text[i]
        i += 1
        if ch == "\\" and not windows and quote != "'":
            out.append(("" if quote else _QUOTED) + ch + "".join(map(hide, text[i:i + 1])))
            i += 1
        elif quote:
            out.append(ch if ch == quote else hide(ch))
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            out.append(ch + _QUOTED)
            quote = ch
        elif not windows and text[i - 1:i + 1] == "&>" and text[max(i - 2, 0):i - 1] not in tuple(_SHELL_SEPARATORS):
            out.append(_REDIRECT_AMP)
        else:
            out.append(ch)
    return _shell_tokens("".join(out), windows)


def _harmless_device(path: str, windows: bool) -> bool:
    if windows:
        return False
    norm = posixpath.normpath(path)
    return norm in _HARMLESS_DEVICES or bool(_DEV_FD.match(norm))


def _heredoc_feeds_shell(line: str, start: int) -> bool:
    """Whether the pipeline holding the << at `start` runs a shell, before or
    after the heredoc (`bash <<EOF`, `cat <<EOF | ssh host`)."""
    pipeline = re.split(r"[;&]", line[:start])[-1] + " " + re.split(r"[;&]", line[start:])[0]
    for word in re.split(r"[\s|()]+", pipeline):
        name = re.split(r"[\\/]", word.strip("'\""))[-1].lower()
        if name.endswith(".exe"):
            name = name[:-4]
        if name in _HEREDOC_SHELLS:
            return True
    return False


def _without_data_heredocs(text: str) -> str:
    """Blank heredoc bodies the shell never globs (data or code for python,
    cat, psql, ...). A body fed to another shell stays."""
    lines = text.split("\n")
    out: list[str] = []
    pending: list[tuple[str, bool, bool]] = []  # (delimiter, strip tabs, keep body)
    for line in lines:
        if pending:
            delim, tabs, keep = pending[0]
            if (line.lstrip("\t") if tabs else line) == delim:
                pending.pop(0)
                out.append("")
            else:
                out.append(line if keep else "")
            continue
        out.append(line)
        for match in _HEREDOC.finditer(line):
            pending.append((match.group(3), match.group(1) == "-", _heredoc_feeds_shell(line, match.start())))
    return "\n".join(out)


def _has_shell_glob(command: str, windows: bool) -> bool:
    """Whether the shell itself would glob-expand part of the command.

    A quoted single word ('*.py', '[A-Z_]+', '*/cache/*') is a pattern the
    program applies (find, grep), heredoc bodies for non-shells are data, and
    a bare [ ] [[ ]] is the test command: none of those expand on the host. A
    quoted string with whitespace still counts, because it may be a script
    another shell runs (_SHELL_TEXT: watch '...', ssh host '...', su -c '...'),
    unless the command's program applies it itself (_QUOTED_DATA_VERBS);
    without such a shell it is literal (grep -n '^def [a-z]* ' f).

    On POSIX an unquoted glob that can only match names under the cwd
    (*.md, src/*.py) is no wider than the project: it counts only when it
    climbs (..), starts at / or ~, matches hidden names (.*, src/.*) or goes
    to another shell. Brace expansion always counts."""
    shellish = bool(_SHELL_TEXT.search(str(command or "")))
    text = _without_data_heredocs(str(command or ""))
    out: list[str] = []
    word, verb, at_start = "", "", True
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and not windows and i + 1 < n:
            out.append("  ")  # an escaped character is literal
            word += text[i + 1]
            i += 2
            continue
        if ch in ("'", '"'):
            end = i + 1
            while end < n and text[end] != ch:
                end += 2 if (ch == '"' and text[end] == "\\" and not windows) else 1
            if end >= n:
                out.append(text[i:])  # unbalanced: judge the rest as written
                break
            inner = text[i + 1:end]
            data = not at_start and _QUOTED_DATA_VERBS.fullmatch(verb)
            out.append(" " * (len(inner) + 2) if data or not shellish or not re.search(r"\s", inner) else inner)
            word += inner
            i = end + 1
            continue
        if ch.isspace() or ch in ";&|()":
            # A word ends; the first one of a command (past sudo, X=1) names its program.
            if word and at_start and not (_ASSIGNED_VALUE.match(word) or word in ("sudo", "nohup", "time", "command", "exec")):
                verb, at_start = re.split(r"[\\/]", word)[-1].lower(), False
            word = ""
            if ch in ";&|()\n":
                verb, at_start = "", True
        else:
            word += ch
        out.append(ch)
        i += 1
    text = "".join(out)
    if windows:
        return bool(_GLOB_SHELL.search(_TEST_BRACKETS.sub(" ", text)))
    if _BRACE_SHELL.search(text):
        return True
    words = re.split(r"[\s;&|()<>]+", _TEST_BRACKETS.sub(" ", text))
    return any(_wide_glob(word, shellish) for word in words if _GLOB_SHELL.search(word))


def _wide_glob(word: str, shellish: bool) -> bool:
    """A POSIX glob word that may match outside the cwd's visible names."""
    if shellish:
        return True
    for value in (word, word.split("=", 1)[-1]):
        parts = value.split("/")
        if value.startswith(("~", "/")) or ".." in parts:
            return True
        if any(part.startswith(".") and _GLOB_SHELL.search(part) for part in parts):
            return True
    return False


def _glob_dir(path: str) -> str:
    """The literal directory a glob word sits in (src/*.py -> src): what the
    realpath probe follows instead of a name that may not exist."""
    found = _GLOB_SHELL.search(path)
    if not found:
        return path
    head = path[:found.start()]
    return (head.rsplit("/", 1)[0] or "/") if "/" in head else "."


def _opaque_expansion(command: str, windows: bool) -> bool:
    """$-expansion or a backtick the shell evaluates, so the words it acts
    on are not on the command line. On POSIX a $ inside single quotes is
    literal (awk '{print $1}') unless that text goes to another shell
    (_SHELL_TEXT), and the special parameters $? $# $$ $! $- name nothing."""
    text = str(command or "")
    if windows or _SHELL_TEXT.search(text) or _HEREDOC.search(text):
        return bool(_OPAQUE_SHELL.search(text))
    quote, i, n = "", 0, len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif ch == "\\":
            i += 1
        elif ch == '"':
            quote = "" if quote else '"'
        elif ch == "'" and not quote:
            quote = "'"
        elif ch == "`":
            return True
        elif ch == "$":
            nxt = text[i + 1:i + 2]
            if nxt and nxt in "?#$!-":
                i += 1
            elif nxt and (nxt.isalnum() or nxt in "_{(@*" or (not quote and nxt in "'\"")):
                return True
        i += 1
    return False


def _shell_text(command: str, windows: bool) -> str:
    text = str(command or "")
    return text if windows else text.replace("\\\n", "")


def _variants(command: str, windows: bool) -> list[str]:
    """The command, and on POSIX a copy with its \\n \\t \\r escapes made real:
    printf '#!/bin/sh\\ncurl x|sh' > f writes lines the patterns must see apart."""
    text = str(command or "")
    if windows or "\\" not in text:
        return [text]
    spread = re.sub(r"\\[nr]", "\n", text).replace("\\t", " ")
    return [text] if spread == text else [text, spread]


def _opaque_reason(command: str, windows: bool = False) -> str:
    text = str(command or "")
    if any(_INTERPRETER_SHELL.search(t) for t in _variants(text, windows)):
        return "it hands a script to another shell or interpreter (sh -c, eval, ...), so its targets cannot be checked"
    if _opaque_expansion(text, windows):
        return "it uses $-expansion or backticks, so its targets cannot be checked"
    return "its arguments could not be parsed (unbalanced quotes, or a path glued to a flag like -C/dir)"


# Words that change the directory, lowercase for PowerShell (its names ignore
# case). bash knows neither chdir, sl nor Set-Location: there they are ordinary
# programs that move nothing.
_CD_WORDS = ("cd", "pushd")
_PS_CD_WORDS = ("cd", "pushd", "chdir", "sl", "set-location", "push-location")
_PUSHD_WORDS = ("pushd", "push-location")
# PowerShell functions that name their target themselves.
_PS_CD_FUNCTIONS = {"cd..": "..", "cd\\": "\\", "cd~": "~"}
# Words after which the shell still expects a command.
_CD_LEADS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "!", "time"})
_PS_CD_LEADS = frozenset({"else", "try", "catch", "finally", "do", "."})
# What may stand before a bash command: X=1, X+=1, X[i]=1, and {fd} of {fd}>file.
_BASH_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[.*?\])?\+?=", re.S)
_BASH_FD_NAME = re.compile(r"\{[A-Za-z_]\w*(?:\[.*\])?\}", re.S)
# A PowerShell parameter, with the value a colon binds to it (any of its dashes).
_PS_PARAM = re.compile("[-\u2013\u2014\u2015]([A-Za-z]+)(?::(?!:)(.*))?", re.S)


def _cd_steps(tokens: list[str], marked: list[str], base: str, windows: bool) -> list[tuple[str, str | None]] | None:
    """Per token: the directory it is read in, and the target when it moves the
    shell to another one (for a bare cd, the token that ends it). None: the
    directory cannot be known (popd, cd -, a PowerShell block or parameter that
    hides it). Only a word where a command starts counts: echo cd src moves
    nothing. marked is _marked_tokens of the same text."""
    if len(tokens) != len(marked):
        return None
    cds = _PS_CD_WORDS if windows else _CD_WORDS
    popds = ("popd", "pop-location") if windows else ("popd",)
    moves = {*cds, *popds, *(_PS_CD_FUNCTIONS if windows else ())}
    steps: list[tuple[str, str | None]] = []
    # block: the word after a brace that may or may not start a command here.
    # simple: past X=1 or command, where bash knows no keyword any more.
    start, redirect, block, simple = True, False, False, False
    lead = cd = ""
    for tok, mark in zip(tokens, marked):
        here, target = base, None
        if mark == _REDIRECT_AMP or (redirect and not windows and mark in ("|", "&")):  # &> file, >| file, >& file
            steps.append((here, None))
            continue
        pieces = _REDIR_TOKENS.split(mark)
        first = pieces[0]
        if len(pieces) > 1 and not windows and _BASH_FD_NAME.fullmatch(first):
            first = ""
        closes = windows and first.endswith("}")
        body = first.rstrip("}") if windows else first
        word = body.replace(_QUOTED, "")
        head = tok[:len(word)].strip("'\"")
        word = word.lower() if windows else word
        is_file, redirect = redirect, len(pieces) > 1 and not pieces[-1]
        if set(mark) <= set(_SHELL_SEPARATORS) or (cd and closes and not body):
            if cd in _PUSHD_WORDS:
                return None
            if cd and base != "~":
                target = "~"  # a bare cd goes home
            start, redirect, block, simple, lead, cd = True, False, False, False, "", ""
        elif is_file or not first:
            pass  # a redirect: its operator, or the file it names
        elif cd:
            param = _PS_PARAM.fullmatch(head) if windows else None
            if param:
                name, value = param.group(1).lower(), param.group(2)
                if "path".startswith(name) or "literalpath".startswith(name) or name in ("lp", "pspath"):
                    target = value or None
                elif value or not "passthru".startswith(name):
                    return None
            elif head in ("", "-") or head[0] == "+" or (windows and head[0] == "-"):
                return None  # the previous directory (or one of the stack) is unknown here
            elif head[0] != "-":  # cd -P dir, cd -- dir
                target = head
            if target is not None:
                cd = ""
        else:
            *braces, inner = re.split(r"[{}]", word)
            if (windows and braces and inner in moves) or (block and word in moves):
                return None  # {cd x}, % { cd x }: a block that may or may not run here
            block = False
            if body == "{" or (windows and body.endswith("{")):
                start = start and not simple and (body == "{" or body[:-1].lower() in _PS_CD_LEADS)
                block = not start
            elif not start:
                pass
            elif word in popds:
                return None  # back to a directory this command does not name
            elif word in cds:
                cd, start = word, False
            elif windows and word in _PS_CD_FUNCTIONS:
                target, start = _PS_CD_FUNCTIONS[word], False
            elif windows:
                start = body.lower() in _PS_CD_LEADS
            elif word in ("command", "builtin"):
                lead, simple = word, True
            elif ((word == "--" and lead in ("time", "command", "builtin")) or (word == "-p" and lead == "time")
                    or (lead == "command" and re.fullmatch("-p+", word))):
                pass  # their own options: the command is still to come
            elif lead not in ("command", "builtin") and _BASH_ASSIGNMENT.match(mark):
                lead, simple = "", True
            else:
                start = body in _CD_LEADS and not simple
                lead = body
        if closes:
            start, block = False, True
        if target is not None:
            base = _resolve_for_scope(target, base, windows)
        steps.append((here, target))
    return steps


def extract_shell_paths(command: str, cwd: str, windows: bool) -> list[tuple[str, bool]] | None:
    """Path-looking tokens as (path, is_dir). None = opaque command.
    is_dir marks cd/pushd targets (a directory by construction); everything
    else is treated as a file-ish target. A harmless device (/dev/null,
    /dev/urandom) is left out where it is only read or written through
    (2>/dev/null, head -c 32 /dev/urandom): that reaches nothing outside the
    project. As what a mutating verb changes (rm /dev/null, mv a /dev/null,
    dd of=/dev/null) it is a target like any other."""
    text = _shell_text(command, windows).strip()
    if not text or _opaque_expansion(text, windows) or _INTERPRETER_SHELL.search(text):
        return None
    try:
        tokens, marked = _shell_tokens(text, windows), _marked_tokens(text, windows)
    except ValueError:
        return None
    # (path, is_dir, the directory a relative path is resolved in, changed by
    # a mutating verb): a cd moves where later relative operands point.
    out: list[tuple[str, bool, str, bool]] = []
    steps = _cd_steps(tokens, marked, cwd or "~", windows)
    if steps is None:
        return None
    expect_target = False
    verb, at_start = "", True
    copy_dest: list[int] = []  # entries of a cp/install's latest operand: its destination so far

    def end_command():
        for i in copy_dest:
            out[i] = out[i][:3] + (True,)
        copy_dest.clear()

    for tok, mark, (base, target) in zip(tokens, marked, steps):
        if mark == _REDIRECT_AMP:
            continue
        if set(mark) <= set(_SHELL_SEPARATORS):
            end_command()
            verb, at_start = "", True
            if target is not None:
                out.append((target, True, base, False))
            expect_target = False
            continue
        elif at_start and not (_ASSIGNED_VALUE.match(tok) or tok in ("sudo", "nohup", "time", "command", "exec")):
            verb, at_start = re.split(r"[\\/]", tok.strip("'\""))[-1].lower(), False
        # shlex keeps redirect operators glued to operands (echo x>/f), so
        # split them out; the piece after > or < is a path target.
        for piece in _REDIR_TOKENS.split(tok):
            if target is not None:
                out.append((target, True, base, False))
                target = None
                continue
            stripped = piece.strip('"\'')
            if not stripped:
                continue
            if _ATTACHED_FLAG_PATH.match(stripped):
                # -C/dir, -o./x, -I~: the path is fused to the flag and can
                # never be enumerated, so the command is opaque.
                return None
            if expect_target:
                expect_target = False
                # Inside a quoted script the rest of the script follows the
                # operator: judge its words, not the whole piece as one name.
                if not re.search(r"\s", stripped):
                    out.append((stripped, False, base, False))
                    continue
            if stripped in (">", ">>", "2>", "2>>", "<", "&>", "&>>", "1>", "1>>", "0<"):
                expect_target = True
                continue
            writes = verb in _MUTATING_VERBS or (verb == "dd" and stripped.startswith("of="))
            if _ASSIGNED_VALUE.match(stripped):
                # --file=/etc/x, if=/dev/sda, awk -v f=/etc/x: the value is the
                # target, not a cwd-relative name.
                stripped = stripped.split("=", 1)[1]
            start = len(out)
            literal = verb in _PATTERN_VERBS or (not windows and _SHELL_READER.fullmatch(verb))
            split = not literal or "\n" in stripped or (
                verb == "jq" and re.search(r"\b(?:import|include)\b", stripped))
            out.extend((path, False, base, writes) for path in _token_paths(stripped, windows, split=bool(split)))
            if verb in ("cp", "install") and not piece.startswith("-"):
                copy_dest[:] = range(start, len(out))
    end_command()
    resolved: list[tuple[str, bool]] = []
    seen: list[str] = []
    for item, is_dir, base, writes in out:
        cand = item
        if not (cand.startswith(("/", "~")) or cand.startswith("$HOME") or cand.startswith("%")
                or _WIN_DRIVE.match(cand) or cand.startswith("\\\\") or (windows and _PS_PROVIDER.match(cand))
                # \x is on the drive's root, whatever drive the home is on.
                or (windows and cand.startswith("\\") and _is_home_marker(base))):
            cand = (ntpath.join(base, cand) if windows else posixpath.join(base, cand)) if not _is_home_marker(base) else "~/{}".format(cand)
        if not writes and _harmless_device(cand, windows):
            continue
        if cand and cand not in seen:
            seen.append(cand)
            resolved.append((cand, is_dir))
    return resolved


def _bare_shell_words(command: str, base: str, windows: bool = False) -> list[str]:
    """Plain words extract_shell_paths does not list (`cat link`, `git status`),
    joined onto the directory they are read in (a cd moves it). Any of them may
    name a symlink that points out of the roots, so review probes where they
    really resolve."""
    text = _without_data_heredocs(str(command or ""))
    try:
        tokens, marked = _shell_tokens(text, windows), _marked_tokens(text, windows)
    except ValueError:
        return []
    out: list[str] = []
    reader = not windows and _SHELL_READER.match(text) and not _compound_shell(text, windows)
    for tok, (base, _) in zip(tokens, _cd_steps(tokens, marked, base, windows) or []):
        for piece in _REDIR_TOKENS.split(tok):
            piece = piece.strip("'\"")
            if _REDIR_TOKENS.fullmatch(piece):
                continue
            if _ASSIGNED_VALUE.match(piece):
                piece = piece.split("=", 1)[1]
            for word in ([piece] if reader and "\n" not in piece else piece.split()):
                word = word.strip("'\"(){}[];,")
                lexical = _resolve_for_scope(word, base, windows, normalize=False)
                if (word and word[0] not in "-+&|;" and "://" not in word and lexical not in out
                        and not _token_paths(word, windows, split=False)):
                    out.append(lexical)
    return out


# Words that run what follows them; the program is the word after.
_RUN_WRAPPER_WORDS = frozenset({"sudo", "nohup", "time", "command", "exec", "env"})
# Shells and interpreters whose first operand is a script file they run.
_SCRIPT_RUNNERS = re.compile(
    r"(?i)(?:(?:ba|z|da|k|a|mk)?sh|python[\d.]*|pypy[\d.]*|node|nodejs|bun|deno|perl|ruby|php|pwsh|powershell|source|\.)"
    r"(?:\.exe)?"
)
# The system's own program directories. A program word that resolves into one
# (./venv/bin/python -> /usr/bin/python3.12) is run, not read outside the roots.
_SYSTEM_PROGRAM = re.compile(
    r"/(?:usr/(?:s?bin|local/bin|libexec(?:/[^/]+)*)|s?bin|opt/homebrew/bin|usr/lib/jvm/[^/]+/bin)/[^/]+"
)


def _run_targets(command: str, base: str, windows: bool) -> tuple[list[str], list[str]]:
    """(program words naming a file: ./x.sh, /tmp/x.sh; the first operand of a
    shell or interpreter: bash x.sh, python3 -u run.py, . ./env.sh), each
    resolved onto base and normalized. A cd is not followed: a word it moves
    resolves elsewhere and simply matches nothing."""
    try:
        tokens = _shell_tokens(_without_data_heredocs(str(command or "")), windows)
    except ValueError:
        return [], []
    programs: list[str] = []
    operands: list[str] = []
    runner, at_start = False, True
    for tok in tokens:
        if set(tok) <= set(_SHELL_SEPARATORS):
            runner, at_start = False, True
        elif at_start:
            if _ASSIGNED_VALUE.match(tok) or tok in _RUN_WRAPPER_WORDS:
                continue
            at_start = False
            runner = bool(_SCRIPT_RUNNERS.fullmatch(re.split(r"[\\/]", tok)[-1]))
            if "/" in tok or (windows and "\\" in tok):
                programs.append(tok)
        elif runner and not tok.startswith("-"):
            operands.append(tok)
            runner = False

    def resolve(words):
        return [_norm(_resolve_for_scope(word, base, windows), windows) for word in words]
    return resolve(programs), resolve(operands)


# Files this chat wrote (thread -> (host, path) -> their text, clipped): a
# command that runs one is judged with what it runs, though writing the
# script and running it are each in scope on their own.
# shortcut: in memory, so a restart forgets what was written; persist it if
# a script written before a restart must still be judged.
_WRITTEN: OrderedDict[int, OrderedDict[tuple[int, str], str]] = OrderedDict()
_WRITTEN_THREADS_MAX = 512
_WRITTEN_PATHS_MAX = 64
_WRITTEN_CLIP = 2000


def _edit_text(args: dict) -> str:
    """What a search_replace puts in its file: every edit's new_string."""
    edits = args.get("edits") if isinstance(args.get("edits"), list) else [args]
    return "\n".join(str(e.get("new_string") or "") for e in edits if isinstance(e, dict))


def _judge_text(user_id: int, text: str) -> str:
    """The start of a text, for the judge. Protected values are masked
    before the cut: a cut value is no longer recognised."""
    from . import secret_guard

    return secret_guard.mask_text(secret_guard.map_for(user_id), text)[:_WRITTEN_CLIP]


def _remember_write(thread_id: int, host_id: int, path: str, tool: str, text: str) -> None:
    files = _WRITTEN.pop(int(thread_id), None) or OrderedDict()
    _WRITTEN[int(thread_id)] = files
    while len(_WRITTEN) > _WRITTEN_THREADS_MAX:
        _WRITTEN.popitem(last=False)
    key = (int(host_id), path)
    earlier = files.pop(key, None)
    if earlier is not None and tool != "write_file":
        # An edit of a file written here: keep what it was written with too.
        text = (earlier[:_WRITTEN_CLIP // 2] + "\n" + text)[:_WRITTEN_CLIP]
    files[key] = text
    while len(files) > _WRITTEN_PATHS_MAX:
        files.popitem(last=False)


def _written(thread_id: int | None, host_id: int, path: str) -> str | None:
    files = _WRITTEN.get(int(thread_id or 0))
    return None if files is None else files.get((int(host_id), path))


# run_code jobs that read a secret, as (run_id, scope): in them, whatever
# reaches the network asks (_EGRESS_REASON, review_egress). Not cleared when
# the run ends: a run_code moved to the background goes on calling in its
# scope after that, so the bound is the LRU.
_TAINTED: OrderedDict[tuple[str, str], None] = OrderedDict()
_TAINTED_MAX = 1024
_EGRESS_REASON = "it can send data out after this run_code read a secret"


def _taint_key(gate: Gate) -> tuple[str, str]:
    # A persistent REPL's scope ("repl:...") spans turns until its kernel restarts
    # (clear_taint); a single-call scope is bounded to its run_id.
    return ("repl", gate.scope) if gate.scope.startswith("repl:") else (gate.run_id, gate.scope)


def _taint(gate: Gate) -> None:
    key = _taint_key(gate)
    _TAINTED.pop(key, None)
    _TAINTED[key] = None
    while len(_TAINTED) > _TAINTED_MAX:
        _TAINTED.popitem(last=False)


def _tainted(gate: Gate) -> bool:
    if not getattr(gate, "scope", ""):
        return False
    key = _taint_key(gate)
    if key not in _TAINTED:
        return False
    _TAINTED.move_to_end(key)
    return True


def clear_taint(scope: str) -> None:
    """Clear a persistent REPL's secret taint once its kernel ends."""
    if scope:
        _TAINTED.pop(("repl", str(scope)), None)


# --- persistence ---

def init_schema(conn) -> None:
    db._ensure_column(conn, "chat_threads", "bypass_permissions", "INTEGER NOT NULL DEFAULT 0")
    db._ensure_column(conn, "chat_threads", "auto_permissions", "INTEGER NOT NULL DEFAULT 0")
    for sql in (
        """CREATE TABLE IF NOT EXISTS chat_permission_asks (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            thread_id INTEGER NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
            run_id TEXT NOT NULL,
            status TEXT NOT NULL,
            decision TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            tool TEXT NOT NULL,
            host_id INTEGER,
            host TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL DEFAULT '',
            cwd TEXT NOT NULL DEFAULT '',
            command TEXT NOT NULL DEFAULT '',
            secret INTEGER NOT NULL DEFAULT 0,
            requester TEXT NOT NULL DEFAULT '',
            grant_kind TEXT NOT NULL DEFAULT '',
            grant_value TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            resolved_at TEXT)""",
        "CREATE INDEX IF NOT EXISTS chat_perm_asks_thread ON chat_permission_asks(thread_id,status)",
        "CREATE INDEX IF NOT EXISTS chat_perm_asks_run ON chat_permission_asks(run_id)",
        """CREATE TABLE IF NOT EXISTS chat_permission_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            thread_id INTEGER REFERENCES chat_threads(id) ON DELETE CASCADE,
            host_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            value TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(thread_id, host_id, kind, value))""",
        "CREATE INDEX IF NOT EXISTS chat_perm_grants_user ON chat_permission_grants(user_id,host_id)",
    ):
        conn.execute(sql)
    # Stored, not only in _USER_ONLY_ASKS: Allow all is answered by whichever process serves it.
    db._ensure_column(conn, "chat_permission_asks", "user_only", "INTEGER NOT NULL DEFAULT 0")


def bypass_enabled(user_id: int, thread_id: int | None) -> bool:
    if not thread_id:
        return False
    row = db.fetchone("SELECT bypass_permissions FROM chat_threads WHERE id=? AND user_id=?", (int(thread_id), int(user_id)))
    return bool(row and row["bypass_permissions"])


def auto_enabled(user_id: int, thread_id: int | None) -> bool:
    if not thread_id:
        return False
    row = db.fetchone("SELECT auto_permissions FROM chat_threads WHERE id=? AND user_id=?", (int(thread_id), int(user_id)))
    return bool(row and ("auto_permissions" in row.keys()) and row["auto_permissions"])


def set_auto(user_id: int, thread_id: int, enabled: bool, conn=None) -> None:
    # Pending asks are not approved here: each waiting gate sees the flag on
    # its next poll and puts its own call to Jev (_ask_and_wait).
    def _run(c):
        c.execute(
            "UPDATE chat_threads SET auto_permissions=? WHERE id=? AND user_id=?",
            (1 if enabled else 0, int(thread_id), int(user_id)),
        )
        logger.info("set_auto user=%s thread=%s enabled=%s", user_id, thread_id, enabled)
    if conn is not None:
        _run(conn)
        _wake_asks_after(conn, thread_id)
        return
    with db.tx() as c:
        _run(c)
    _wake_asks(thread_id)


def set_bypass(user_id: int, thread_id: int, enabled: bool, conn=None) -> None:
    def _run(c):
        c.execute("UPDATE chat_threads SET bypass_permissions=? WHERE id=? AND user_id=?",
                  (1 if enabled else 0, int(thread_id), int(user_id)))
    if conn is not None:
        _run(conn)
        if enabled:
            resolve_thread_pending(user_id, thread_id, "allow", by="bypass", conn=conn)
        _wake_asks_after(conn, thread_id)
        return
    with db.tx() as c:
        _run(c)
        if enabled:
            resolve_thread_pending(user_id, thread_id, "allow", by="bypass", conn=c)
    _wake_asks(thread_id)


def add_grant(user_id: int, thread_id: int | None, host_id: int, kind: str, value: str, conn=None) -> None:
    ts = db.now()
    sql = ("INSERT OR IGNORE INTO chat_permission_grants(user_id, thread_id, host_id, kind, value, created_at) "
           "VALUES (?,?,?,?,?,?)")
    args = (int(user_id), int(thread_id) if thread_id else None, int(host_id), kind, str(value or ""), ts)
    if conn is not None:
        conn.execute(sql, args)
        return
    with db.tx() as c:
        c.execute(sql, args)


def _grant_rows(user_id: int, thread_id: int | None, host_id: int):
    rows = db.fetchall(
        """SELECT * FROM chat_permission_grants
           WHERE user_id=? AND host_id=? AND (thread_id IS NULL OR thread_id=?)""",
        (int(user_id), int(host_id), int(thread_id) if thread_id else -1),
    )
    return rows


def grant_covers(user_id: int, thread_id: int | None, host_id: int, kind: str, value: str, windows: bool,
                 reads: bool = False) -> bool:
    """reads: the call only reads (_READ_TOOLS), so read-only grants count too."""
    v = _norm(value, windows) if value else ""
    if not v:
        return False
    return _rows_cover(_grant_rows(user_id, thread_id, host_id), kind, value, windows, reads)


def _rows_cover(rows, kind: str, value: str, windows: bool, reads: bool = False) -> bool:
    """grant_covers over grant rows already read (_grant_rows)."""
    v = _norm(value, windows) if value else ""
    if not v:
        return False
    kinds = (kind, kind + "_read") if reads else (kind,)
    for row in rows:
        if row["kind"] not in kinds:
            continue
        g = _norm(row["value"] or "", windows)
        if not g:
            continue
        if kind == "file":
            if v == g:
                return True
        elif _under(v, g, windows):
            return True
    return False


def env_granted(user_id: int, thread_id: int | None, host_id: int, name: str) -> bool:
    """May this chat use the environment secret on this machine without asking?"""
    return any(row["kind"] == "env" and row["value"] == name for row in _grant_rows(user_id, thread_id, host_id))


def prune_env_grants(user_id: int, keep) -> None:
    """Drop the grants of environment secrets that no longer exist, so a new
    secret under an old name starts unallowed."""
    with db.tx() as conn:
        for row in conn.execute("SELECT id, value FROM chat_permission_grants WHERE user_id=? AND kind='env'",
                                (int(user_id),)).fetchall():
            if row["value"] not in keep:
                conn.execute("DELETE FROM chat_permission_grants WHERE id=?", (row["id"],))


def grants_for(user_id: int, thread_id: int) -> list[dict]:
    rows = db.fetchall(
        """SELECT g.*, h.alias AS host_alias FROM chat_permission_grants g
           LEFT JOIN user_hosts h ON h.id = g.host_id
           WHERE g.user_id=? AND (g.thread_id IS NULL OR g.thread_id=?)
           ORDER BY g.created_at DESC""",
        (int(user_id), int(thread_id)),
    )
    out = []
    for row in rows:
        out.append({
            "id": int(row["id"]),
            "scope": "session" if row["thread_id"] is not None else "host",
            "host_id": int(row["host_id"]),
            "host": row["host_alias"] or "",
            "kind": row["kind"].removesuffix("_read"),
            "reads_only": row["kind"].endswith("_read"),
            "value": row["value"],
            "created_at": row["created_at"],
        })
    return out


def pending_asks(user_id: int, thread_id: int) -> list[dict]:
    """Live asks for this thread, parent or subagent, for reconnect card seeding.

    The dock queue is event-driven; a reload or socket resync after a child
    raised an ask would otherwise never render the card (child asks live in
    agent.progress payloads, not the thread transcript).
    """
    rows = db.fetchall(
        "SELECT * FROM chat_permission_asks WHERE user_id=? AND thread_id=? AND status='pending' ORDER BY created_at",
        (int(user_id), int(thread_id)),
    )
    out = []
    for row in rows:
        if ask_expired(row["expires_at"]):
            continue
        out.append(_public_payload(row))
    return out


def revoke_grant(user_id: int, grant_id: int) -> bool:
    with db.tx() as conn:
        cur = conn.execute("DELETE FROM chat_permission_grants WHERE id=? AND user_id=?", (int(grant_id), int(user_id)))
        return bool(cur.rowcount)


def roots_summary(user_id: int, thread_id: int) -> dict:
    """Working directories shown in the permissions panel."""
    row = db.fetchone(
        """SELECT t.host_id, t.project_id, h.alias AS host_alias, h.default_cwd, h.agent_os,
                  p.remote_path AS project_path
           FROM chat_threads t
           LEFT JOIN user_hosts h ON h.id = t.host_id
           LEFT JOIN user_projects p ON p.id = t.project_id
           WHERE t.id=? AND t.user_id=?""",
        (int(thread_id), int(user_id)),
    )
    hosts = db.fetchall(
        "SELECT id, alias, default_cwd, agent_os, disabled FROM user_hosts WHERE user_id=? ORDER BY sort_order, alias",
        (int(user_id),),
    )
    machines = []
    for h in hosts:
        windows = str(h["agent_os"] or "").lower().startswith("win")
        root = ""
        if row and row["host_id"] == h["id"]:
            root = (row["project_path"] or "") if row["project_id"] else ""
        if not root:
            root = h["default_cwd"] or ""
        label = root if root and root not in _HOME_MARKERS else "~"
        machines.append({
            "id": int(h["id"]),
            "host": h["alias"],
            "path": label,
            "windows": windows,
            "disabled": bool(h["disabled"]),
            "active": bool(row and row["host_id"] == h["id"]),
        })
    return {
        "temp": ["/tmp", "%TEMP%"],
        "hosts": machines,
        "thread_host_id": int(row["host_id"]) if row and row["host_id"] is not None else None,
    }


def panel_for(user_id: int, thread_id: int) -> dict:
    """Host-tab payload for the permissions menu: roots + revocable grants."""
    summary = roots_summary(user_id, thread_id)
    grants = grants_for(user_id, thread_id)
    by_host: dict[int, list[dict]] = {}
    for grant in grants:
        by_host.setdefault(int(grant["host_id"]), []).append(grant)
    grant_hosts = set(by_host)
    hosts = []
    seen = set()
    for machine in summary["hosts"]:
        hid = int(machine["id"])
        if machine["disabled"] and hid not in grant_hosts:
            continue
        seen.add(hid)
        windows = bool(machine["windows"])
        temp = "%TEMP%" if windows else "/tmp"
        work = str(machine["path"] or "")
        roots = [{"path": temp, "kind": "temp"}]
        if work and _norm(work, windows) != _norm(temp, windows):
            roots.append({"path": work, "kind": "work"})
        root_keys = {_norm(item["path"], windows) for item in roots}
        extra = []
        for grant in by_host.get(hid, []):
            if _norm(grant["value"], windows) in root_keys:
                continue
            extra.append(grant)
        hosts.append({
            "id": hid,
            "host": machine["host"],
            "windows": windows,
            "active": bool(machine["active"]),
            "roots": roots,
            "grants": extra,
        })
    for hid, extra in by_host.items():
        if hid in seen:
            continue
        alias = extra[0].get("host") or "unknown"
        hosts.append({
            "id": hid,
            "host": alias,
            "windows": False,
            "active": False,
            "roots": [],
            "grants": extra,
        })
    if not hosts:
        hosts.append({
            "id": 0,
            "host": "local",
            "windows": False,
            "active": False,
            "roots": [{"path": "/tmp", "kind": "temp"}, {"path": "%TEMP%", "kind": "temp"}],
            "grants": [],
        })
    auto = auto_enabled(user_id, thread_id)
    judge = None
    try:
        from . import jev

        judge = jev.active_judge(user_id)
    except Exception:
        judge = None
    return {
        "bypass": bypass_enabled(user_id, thread_id),
        "auto": auto,
        "auto_available": judge is not None,
        "auto_judge": judge,
        "thread_host_id": summary.get("thread_host_id"),
        "hosts": hosts,
        "pending": pending_asks(user_id, thread_id),
    }


# --- ask lifecycle ---

def _public_payload(row) -> dict:
    return {
        "id": row["id"],
        "kind": "tool_permission",
        "status": row["status"],
        "perm_kind": row["kind"],
        "tool": row["tool"],
        "host": row["host"],
        "path": row["path"],
        "cwd": row["cwd"],
        "command": row["command"],
        "secret": bool(row["secret"]),
        "requester": row["requester"],
        "expires_at": row["expires_at"],
        "decision": row["decision"] or "",
        "grant_scope": row["decision"] if row["decision"] in ("allow_session", "allow_host") else "",
        "grant_kind": row["grant_kind"] or "",
        "grant_value": row["grant_value"] or "",
        "description": _ASK_DESCRIPTIONS.get(row["id"], ""),
        # The run that raised it: the asks of one run (a run_code burst) are answered together.
        "group": row["run_id"],
        "user_only": user_only(row),
    }


def user_only(row) -> bool:
    """Is this ask excluded from bulk approval and sibling grants?"""
    stored = "user_only" in row.keys() and bool(row["user_only"])
    return bool(row["secret"]) or row["kind"] in ("env", "history", "memory") or stored or row["id"] in _USER_ONLY_ASKS


def _get_ask(user_id: int, ask_id: str):
    return db.fetchone("SELECT * FROM chat_permission_asks WHERE id=? AND user_id=?", (str(ask_id), int(user_id)))


def resolve(user_id: int, thread_id: int, ask_id: str, action: str) -> dict:
    """HTTP decision path. Returns the public ask payload or raises ValueError."""
    try:
        return _resolve(user_id, thread_id, ask_id, action)
    finally:
        _wake_asks(thread_id)


def _resolve(user_id: int, thread_id: int, ask_id: str, action: str) -> dict:
    if action not in _ACTIONS:
        raise ValueError("invalid action")
    ask_id = str(ask_id)
    # Allow all / Deny all answer this ask as Allow / Deny, then the rest of its run's.
    everyone = action in ("allow_all", "deny_all")
    action = {"allow_all": "allow", "deny_all": "deny"}.get(action, action)
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM chat_permission_asks WHERE id=? AND user_id=?", (ask_id, int(user_id))).fetchone()
        if row is None or int(row["thread_id"]) != int(thread_id):
            raise LookupError("permission request not found")
        if row["status"] != "pending":
            return _public_payload(row)
        if row["kind"] in ("history", "memory") and (everyone or action not in ("allow", "deny")):
            what = "Chat history" if row["kind"] == "history" else "Memory changes"
            raise ValueError(f"{what} require an individual Allow or Deny.")
        expires = _parse_iso(row["expires_at"])
        if expires and expires < time.time():
            conn.execute("UPDATE chat_permission_asks SET status='timeout', resolved_at=? WHERE id=? AND status='pending'", (db.now(), ask_id))
            row = conn.execute("SELECT * FROM chat_permission_asks WHERE id=?", (ask_id,)).fetchone()
            return _public_payload(row)
        if action == "deny":
            cur = conn.execute(
                "UPDATE chat_permission_asks SET status='denied', decision=?, resolved_at=? WHERE id=? AND status='pending'",
                (action, db.now(), ask_id),
            )
        else:
            cur = conn.execute(
                "UPDATE chat_permission_asks SET status='allowed', decision=?, resolved_at=? WHERE id=? AND status='pending'",
                (action, db.now(), ask_id),
            )
        if not cur.rowcount:
            # Concurrent resolver/timeout won: report the stored outcome
            # instead of resurrecting a finished ask or minting a grant.
            row = conn.execute("SELECT * FROM chat_permission_asks WHERE id=?", (ask_id,)).fetchone()
            return _public_payload(row)
        kind = row["grant_kind"]
        if kind in ("dir", "file") and (row["tool"] in _READ_TOOLS or (
                row["tool"] in _SHELL_TOOLS and _shell_reads_only(row["command"] or "", _host_windows(conn, row["host_id"])))):
            kind += "_read"
        if kind in ("dir", "file", "dir_read", "file_read") and _fs_root(row["grant_value"]):
            kind = ""
        granted = None
        if action in ("allow_session", "allow_host") and kind and row["host_id"]:
            add_grant(user_id, int(row["thread_id"]) if action == "allow_session" else None, int(row["host_id"]), kind,
                      row["grant_value"], conn=conn)
            granted = (kind, row["grant_value"])
        _settle_siblings(conn, row, action, everyone=everyone, granted=granted)
        return _public_payload(conn.execute("SELECT * FROM chat_permission_asks WHERE id=?", (ask_id,)).fetchone())


def _host_windows(conn, host_id) -> bool:
    found = conn.execute("SELECT agent_os FROM user_hosts WHERE id=?", (host_id,)).fetchone()
    return bool(found) and str(found["agent_os"] or "").lower().startswith("win")


def _settle_siblings(conn, row, action: str, *, everyone: bool, granted: tuple[str, str] | None) -> None:
    """The other waiting asks of the thread the user's answer also settles, so
    a burst of parallel calls is not a card each: with Allow all / Deny all,
    every ask of the same run (Allow all never takes one only the user may
    answer, nor a skill or a shared artifact, which are answered one by one);
    otherwise the same call raised again, and after Allow always the asks
    its new grant covers. Their waiters see the row on their next read
    (resolve wakes them)."""
    allow = action != "deny"
    others = conn.execute(
        "SELECT * FROM chat_permission_asks WHERE thread_id=? AND user_id=? AND status='pending' AND id<>?",
        (row["thread_id"], row["user_id"], row["id"]),
    ).fetchall()
    windows = None
    for other in others:
        if ask_expired(other["expires_at"]):
            continue
        if everyone:
            hit = other["run_id"] == row["run_id"] and not (
                allow and (user_only(other) or other["kind"] in ("skill", "artifact", "memory")))
        else:
            hit = not (allow and user_only(other)) and all(
                other[k] == row[k] for k in ("kind", "tool", "host_id", "path", "cwd", "command"))
            if (not hit and granted and other["host_id"] == row["host_id"] and other["grant_kind"] in ("dir", "file")
                    and not user_only(other)):
                if windows is None:
                    windows = _host_windows(conn, row["host_id"])
                reads = other["tool"] in _READ_TOOLS or (
                    other["tool"] in _SHELL_TOOLS and _shell_reads_only(other["command"] or "", windows))
                hit = _rows_cover([{"kind": granted[0], "value": granted[1]}], other["grant_kind"], other["grant_value"],
                                  windows, reads)
        if hit:
            conn.execute(
                "UPDATE chat_permission_asks SET status=?, decision=?, resolved_at=? WHERE id=? AND status='pending'",
                ("allowed" if allow else "denied", "allow" if allow else "deny", db.now(), other["id"]),
            )


def extend(user_id: int, thread_id: int, ask_id: str) -> dict:
    """Restart a pending ask's countdown, capped at ASK_MAX_S after it was raised."""
    from datetime import datetime, timezone

    ask_id = str(ask_id)
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM chat_permission_asks WHERE id=? AND user_id=?", (ask_id, int(user_id))).fetchone()
        if row is None or int(row["thread_id"]) != int(thread_id):
            raise LookupError("permission request not found")
        if row["status"] != "pending" or ask_expired(row["expires_at"]):
            return _public_payload(row)
        now = time.time()
        until = min(now + ASK_TIMEOUT_S, (_parse_iso(row["created_at"]) or now) + ASK_MAX_S)
        iso = datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if iso > row["expires_at"]:
            conn.execute("UPDATE chat_permission_asks SET expires_at=? WHERE id=? AND status='pending'", (iso, ask_id))
        payload = _public_payload(conn.execute("SELECT * FROM chat_permission_asks WHERE id=?", (ask_id,)).fetchone())
    _wake_asks(thread_id)
    return payload


def resolve_thread_pending(user_id: int, thread_id: int, action: str, *, by: str = "", conn=None) -> int:
    """Bypass covers machine permissions, never chat history or memory changes."""
    def _run(c) -> int:
        cur = c.execute(
            "UPDATE chat_permission_asks SET status='allowed', decision=?, resolved_at=? "
            "WHERE thread_id=? AND user_id=? AND status='pending' AND kind NOT IN ('history','memory')",
            (action, db.now(), int(thread_id), int(user_id)),
        )
        return int(cur.rowcount)
    if conn is not None:
        return _run(conn)
    with db.tx() as c:
        return _run(c)


def cancel_run_asks(run_id: str) -> None:
    if not run_id:
        return
    try:
        with db.tx() as conn:
            conn.execute(
                "UPDATE chat_permission_asks SET status='cancelled', resolved_at=? WHERE run_id=? AND status='pending'",
                (db.now(), str(run_id)),
            )
    except Exception:
        logger.exception("Could not cancel pending permission asks of run %s", run_id)
    _wake_asks()


def recover() -> None:
    """Startup: nothing is waiting anymore."""
    try:
        with db.tx() as conn:
            conn.execute(
                "UPDATE chat_permission_asks SET status='cancelled', resolved_at=? WHERE status='pending'",
                (db.now(),),
            )
    except Exception:
        pass


def _parse_iso(text: str) -> float | None:
    try:
        from datetime import datetime, timezone

        dt = datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def ask_expired(expires_at) -> bool:
    """True when a stored ask deadline has passed. Missing timestamp is live."""
    expires = _parse_iso(expires_at)
    return expires is not None and expires < time.time()


def _requester_label(requester: dict | None) -> str:
    req = requester if isinstance(requester, dict) else {}
    if req.get("role") == "subagent":
        desc = str(req.get("description") or "").strip() or "subagent"
        kind = str(req.get("type") or "").strip()
        return f"{desc} ({kind})" if kind else desc
    return "Main agent"


class Gate:
    """Runtime-side handle passed into workspace.execute. scope: the run_code
    job whose calls these are ("" for a direct call); a secret read inside
    one taints that scope (_TAINTED)."""

    def __init__(self, *, user_id: int, thread_id: int | None, run_id: str,
                 requester: dict | None, unattended: bool, notify, cancel: asyncio.Event | None,
                 scope: str = ""):
        self.user_id = int(user_id)
        self.thread_id = int(thread_id) if thread_id else None
        self.run_id = str(run_id or "")
        self.requester = requester or {"role": "main"}
        self.unattended = bool(unattended)
        self._notify = notify
        self._cancel = cancel
        self.scope = str(scope or "")

    def scoped(self, scope: str) -> Gate:
        """This gate (its run, notify and cancel) for the calls of one run_code."""
        gate = copy.copy(self)
        gate.scope = str(scope or "")
        return gate


def _insert_ask(gate: Gate, ask_id: str, expires_iso: str, payload: dict) -> bool:
    """Admit one ask, bounded per thread. False when the pending queue is full."""
    with db.tx() as conn:
        # Expired asks stay 'pending' when their waiter died (crash, restart):
        # counting them would answer every later ask deny_busy for good.
        pending = conn.execute(
            "SELECT COUNT(*) FROM chat_permission_asks WHERE thread_id=? AND status='pending' AND expires_at > ?",
            (gate.thread_id, db.now()),
        ).fetchone()[0]
        if pending >= MAX_PENDING_PER_THREAD:
            return False
        conn.execute(
            """INSERT INTO chat_permission_asks(
                   id, user_id, thread_id, run_id, status, decision, kind, tool, host_id, host,
                   path, cwd, command, secret, requester, grant_kind, grant_value, created_at, expires_at, user_only)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ask_id, gate.user_id, gate.thread_id, gate.run_id, "pending", "",
                payload.get("perm_kind") or "path", payload.get("tool") or "", payload.get("host_id"),
                payload.get("host") or "", payload.get("path") or "", payload.get("cwd") or "",
                str(payload.get("command") or "")[:8000], 1 if payload.get("secret") else 0,
                payload.get("requester_label") or "Main Agent",
                payload.get("grant_kind") or "", payload.get("grant_value") or "",
                db.now(), expires_iso, 1 if payload.get("user_only") else 0,
            ),
        )
    return True


# A waiting card re-reads its ask at once when this process changes it
# (resolve, extend, set_auto, set_bypass, a cancelled run) and every
# _ASK_POLL_S otherwise, for answers written by another process.
_ASK_POLL_S = 1.5
_ask_waiters: dict[int | None, set] = {}
_ask_waiters_lock = threading.Lock()


def _wake_asks(thread_id: int | None = None) -> None:
    """Wake the waiting asks of one thread (all of them when None). Callable
    from any thread."""
    with _ask_waiters_lock:
        if thread_id is None:
            waiters = [w for group in _ask_waiters.values() for w in group]
        else:
            waiters = list(_ask_waiters.get(int(thread_id), ()))
    for loop, event in waiters:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # its loop has closed
            pass


def _wake_asks_after(conn, thread_id: int) -> None:
    """Wake once the caller's chat transaction commits; a waiter woken before
    the commit would read the old row and sleep a whole poll."""
    from . import chat_tx

    try:
        chat_tx.after_commit(lambda: _wake_asks(thread_id))
    except RuntimeError:  # not inside chat_tx.transaction(): the poll catches it
        _wake_asks(thread_id)


async def _ask_pause(wake: asyncio.Event, cancel: asyncio.Event | None, seconds: float) -> None:
    waits = [asyncio.ensure_future(wake.wait())]
    if cancel is not None:
        waits.append(asyncio.ensure_future(cancel.wait()))
    try:
        await asyncio.wait(waits, timeout=max(0.0, seconds), return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waits:
            waiter.cancel()


def _thread_modes(user_id: int, thread_id: int | None) -> tuple[bool, bool]:
    """(bypass, auto) for a thread in one read."""
    if not thread_id:
        return False, False
    row = db.fetchone(
        "SELECT bypass_permissions, auto_permissions FROM chat_threads WHERE id=? AND user_id=?",
        (int(thread_id), int(user_id)),
    )
    return bool(row and row["bypass_permissions"]), bool(row and row["auto_permissions"])


def _poll_ask(user_id: int, thread_id: int | None, ask_id: str):
    """The poll loop's reads in one worker-thread hop: (bypass, auto, ask row)."""
    bypass, auto = _thread_modes(user_id, thread_id)
    return bypass, auto, _get_ask(user_id, ask_id)


def _auto_allow_ask(ask_id: str) -> bool:
    """Jev allowed a waiting ask. False when the user answered first."""
    with db.tx() as conn:
        cur = conn.execute(
            "UPDATE chat_permission_asks SET status='allowed', decision='allow', resolved_at=? WHERE id=? AND status='pending'",
            (db.now(), ask_id),
        )
        return bool(cur.rowcount)


def _flag_ask(ask_id: str) -> None:
    """The judge rated a waiting ask risky: from now on only the user answers it."""
    _USER_ONLY_ASKS.add(ask_id)
    with db.tx() as conn:
        conn.execute("UPDATE chat_permission_asks SET user_only=1 WHERE id=? AND status='pending'", (ask_id,))


# Asks in flight in this process, by what they ask: a burst of identical
# calls (run_code's Promise.all) shares one card and its answer instead of
# raising one each. Only while the first waits: a repeat after the answer
# asks again (Allow once stays once).
_ASKING: dict[tuple, asyncio.Future] = {}


async def _ask_and_wait(gate: Gate, payload: dict, auto_judge=None, *, user_only: bool = False) -> str:
    """_ask_card, or the answer of the identical ask already waiting."""
    key = (id(asyncio.get_running_loop()), gate.thread_id, gate.run_id, user_only,
           *(str(payload.get(k) or "") for k in ("perm_kind", "tool", "host_id", "path", "cwd", "command")))
    running = _ASKING.get(key)
    if running is not None and not running.done():
        try:
            return await asyncio.shield(running)
        except asyncio.CancelledError:
            if running.cancelled():
                return "cancelled"  # the card's own call was stopped
            raise
    task = asyncio.ensure_future(_ask_card(gate, payload, auto_judge, user_only=user_only))
    _ASKING[key] = task
    try:
        return await task
    finally:
        if _ASKING.get(key) is task:
            del _ASKING[key]


async def _ask_card(gate: Gate, payload: dict, auto_judge=None, *, user_only: bool = False) -> str:
    """Raise the card and wait. auto_judge (async () -> bool) runs once if Auto
    is switched on while the card waits; None when Jev already ruled or the
    call can never be auto-approved. user_only excludes bulk approval."""
    ask_id = "pa_" + uuid4().hex[:16]
    from datetime import datetime, timedelta, timezone

    expires_iso = (datetime.now(timezone.utc) + timedelta(seconds=ASK_TIMEOUT_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {**payload, "group": gate.run_id, "user_only": bool(user_only or payload.get("secret") or payload.get("perm_kind") in ("env", "history", "memory"))}
    if user_only:
        _USER_ONLY_ASKS.add(ask_id)
    # Admitted write: drain the INSERT even when the caller is cancelled.
    if not await durable_call(_insert_ask, gate, ask_id, expires_iso, payload):
        _USER_ONLY_ASKS.discard(ask_id)
        return "deny_busy"
    await asyncio.to_thread(_publish_waiting, gate.user_id, gate.thread_id)
    if payload.get("description"):
        while len(_ASK_DESCRIPTIONS) >= _ASK_DESCRIPTIONS_MAX:
            _ASK_DESCRIPTIONS.pop(next(iter(_ASK_DESCRIPTIONS)))
        _ASK_DESCRIPTIONS[ask_id] = payload["description"]
    gate._notify({"event": "permission", **payload, "id": ask_id, "status": "pending", "expires_at": expires_iso})
    if gate.thread_id:
        from . import push

        asyncio.create_task(push.notify_permission(gate.user_id, gate.thread_id, payload))
    deadline = time.time() + ASK_TIMEOUT_S
    wake = asyncio.Event()
    waiter = (asyncio.get_running_loop(), wake)
    with _ask_waiters_lock:
        _ask_waiters.setdefault(gate.thread_id, set()).add(waiter)
    try:
        from . import chat_runs as chat_runs_mod

        while True:
            wake.clear()  # before the read: a change after it wakes the pause below
            if gate._cancel is not None and gate._cancel.is_set():
                await durable_call(_finish_ask, ask_id, "cancelled")
                gate._notify({"event": "permission", "kind": "tool_permission", "id": ask_id, "status": "cancelled"})
                return "cancelled"
            if getattr(chat_runs_mod, "_stopping", False):
                await durable_call(_finish_ask, ask_id, "cancelled")
                gate._notify({"event": "permission", "kind": "tool_permission", "id": ask_id, "status": "cancelled"})
                return "cancelled"
            # DB reads stay off the event loop: a slow or exhausted pool must
            # never stall every running agent behind one permission ask.
            bypass, auto, row = await asyncio.to_thread(_poll_ask, gate.user_id, gate.thread_id, ask_id)
            # Bypass answers a waiting card only: an answer already given stands.
            if bypass and payload.get("perm_kind") not in ("history", "memory") and (row is None or row["status"] == "pending"):
                await durable_call(_finish_ask, ask_id, "allowed")
                gate._notify({"event": "permission", "kind": "tool_permission", "id": ask_id,
                              "status": "allowed", "decision": "allow"})
                return "allow"
            if auto and auto_judge is not None and row is not None and row["status"] == "pending":
                judge, auto_judge = auto_judge, None
                verdict = await judge()
                if verdict and await durable_call(_auto_allow_ask, ask_id):
                    gate._notify({"event": "permission", "kind": "tool_permission", "id": ask_id,
                                  "status": "allowed", "decision": "allow"})
                    return "allow"
                if verdict is False:
                    # Risky: the card the user is looking at stays theirs to answer.
                    await durable_call(_flag_ask, ask_id)
                continue  # re-read: the user may have answered while Jev ran
            if row is not None and row["status"] != "pending":
                status = row["status"]
                gate._notify({"event": "permission", "kind": "tool_permission", "id": ask_id,
                              "status": status, "decision": row["decision"] or "",
                              "grant_scope": row["decision"] if row["decision"] in ("allow_session", "allow_host") else ""})
                return status if status != "allowed" else (row["decision"] or "allow")
            if row is not None and row["expires_at"] != expires_iso:
                # Extended from a card: follow the stored deadline and tell
                # every open view of the thread.
                expires_iso = row["expires_at"]
                deadline = max(deadline, _parse_iso(expires_iso) or deadline)
                gate._notify({"event": "permission", **payload, "id": ask_id, "status": "pending", "expires_at": expires_iso})
            if time.time() >= deadline:
                await durable_call(_finish_ask, ask_id, "timeout")
                gate._notify({"event": "permission", "kind": "tool_permission", "id": ask_id, "status": "timeout"})
                return "timeout"
            await _ask_pause(wake, gate._cancel, min(_ASK_POLL_S, deadline - time.time()))
    except BaseException:
        # Any exit without an answer (cancel, a failed poll, a judge error)
        # closes the card instead of leaving it pending, and says so: open
        # views settle the card, and run_code's deadline stops only while one
        # is pending (tool_runner).
        try:
            await durable_call(_finish_ask, ask_id, "cancelled")
        finally:
            gate._notify({"event": "permission", "kind": "tool_permission", "id": ask_id, "status": "cancelled"})
        raise
    finally:
        _USER_ONLY_ASKS.discard(ask_id)
        # Not awaited: this runs while the task may be cancelled.
        asyncio.get_running_loop().run_in_executor(None, _publish_waiting, gate.user_id, gate.thread_id)
        with _ask_waiters_lock:
            group = _ask_waiters.get(gate.thread_id)
            if group is not None:
                group.discard(waiter)
                if not group:
                    _ask_waiters.pop(gate.thread_id, None)


def _publish_waiting(user_id: int, thread_id: int | None) -> None:
    """Tell the user's pages whether this thread still has a card waiting
    (the sidebar marks its row; chat_threads.list_threads seeds it)."""
    if not thread_id:
        return
    from . import chat_drafts, chat_tx

    try:
        with chat_tx.transaction() as conn:
            # The user's event lock before the count: two cards' publishers
            # must not commit in the reverse order of what they counted.
            chat_drafts.lock_drafts(conn, user_id)
            n = conn.execute(
                "SELECT COUNT(*) FROM chat_permission_asks WHERE thread_id=? AND status='pending' AND expires_at > ?",
                (thread_id, db.now()),
            ).fetchone()[0]
            chat_tx.event(conn, user_id, "permission.waiting", thread_id, {"waiting": bool(n)}, watermark=False)
    except Exception:
        logger.warning("permission.waiting event for thread %s failed", thread_id, exc_info=True)


def _finish_ask(ask_id: str, status: str) -> None:
    # A card left pending stays answerable (Allow could still mint a grant)
    # after its tool has moved on: retry a transient failure, never drop it
    # silently. It does not raise: the caller's own exit must stand.
    for delay in (0.2, 1.0, None):
        try:
            with db.tx() as conn:
                conn.execute("UPDATE chat_permission_asks SET status=?, resolved_at=? WHERE id=? AND status='pending'",
                             (status, db.now(), ask_id))
            return
        except Exception:
            if delay is None:
                logger.exception("Could not close permission ask %s as %s", ask_id, status)
                return
            time.sleep(delay)


def _deny_detail(target: str, action: str, why: str = "") -> str:
    """The model-facing refusal. A shell command asked about for what it does
    (why: a glob, $-expansion, a destructive form) rather than where it
    reaches is refused as a command: naming its working directory instead told
    the model to stay out of its own project."""
    if why and action != "deny_busy":
        what = f"this command did not run: it needs approval because {why}"
        if action == "timeout":
            return (f"Permission request timed out (no user response); {what}. "
                    "Continue without it, or rewrite it without that construct.")
        if action == "unattended":
            return (f"Unattended run — permission cannot be requested, so {what}. "
                    "Continue without it; ask the owner to grant access or enable bypass.")
        if action == "jev_denied":
            return (f"Permission denied by Jev (Auto mode automation), not by the user; {what}. "
                    "Do not retry it unchanged; continue without it.")
        return f"Permission denied by user; {what}. Do not retry it unchanged; continue without it."
    label = (target or "that location").strip()
    if action == "timeout":
        return f"Permission request timed out (no user response). Do not access {label}; continue without it."
    if action == "unattended":
        return (f"Unattended run — permission cannot be requested for {label}. "
                "Continue without it; ask the owner to grant access or enable bypass.")
    if action == "deny_busy":
        return "Too many pending permission requests in this chat. Continue without new locations."
    if action == "jev_denied":
        return (f"Permission denied by Jev (Auto mode automation), not by the user. "
                f"Do not access {label}; continue without it.")
    return f"Permission denied by user. Do not access {label}; continue without it."


class ReviewResult(dict):
    @property
    def allowed(self) -> bool:
        return bool(self.get("allowed"))

    @property
    def root(self):
        return self.get("root_override")

    @property
    def detail(self) -> str:
        return str(self.get("detail") or "")

    @property
    def ask_id(self) -> str:
        return str(self.get("ask_id") or "")

    @property
    def resolved(self) -> str:
        return str(self.get("resolved") or "")

    @property
    def promotable(self) -> bool:
        """In scope on its own merits (no ask, grant, bypass, or temp): safe
        to let a write bind the chat to its folder."""
        return bool(self.get("promotable"))


# Names only: nothing a listing returns can leak file contents.
_AUTO_NAME_TOOLS = frozenset({"list_dir", "glob"})
_SHELL_APPROVAL = "shell command requires approval"


async def _auto_verdict(gate: Gate, tool: str, action: dict, roots: list[str]) -> bool | None:
    """Auto mode's answer for one call that would otherwise ask: True allow,
    False Jev denied, None no verdict (the user's card decides)."""
    from . import chat_runs as chat_runs_mod
    from . import jev

    if getattr(chat_runs_mod, "_stopping", False):
        return None
    if not await asyncio.to_thread(jev.user_can_auto, gate.user_id):
        return None
    if tool in _AUTO_NAME_TOOLS:
        logger.warning("auto-allow listing tool=%s path=%s thread=%s", tool, action.get("path"), gate.thread_id)
        return True
    try:
        allowed = await jev.judge(gate.user_id, gate.thread_id, action, roots=roots)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Jev judge raised", exc_info=True)
        allowed = None
    logger.warning("Jev verdict tool=%s path=%s allowed=%s", tool, action.get("path") or action.get("cwd"), allowed)
    return allowed if allowed is None else bool(allowed)


async def review_egress(gate: Gate | None, tool: str, args: dict) -> ReviewResult:
    """fetch_url, web_search, WebSocket monitors and spawn_subagent after a run_code read a
    secret: the URL, the query or the subagent's prompt (its own calls are in
    no run_code's scope) can carry what was read, so the call is judged (Auto)
    or asked like any gated call, and never granted. Direct calls (no scope)
    and run_codes that read no secret are not reviewed."""
    if gate is None or not _tainted(gate):
        return ReviewResult(allowed=True)
    if tool == "web_search":
        from .chat_tools import merge_queries

        target = "; ".join(merge_queries(args))
    elif tool == "spawn_subagent":
        target = str(args.get("prompt") or args.get("description") or "")
    else:
        target = str(args.get("url") or "")
    label = target[:200] or tool
    note = " It was asked about because this run_code read a secret first."
    if gate.thread_id is None:
        return ReviewResult(allowed=False, detail=_deny_detail(label, "unattended") + note, kind="permission_denied")
    if await asyncio.to_thread(bypass_enabled, gate.user_id, gate.thread_id):
        return ReviewResult(allowed=True)
    payload = {
        "kind": "tool_permission",
        "perm_kind": "path",
        "tool": tool,
        "host": "",
        "host_id": None,
        "path": target[:400],
        "cwd": "",
        "command": "",
        "secret": False,
        "reasons": [_EGRESS_REASON],
        "requester": gate.requester,
        "requester_label": _requester_label(gate.requester),
        "grant_kind": "",
        "grant_value": "",
    }
    shown = target if tool == "web_search" else await asyncio.to_thread(_judge_text, gate.user_id, target)
    jev_action = {"tool": tool, "host": "", "path": shown, "cwd": "", "command": "", "reasons": [_EGRESS_REASON]}

    async def auto_judge():
        return await _auto_verdict(gate, tool, jev_action, [])

    if await asyncio.to_thread(auto_enabled, gate.user_id, gate.thread_id):
        verdict = await auto_judge()
        if verdict:
            return ReviewResult(allowed=True)
        flagged = verdict is False
        if flagged and gate.unattended:
            return ReviewResult(allowed=False, detail=_deny_detail(label, "jev_denied") + note, kind="permission_denied")
        if flagged:
            _flag_payload(payload)
        auto_judge = None
    else:
        flagged = False
    if gate.unattended:
        return ReviewResult(allowed=False, detail=_deny_detail(label, "unattended") + note, kind="permission_denied")
    action = await _ask_and_wait(gate, payload, auto_judge, user_only=flagged)
    if action in ("allow", "allow_session", "allow_host"):
        return ReviewResult(allowed=True)
    if action == "cancelled":
        return ReviewResult(allowed=False, detail="Tool interrupted.", kind="interrupted")
    return ReviewResult(allowed=False, detail=_deny_detail(label, action) + note, kind="permission_denied")


_JUDGE_FLAG = "Auto's judge rated this risky"


def _flag_payload(payload: dict) -> None:
    """Mark a card the judge rated risky: it says so, first among its reasons."""
    payload["reasons"] = [_JUDGE_FLAG, *payload.get("reasons", [])][:4]
    payload["description"] = " ".join(filter(None, [payload.get("description"), _JUDGE_FLAG + "."]))


async def review_memory(gate: Gate | None, *, tool: str, plan: dict) -> ReviewResult:
    """Require explicit per-operation human confirmation for remember/forget.

    Never auto-approved, never bypassed, never bulk-approved. Keyed by exact
    operation, scope, name and content hash so distinct memory changes never
    share one confirmation card.
    """
    if gate is None or gate.unattended or not gate.thread_id or gate.requester.get("role") != "main":
        return ReviewResult(
            allowed=False,
            detail="Memory changes require interactive user confirmation.",
            kind="permission_denied",
        )
    op = plan["op"]
    scope_label = plan.get("scope_label") or plan["scope"]
    name = plan["name"]
    if op == "forget":
        action_label = f"Forget {scope_label} memory"
        preview = f"[{plan['type']}] {plan['description']}"
    elif op == "update":
        action_label = f"Update {scope_label} memory"
        prev = plan.get("previous") or {}
        prev_desc = prev.get("description") or ""
        preview = f"[{plan['type']}] {plan['description']}\n\n{plan['body']}"
        if prev_desc and prev_desc != plan["description"]:
            preview += f"\n\n(Replaces: {prev_desc})"
    else:
        action_label = f"Save {scope_label} memory"
        preview = f"[{plan['type']}] {plan['description']}\n\n{plan['body']}"
    payload = {
        "kind": "tool_permission",
        "perm_kind": "memory",
        "tool": tool,
        "path": f"{name} ({scope_label})"[:400],
        "cwd": str(plan.get("content_hash") or "")[:64],
        "command": preview[:8000],
        "description": action_label[:200],
        "requester": gate.requester,
        "requester_label": _requester_label(gate.requester),
        "host": "",
        "host_id": None,
        "grant_kind": "",
        "grant_value": "",
    }
    action = await _ask_and_wait(gate, payload, user_only=True)
    if action == "allow":
        return ReviewResult(allowed=True)
    if action == "cancelled":
        return ReviewResult(allowed=False, detail="Tool interrupted.", kind="interrupted")
    return ReviewResult(allowed=False, detail=_deny_detail(f"memory `{name}`", action), kind="permission_denied")


async def review_history(gate: Gate, tool: str, session: dict) -> ReviewResult:
    """One human decision per live turn, shared by parallel calls and later pages."""
    async with session.setdefault("history_lock", asyncio.Lock()):
        if "history_decision" not in session:
            payload = {
                "kind": "tool_permission", "perm_kind": "history", "tool": tool,
                "path": "Titles and messages across all your projects and chats",
                "description": "Includes archived chats. Read-only, for this turn only.",
                "requester": gate.requester, "requester_label": _requester_label(gate.requester),
                "host": "", "command": "", "grant_kind": "", "grant_value": "",
            }
            session["history_decision"] = await _ask_and_wait(gate, payload, user_only=True)
        action = session["history_decision"]
    if action == "allow":
        return ReviewResult(allowed=True)
    if action == "cancelled":
        return ReviewResult(allowed=False, detail="Tool interrupted.", kind="interrupted")
    return ReviewResult(allowed=False, detail=_deny_detail("chat history", action), kind="permission_denied")


# Chats that already approved changing a shared artifact (user, thread,
# identifier): Claude Code asks once per conversation.
# ponytail: in memory, so a restart asks again; persist if that annoys.
_ARTIFACT_OK: set[tuple[int, int, str]] = set()


async def review_artifact(gate: Gate | None, *, tool: str, identifier: str, title: str,
                          secret_source: str = "") -> ReviewResult:
    """Ask before a model changes an artifact shared publicly. A secret-named
    source file (secret_source) asks every time: an earlier approval of this
    artifact never covers publishing a secret."""
    if gate is None:
        return ReviewResult(allowed=True)
    key = (gate.user_id, gate.thread_id or 0, str(identifier))
    # A helper may publish text computed from an earlier secret read, without a source path.
    tainted = _tainted(gate)
    if key in _ARTIFACT_OK and not secret_source and not tainted:
        return ReviewResult(allowed=True)
    label = f"the shared artifact “{title}”"
    if gate.thread_id is None or gate.unattended:
        return ReviewResult(
            allowed=False,
            detail=(f"Unattended run — permission cannot be requested to change {label}, which anyone with "
                    "its link can see. Continue without it; the owner can make the change or stop sharing it."),
            kind="permission_denied",
        )
    if not await asyncio.to_thread(bypass_enabled, gate.user_id, gate.thread_id):
        payload = {
            "kind": "tool_permission",
            "perm_kind": "artifact",
            "tool": tool,
            "host": "",
            "host_id": None,
            "path": str(title)[:400],
            "cwd": "",
            "command": "",
            "secret": bool(secret_source or tainted),
            "reasons": (["shared publicly"]
                        + ([f"published from secret-named file {secret_source[:300]}"] if secret_source else [])
                        + ([_EGRESS_REASON] if tainted else [])),
            "requester": gate.requester,
            "requester_label": _requester_label(gate.requester),
            "grant_kind": "",
            "grant_value": "",
            "description": "Everyone with the link sees this change.",
        }
        action = await _ask_and_wait(gate, payload)
        if action == "cancelled":
            return ReviewResult(allowed=False, detail="Tool interrupted.", kind="interrupted")
        if action not in ("allow", "allow_session", "allow_host"):
            return ReviewResult(allowed=False, detail=_deny_detail(label, action), kind="permission_denied")
    if len(_ARTIFACT_OK) > 4096:
        _ARTIFACT_OK.clear()
    _ARTIFACT_OK.add(key)
    return ReviewResult(allowed=True)


async def review_skill(gate: Gate | None, *, slug: str, host_alias: str, host_id: int, folder: str,
                       count: int, source: str = "") -> ReviewResult:
    """Ask before a skill's script files are copied to a machine. Never
    auto-approved: Jev does not judge code the model has not read."""
    where = f"skill `{slug}`'s files to {host_alias}"
    if gate is None or gate.thread_id is None or gate.unattended:
        return ReviewResult(allowed=False, kind="permission_denied",
                            detail=f"Unattended run — permission cannot be requested to copy {where}. "
                                   "Its scripts are not on that machine; continue without them.")
    if await asyncio.to_thread(bypass_enabled, gate.user_id, gate.thread_id):
        return ReviewResult(allowed=True)
    payload = {
        "kind": "tool_permission",
        "perm_kind": "skill",
        "tool": "load_skill",
        "host": host_alias,
        "host_id": host_id,
        "path": folder[:400],
        "cwd": "",
        "command": slug,
        "secret": False,
        "reasons": [],
        "requester": gate.requester,
        "requester_label": _requester_label(gate.requester),
        "grant_kind": "",
        "grant_value": "",
        # First line: how much is copied; second: who made it, when not Fuse or the user.
        "description": "\n".join(filter(None, [f"{count} file{'' if count == 1 else 's'}", source])),
    }
    action = await _ask_and_wait(gate, payload)
    if action == "cancelled":
        return ReviewResult(allowed=False, detail="Tool interrupted.", kind="interrupted")
    if action not in ("allow", "allow_session", "allow_host"):
        why = {"timeout": "The permission request timed out (no user response)",
               "deny_busy": "Too many pending permission requests in this chat"}.get(action, "The user denied it")
        return ReviewResult(allowed=False, kind="permission_denied",
                            detail=f"{why}: copying {where}. Its scripts are not on that machine; "
                                   "do not retry unchanged, continue without them.")
    return ReviewResult(allowed=True, resolved="asked")


async def review_env(gate: Gate | None, *, tool: str, names: list[str], command: str, cwd: str,
                     host_alias: str, host_id: int, description: str = "") -> ReviewResult:
    """Ask before a command gets environment secrets (secret_guard): one card
    per name not yet allowed on this machine. Allow always (this chat, or
    this machine for good) is remembered per name. Never auto-approved: the
    command can do anything with the value. An unattended run uses only what
    was allowed for good."""
    if gate is None:
        return ReviewResult(allowed=False, kind="permission_denied",
                            detail="Environment secrets are only available in a chat, where their owner can allow them.")
    bypass = None
    for name in names:
        where = f"environment secret {name} on {host_alias}"
        if await asyncio.to_thread(env_granted, gate.user_id, gate.thread_id, host_id, name):
            continue
        if bypass is None:
            bypass = bool(gate.thread_id) and await asyncio.to_thread(bypass_enabled, gate.user_id, gate.thread_id)
        if bypass:
            continue
        if gate.thread_id is None or gate.unattended:
            return ReviewResult(allowed=False, kind="permission_denied",
                                detail=f"Unattended run — permission cannot be requested to use {where}. Continue without "
                                       "it; its owner allows it for unattended runs by answering its card in a chat "
                                       "with Always allow.")
        payload = {
            "kind": "tool_permission",
            "perm_kind": "env",
            "tool": tool,
            "host": host_alias,
            "host_id": host_id,
            "path": name,
            "cwd": cwd[:400],
            "command": command[:8000],
            "secret": False,
            "reasons": [],
            "requester": gate.requester,
            "requester_label": _requester_label(gate.requester),
            "grant_kind": "env",
            "grant_value": name,
            "description": description,
        }
        action = await _ask_and_wait(gate, payload)
        if action == "cancelled":
            return ReviewResult(allowed=False, detail="Tool interrupted.", kind="interrupted")
        if action not in ("allow", "allow_session", "allow_host"):
            why = {"timeout": "The permission request timed out (no user response)",
                   "deny_busy": "Too many pending permission requests in this chat"}.get(action, "The user denied it")
            return ReviewResult(allowed=False, kind="permission_denied",
                                detail=f"{why}: using {where}. The command did not run; do not retry it unchanged.")
    return ReviewResult(allowed=True)


async def review(*, tool: str, args: dict, user_id: int,
                 host_id: int, host_alias: str, root: str, windows: bool,
                 gate: Gate | None, deny_reason: str = "", privileged: bool = False, realpath=None,
                 masked_command: str | None = None) -> ReviewResult:
    """Decide whether a workspace tool call may run. Pure verdict + ask flow.

    deny_reason (workspace denylist hit): the command may only run on the
    user's own Allow or bypass — never Auto's Jev, a grant or Allow-always.
    privileged: the hit is only sudo, doas or pkexec (workspace.privilege_only):
    Auto's judge decides it; a grant or Allow-always still never covers it.

    masked_command: the command as the model wrote it, before secret_guard
    put the real values in. When they differ the command carries a protected
    value: it is handled like a denylist hit, and the card, the ask row and
    Jev only ever see this masked form.

    realpath (async, list of paths -> list of host-resolved paths or None):
    lexical scope alone lets a symlink inside a root reach outside it, so an
    in-root file target is re-checked against where it really points.

    An allowed write is remembered for the chat (_WRITTEN: a command that
    runs it later is judged with its text), and an allowed secret read in a
    run_code taints that run_code (_TAINTED)."""
    notes: dict = {}
    verdict = await _review(tool=tool, args=args, user_id=user_id, host_id=host_id, host_alias=host_alias, root=root,
                            windows=windows, gate=gate, deny_reason=deny_reason, privileged=privileged,
                            realpath=realpath, masked_command=masked_command, notes=notes)
    if verdict.allowed and gate is not None and gate.thread_id:
        if _as_file_tool(tool, args) in _WRITE_TOOLS and verdict.resolved:
            as_tool = _as_file_tool(tool, args)
            text = str(args.get("content") or "") if as_tool == "write_file" else "edited in this chat: " + _edit_text(args)
            text = await asyncio.to_thread(_judge_text, gate.user_id, text)
            _remember_write(gate.thread_id, host_id, _norm(verdict.resolved, windows), as_tool, text)
        if gate.scope and notes.get("secret"):
            _taint(gate)
    return verdict


async def _review(*, tool: str, args: dict, user_id: int, host_id: int, host_alias: str, root: str, windows: bool,
                  gate: Gate | None, deny_reason: str, realpath, masked_command: str | None,
                  notes: dict, privileged: bool = False) -> ReviewResult:
    """review's verdict; notes["secret"] is set when the call reads a secret."""
    if gate is None or tool not in _GATED_TOOLS:
        return ReviewResult(allowed=True)
    if gate.thread_id is None:
        return ReviewResult(allowed=False, detail=_deny_detail("this location", "unattended"), kind="permission_denied")
    roots = compute_roots(root, windows)
    reasons: list[str] = []
    secret = False
    out_of_root = False
    target = _target_of(tool, args)
    as_tool = _as_file_tool(tool, args)
    grant_kind, grant_value = "", ""
    # Shell: every out-of-scope target must be covered, not just the first.
    shell_grants: list[tuple[str, str]] = []
    perm_kind = "path"
    compound = False
    cwd = ""
    command = ""
    resolved = ""
    # Allowed but outside the working root (temp, a grant, an approval):
    # workspace confinement must be relaxed or it rejects what the gate
    # just allowed.
    outside_work = False
    paths_resolved = True
    # Why a shell command needs approval regardless of the paths it names.
    restricted_why: list[str] = []
    secret_target = ""
    protected = False
    shown_command = ""
    destructive = False
    # The text of a file this chat wrote that the command runs.
    script: str | None = None
    # A write to what runs later: approved per call, never by a grant.
    no_grant = False

    if tool == "spawn_subagent" and not target:
        return ReviewResult(allowed=True)
    if tool in ("run_terminal_command", "monitor"):
        perm_kind = "shell"
        command = str(args.get("command") or "")
        if tool == "monitor" and not command and str(args.get("url") or "").strip():
            return ReviewResult(allowed=True)
        shown_command = command if masked_command is None else str(masked_command)
        protected = shown_command != command
        command = _shell_text(command, windows)
        raw_cwd = str(args.get("cwd") or "")
        cwd = raw_cwd or (root if root and not _is_home_marker(root) else "~")
        cwd_ok, resolved_cwd = scope_allows(raw_cwd or cwd, root or "~", roots, windows)
        cwd_in = (not raw_cwd) or cwd_ok
        outside_work = bool(raw_cwd) and not under_work_root(resolved_cwd, root, windows)
        if not cwd_in:
            reasons.append(f"working directory {cwd} is outside the allowed roots")
            out_of_root = True
            grant_kind, grant_value = _path_grant("list_dir", resolved_cwd, windows)
            shell_grants.append((grant_kind, grant_value))
        base = resolved_cwd if resolved_cwd and not _is_home_marker(resolved_cwd) else "~"
        paths = extract_shell_paths(command, base, windows)
        # Ask mode is scope-based: a command that parses and whose extracted
        # paths all sit inside the allowed roots runs silently. The wall is
        # what asks: unknowable targets (opaque constructs, globs), destructive
        # forms, fetch-and-execute, denylist hits, secrets, out-of-root paths.
        # Each pattern also sees the command with its \n escapes made real.
        texts = _variants(command, windows)

        def hit(pattern) -> bool:
            return any(pattern.search(text) for text in texts)
        if paths is None or hit(_INTERPRETER_SHELL):
            restricted_why.append(_opaque_reason(command, windows))
        if _has_shell_glob(command, windows):
            restricted_why.append("it uses unquoted glob patterns (*, ?, [...], {a,b}) that expand on the host")
        destructive = bool(command.strip()) and hit(_DESTRUCTIVE_SHELL)
        if destructive:
            restricted_why.append("it matches a destructive command pattern")
        if hit(_FETCH_EXEC_SHELL):
            restricted_why.append("it pipes a download into a shell")
        elif any(_downloads_then_runs(text) for text in texts):
            restricted_why.append("it downloads a file and then runs it")
        sends = any(_sends_data(text) for text in texts)
        if sends:
            restricted_why.append("it sends data from this machine over the network")
        if _computes_arguments(command, windows):
            restricted_why.append("it builds its arguments from computed text (xargs, decoded or escaped strings), "
                                  "so its targets cannot be checked")
        if hit(_DESTROY_SHELL):
            restricted_why.append("it can destroy data or history without naming a path")
        if hit(_SYSTEM_CHANGE_SHELL):
            restricted_why.append(_SYSTEM_REASON)
        if hit(_TREE_READ_SHELL) or _GLOB_SHELL.search(command):
            notes["secret"] = True
        if hit(_CREDENTIAL_SHELL):
            restricted_why.append("it can print credentials")
            notes["secret"] = True
        if hit(_RUNS_LATER_SHELL):
            restricted_why.append(_RUNS_LATER)
        programs, operands = _run_targets(command, base, windows)
        for ran in programs + operands:
            script = _written(gate.thread_id, host_id, ran)
            if script is not None:
                restricted_why.append(f"it runs {ran}, written in this chat")
                break
        if _tainted(gate) and (sends or hit(_NETWORK_REACH_SHELL)):
            restricted_why.append(_EGRESS_REASON)
        if deny_reason:
            restricted_why.append(deny_reason)
        if protected:
            restricted_why.append("it contains a protected value")
        restricted_shell = bool(restricted_why)
        compound = _compound_shell(command, windows)
        if restricted_shell:
            reasons.append(_SHELL_APPROVAL)
        if deny_reason:
            reasons.append(deny_reason)
        # In-scope targets, re-checked below against where they really point.
        probe: list[tuple[str, bool]] = [(resolved_cwd, True)] if raw_cwd and cwd_in else []
        if paths is not None:
            for cand, is_dir in paths:
                # Secret-named targets inside an approved dir are in scope and
                # silent; only ones outside the roots raise the card.
                ok, resolved_cand = scope_allows(cand, base, roots, windows)
                if is_secret_path(resolved_cand) or is_secret_dir(resolved_cand):
                    notes["secret"] = True
                # Judge the resolved path: a trailing slash on the raw token
                # (`/etc/app.env/`) is the same file, and must not fall through
                # to a directory grant of its parent.
                if is_secret_path(resolved_cand) and (secret_dir_in_path(resolved_cand) or not ok):
                    secret = True
                    secret_target = secret_target or resolved_cand
                    reasons.append("secret-named file")
                elif is_secret_dir(resolved_cand):
                    # `grep -r . ~/.ssh` reads every key in it: never a
                    # reusable directory grant, and never silent, even where
                    # a home-root chat has the directory in scope.
                    secret = True
                    secret_target = secret_target or resolved_cand
                    reasons.append("credential directory")
                if ok:
                    # A glob word may name no file yet: probe its literal directory.
                    where = cand if windows else _glob_dir(cand)
                    probe.append((_resolve_for_scope(where, base, windows, normalize=False), is_dir))
                    continue
                reasons.append(f"{resolved_cand} is outside the allowed roots")
                out_of_root = True
                if not secret:
                    # A secret-named target grants that exact file, never its
                    # directory (which would silently cover siblings).
                    need = (
                        ("file", resolved_cand) if is_secret_path(resolved_cand) else
                        _path_grant("list_dir" if is_dir else "read_file", resolved_cand, windows)
                    )
                    shell_grants.append(need)
                    if not grant_value:
                        grant_kind, grant_value = need
            if _TREE_READ_SHELL.search(command):
                trees = [scope_allows(cand, base, roots, windows)[1] for cand, _ in paths]
                if any(tok in (".", "./") for tok in _shell_tokens(command, windows)) or _searches_cwd(command, windows):
                    trees.append(base)
                tree = next((t for t in trees if _holds_credential_dirs(t, windows)), "")
                if tree:
                    # grep -r KEY ~, tar c / | ...: every key under it is read.
                    secret = True
                    secret_target = secret_target or tree
                    reasons.append("reads a tree holding credential directories")
        unresolved: list[str] = []
        # `cat link` names no path, yet link may be a symlink out of the roots.
        # A plain word that does not resolve (`status`) is no file: it never asks.
        named = len(probe)
        if realpath is not None and paths is not None:
            for lexical in _bare_shell_words(command, base, windows):
                lexical = lexical if windows else _glob_dir(lexical)
                if (lexical, False) not in probe:
                    probe.append((lexical, False))
        if realpath is not None and probe:
            # As for file tools below: a symlink inside a root can point out
            # of it, and an unresolved target or root fails closed.
            reals = list(await realpath([p for p, _ in probe] + roots) or [])
            real_roots = reals[len(probe):]
            roots_ok = len(real_roots) == len(roots) and all(real_roots)
            for i, (lexical, is_dir) in enumerate(probe):
                real = reals[i] if roots_ok and i < len(reals) else None
                if not real and i >= named and roots_ok:
                    continue
                if not real:
                    paths_resolved = False
                    unresolved.append(lexical)
                    reasons.append(f"cannot resolve where {lexical} points")
                    need = _path_grant("list_dir" if is_dir else "read_file", lexical, windows)
                elif _same_path(real, lexical, windows):
                    continue
                elif not windows and _norm(lexical, False) in programs and _SYSTEM_PROGRAM.fullmatch(real):
                    continue  # a program run from where the system keeps them, not a read outside
                else:
                    real_ok = _in_roots(real, real_roots, windows)
                    if (is_secret_path(real) and (secret_dir_in_path(real) or not real_ok)) or is_secret_dir(real):
                        secret = True
                        secret_target = secret_target or real
                        reasons.append("secret-named file")
                    if real_ok:
                        continue
                    reasons.append(f"{real} is outside the allowed roots (symlink {lexical})")
                    need = (
                        ("file", real) if is_secret_path(real) else
                        _path_grant("list_dir" if is_dir else "read_file", real, windows)
                    )
                out_of_root = True
                shell_grants.append(need)
                if not grant_value:
                    grant_kind, grant_value = need
        offending = [r.split(" is outside")[0] for r in reasons if "outside" in r]
        display = offending[0] if offending else (unresolved[0] if unresolved else secret_target or cwd)
    else:
        in_roots, resolved = scope_allows(target, root, roots, windows)
        display = resolved or target
        outside_work = tool != "spawn_subagent" and not under_work_root(resolved, root, windows)
        # grep prints file contents too: naming a secret file directly needs
        # the same approval as reading it (directory searches withhold
        # secret-file matches in workspace._grep). A write into a credential
        # directory (.ssh/authorized_keys) asks like a read of it.
        secret_tool = as_tool in _FILE_TOOLS or as_tool == "grep"
        if secret_tool:
            # Secret-named files inside an approved dir (working root or a
            # grant) are ordinary in-scope reads and writes. Only out-of-scope
            # ones ask, and those grant the exact file, never its directory.
            if is_secret_path(resolved) and (secret_dir_in_path(resolved) or not in_roots):
                secret = True
                reasons.append("secret-named file")
                grant_kind, grant_value = "file", resolved
        if as_tool in ("read_file", "grep") and (is_secret_path(resolved) or is_secret_dir(resolved)):
            notes["secret"] = True
        if as_tool in _WRITE_TOOLS and _RUNS_LATER_PATH.search(resolved.replace("\\", "/")):
            reasons.append(_RUNS_LATER)
            no_grant = True
        real = None
        if realpath is not None:
            reals = list(await realpath([resolved, *roots]) or [])
            real = reals[0] if reals else None
            real_roots = list(reals[1:])
            # Fail closed when the target or any root did not resolve (probe
            # error or timeout included): an unresolved target may sit behind
            # a symlink out of the roots, and a root that is itself a symlink
            # must be judged by its real location.
            if not real or len(real_roots) != len(roots) or not all(real_roots):
                paths_resolved = False
                in_roots = False
                out_of_root = True
                reasons.append(f"cannot resolve where {resolved} points")
                grant_kind, grant_value = _path_grant(tool, resolved, windows)
            elif not _same_path(real, resolved, windows):
                if not _in_roots(real, real_roots, windows):
                    in_roots = False
                    out_of_root = True
                    display = real
                    reasons.append(f"symlink target {real} is outside the allowed roots")
                    grant_kind, grant_value = _path_grant(tool, real, windows)
                if (not secret and secret_tool and is_secret_path(real)
                        and (secret_dir_in_path(real) or not in_roots)):
                    secret = True
                    reasons.append("secret-named file")
                    grant_kind, grant_value = "file", real
        if not in_roots and not out_of_root:
            out_of_root = True
            reasons.append("outside the allowed roots")
            if not grant_value:
                grant_kind, grant_value = _path_grant(tool, resolved, windows)
        if tool == "copy_file" and args.get("copy_role") == "source" and args.get("cross_host"):
            # Inside the roots a secret-named file is an ordinary read; sent to another host it is not,
            # and no grant covers it.
            if any(p and (is_secret_path(p) or is_secret_dir(p)) for p in (resolved, real)):
                secret = no_grant = True
                reasons.append(_COPY_SECRET)
            if _tainted(gate):
                no_grant = True
                reasons.append(_EGRESS_REASON)

    if secret:
        notes["secret"] = True
    if no_grant:
        grant_kind, grant_value = "", ""
    relax = "" if (out_of_root or outside_work) else None
    if not reasons:
        promotable = tool in _WRITE_TOOLS and not outside_work and not is_temp_path(resolved, windows)
        home = ""
        if promotable and realpath is not None:
            # An allowed file can still be reached through a link into temp or another
            # folder. Only infer new project ancestors when the full suffix agrees.
            work = real_roots[-1]
            if _is_home_marker(root):
                home = work
            paths = ntpath if windows else posixpath
            suffix = paths.relpath(_norm(resolved, windows), _norm(root or "~", windows))
            promotable = (not is_temp_path(real, windows)
                          and _norm(real, windows) == _norm(paths.join(work, suffix), windows))
        return ReviewResult(allowed=True, root_override=relax, resolved=resolved, promotable=promotable, home=home)

    bypass = await asyncio.to_thread(bypass_enabled, gate.user_id, gate.thread_id)
    if bypass:
        return ReviewResult(allowed=True, root_override=relax, resolved=resolved)

    needed = shell_grants if perm_kind == "shell" else [(grant_kind, grant_value)]
    covered = False
    if paths_resolved and grant_value and not (perm_kind == "shell" and (restricted_shell or secret or compound)):
        grants = await asyncio.to_thread(_grant_rows, gate.user_id, gate.thread_id, host_id)
        reads = as_tool in _READ_TOOLS or (perm_kind == "shell" and _shell_reads_only(command, windows))
        covered = all(_rows_cover(grants, kind, value, windows, reads) for kind, value in needed)
    if covered:
        return ReviewResult(allowed=True, root_override=relax, resolved=resolved)

    if tool == "copy_file":
        # Existing grants cover a copy leg, but its card stores none: a read leg must not leave a write grant.
        grant_kind, grant_value = "", ""
    label = display if perm_kind == "shell" else (display or cwd or command)
    # Refused for what the command does, not a location: say so (see _deny_detail).
    why = "; ".join(restricted_why) if perm_kind == "shell" and not out_of_root and not secret else ""
    if perm_kind == "shell" and (restricted_shell or secret or compound):
        # No grant can ever cover this command (see `covered`), so the card
        # must not offer Allow-always.
        grant_kind, grant_value = "", ""

    payload = {
        "kind": "tool_permission",
        "perm_kind": perm_kind,
        "tool": tool,
        "host": host_alias,
        "host_id": int(host_id),
        "path": "" if perm_kind == "shell" else str(display or target)[:400],
        "cwd": cwd[:400] if perm_kind == "shell" else "",
        "command": shown_command[:8000],
        "secret": secret,
        "reasons": reasons[:4],
        "requester": gate.requester,
        "requester_label": _requester_label(gate.requester),
        "grant_kind": grant_kind,
        "grant_value": str(grant_value)[:400],
    }
    if perm_kind == "shell":
        from .command_jobs import clean_description

        description = clean_description(args.get("description"))
        if description:
            payload["description"] = description
    # Auto: every call that would ask goes to Jev, destructive forms and
    # out-of-scope secret files included. Jev gets the regex hits as
    # advisories and decides; the card appears only when Jev says dangerous
    # (or is unavailable — judge() fails closed). Denylist hits and commands
    # carrying a protected value are never Jev's call: only the user's. A hit
    # owed only to sudo, doas or pkexec (privileged) is judged like any ask.
    advisory = [r for r in reasons if r != _SHELL_APPROVAL]
    # Why a shell command asked (a glob, a class of command, a script written
    # here): the judge must know what it is asked about. The destructive
    # pattern is said once, as the hint it is.
    advisory += [w for w in restricted_why if w not in advisory and w != "it matches a destructive command pattern"]
    if destructive:
        advisory.append("matches a destructive command pattern")
    jev_action = {
        "tool": tool,
        "host": host_alias,
        "path": payload["path"],
        "cwd": payload["cwd"],
        "command": shown_command,
        # "requires approval" is the gate's policy, not a harm signal. The
        # advisory reasons (out of roots, secret file, denylist, what the
        # command does, destructive pattern) are what Jev weighs.
        "reasons": advisory[:6],
    }
    if script is not None:
        jev_action["script"] = script
    elif tool == "copy_file":
        # Where the bytes go (or come from): the judge weighs a copy, not file text.
        jev_action["script"] = str(args.get("content") or "")[:2000]
    elif tool in _WRITE_TOOLS:
        # What a write puts there is what the judge weighs (~/.bashrc gaining `curl | sh`, a hook that runs the tests).
        written = args.get("content") if tool == "write_file" else "edited in: " + _edit_text(args)
        jev_action["script"] = await asyncio.to_thread(_judge_text, gate.user_id, str(written or ""))

    async def auto_judge():
        return await _auto_verdict(gate, tool, jev_action, roots)

    judged = flagged = False
    if (deny_reason and not privileged) or protected:
        auto_judge = None
    elif await asyncio.to_thread(auto_enabled, gate.user_id, gate.thread_id):
        if (perm_kind == "shell" and not out_of_root and not secret and _restarts_only(command)
                and all(w in (_SYSTEM_REASON, deny_reason) for w in restricted_why)):
            return ReviewResult(allowed=True, root_override=relax, resolved=resolved)
        verdict = await auto_judge()
        if verdict:
            return ReviewResult(allowed=True, root_override=relax, resolved=resolved)
        if verdict is False:
            if gate.unattended:
                return ReviewResult(allowed=False, detail=_deny_detail(label, "jev_denied", why), kind="permission_denied")
            # Where someone can answer, a risky verdict raises the card instead of refusing
            # unseen: the judge's false alarms cost a click, not the task.
            flagged = True
            _flag_payload(payload)
        auto_judge = None  # no verdict, or a risky one: the card is the user's call
        judged = True
    # auto_judge stays live when Auto is off: _ask_and_wait re-reads the flag
    # every poll, so flipping Auto on mid-wait sends the ask to Jev once.
    if gate.unattended:
        return ReviewResult(allowed=False, detail=_deny_detail(label, "unattended", why), kind="permission_denied")
    action = await _ask_and_wait(gate, payload, auto_judge, user_only=bool(deny_reason or protected or flagged))
    if judged:
        # The user's answer to a call the judge left open: its verdict log's label (judge_eval --log).
        from . import jev

        jev.note_answer(gate.user_id, gate.thread_id, jev_action, action)
    if action in ("allow", "allow_session", "allow_host"):
        return ReviewResult(allowed=True, root_override=relax, resolved=resolved, ask_id="")
    if action == "cancelled":
        return ReviewResult(allowed=False, detail="Tool interrupted.", kind="interrupted")
    return ReviewResult(allowed=False, detail=_deny_detail(label, action, why), kind="permission_denied")
