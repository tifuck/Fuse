"""Choose a project for an authorized file write, never a location to write to."""
from __future__ import annotations

import ntpath
import re
from pathlib import PurePath, PurePosixPath, PureWindowsPath

from .. import permissions
from .common import _quote_host_path
from .transport import _ps_path_expr

WRITE_TOOLS = frozenset({"write_file", "search_replace"})
_MANIFESTS = ("package.json", "pyproject.toml", "Cargo.toml", "go.mod", "pom.xml", "composer.json",
              "Gemfile", "build.gradle", "build.gradle.kts", "CMakeLists.txt", "mix.exs", "pubspec.yaml")
_LAYOUT = {"src", "lib", "include", "internal", "cmd", "pkg", "test", "tests", "spec", "docs", "scripts",
           "public", "static", "assets", "templates", ".github"}
_COLLECTIONS = {"projects", "repos", "repositories", "workspace", "workspaces"}


def remote(value: str, windows: bool, home: str = "") -> PurePath:
    """Compare remote paths on the host's terms. Keep case and UNC roots for display."""
    if windows:
        value = re.sub(r"^(?:\$HOME|%USERPROFILE%)(?=$|[/\\])", "~", value, flags=re.I)
        path = PureWindowsPath(ntpath.normpath(permissions._win_trim(value)))
    else:
        path = PurePosixPath(permissions._norm(value, False))
    if home and path.parts[:1] == ("~",):
        return remote(home, windows).joinpath(*path.parts[1:])
    return path


def usable(folder: PurePath) -> bool:
    text = folder.as_posix()
    return bool(folder.name and text != "~" and ".." not in folder.parts
                and not any(ord(ch) < 32 for ch in text)
                and not permissions.is_temp_path(text, isinstance(folder, PureWindowsPath)))


def checked_hint(value, target: str, cwd: str, windows: bool) -> str:
    """Both arguments resolve independently from the original workspace, not each other."""
    if not isinstance(value, str) or not value.strip() or len(value) > 400 or not isinstance(target, str):
        return ""
    parts = PureWindowsPath(permissions._win_trim(value)).parts if windows else PurePosixPath(value).parts
    if ".." in parts or any(ord(ch) < 32 for ch in value):
        return ""
    hint = permissions._resolve_for_scope(value, cwd, windows)
    folder = remote(hint, windows)
    file = remote(permissions._resolve_for_scope(target, cwd, windows), windows)
    if (not usable(folder) or len(hint) > 400 or not permissions.under_work_root(hint, cwd, windows)
            or folder not in file.parents):
        return ""
    return folder.as_posix()


def candidates(folder: PurePath, cwd: str, windows: bool) -> list[PurePath]:
    """Nearest first; never look above the original working directory."""
    boundary = remote(cwd, windows) if cwd else None
    result = []
    while folder.name and folder.as_posix() != "~":
        if boundary and not folder.is_relative_to(boundary):
            break
        if usable(folder) and len(folder.as_posix()) <= 400:
            result.append(folder)
        if folder == boundary:
            break
        folder = folder.parent
    return result


def _collection(folder: PurePath) -> bool:
    return (folder.name.lower() in _COLLECTIONS or folder.as_posix().lower() in
            {"~/documents", "~/downloads", "~/desktop", "/srv", "/opt", "/home", "/users"})


def choose(folder: PurePath, cwd: str, windows: bool, suggested: str) -> str:
    dirs = candidates(folder, cwd, windows)
    if suggested:
        root = remote(suggested, windows)
        return root.as_posix() if root in dirs else ""
    if not dirs:
        return ""
    # An explicit working folder is stronger evidence than an unmarked layout.
    if cwd and dirs[-1] == remote(cwd, windows) and not _collection(dirs[-1]):
        return dirs[-1].as_posix()
    # Prefer the outer layout boundary (repo/src/parser/tests). Don't climb from
    # a real project called src to the directory holding all the user's projects.
    root = folder
    for child, parent in zip(dirs, dirs[1:]):
        if _collection(parent):
            break
        if child.name.lower() in _LAYOUT:
            root = parent
    return "" if _collection(root) or len(root.as_posix()) > 400 else root.as_posix()


def marker_command(dirs: list[PurePath], windows: bool) -> str:
    """One metadata-only probe. Return a candidate index, never a host-supplied path.

    A checkout (including a .git file for worktrees) beats a nested package.
    Without version control the nearest manifest wins.
    """
    if windows:
        paths = ','.join('(' + _ps_path_expr(str(d)) + ')' for d in dirs)
        names = ','.join(f"'{name}'" for name in _MANIFESTS)
        return (f'$dirs=@({paths}); $pkg=-1; for ($i=0; $i -lt $dirs.Count; $i++) {{ $d=$dirs[$i]; '
                "if ((Test-Path -LiteralPath (Join-Path $d '.git')) -or (Test-Path -LiteralPath (Join-Path $d '.hg'))) "
                '{ $i; exit 0 }; if ($pkg -lt 0) { foreach ($n in @(' + names + ')) { '
                'if (Test-Path -LiteralPath (Join-Path $d $n) -PathType Leaf) { $pkg=$i; break } } } }; $pkg')
    paths = ' '.join(_quote_host_path(str(d)) for d in dirs)
    return (f'i=0; pkg=-1; for d in {paths}; do '
            'if [ -e "$d/.git" ] || [ -d "$d/.hg" ]; then echo "$i"; exit 0; fi; '
            f'if [ "$pkg" = -1 ]; then for n in {" ".join(_MANIFESTS)}; do '
            'if [ -f "$d/$n" ]; then pkg=$i; break; fi; done; fi; i=$((i+1)); done; echo "$pkg"')
