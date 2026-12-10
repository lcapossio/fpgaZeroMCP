# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Shared HDL source resolution, path validation and Yosys read-command emission.

Every backend (yosys synthesis, nextpnr place-and-route, Vivado, simulation)
takes the same three input modes -- an inline `code` string, a `files` dict, or
an on-disk `project_dir` -- and must apply the same path-safety rules and the
same language handling. That logic lives here so the backends share one
implementation instead of importing private helpers out of each other.
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_TOP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

LANG_EXT = {
    "verilog": [".v"],
    "systemverilog": [".sv"],
    "vhdl": [".vhd", ".vhdl"],
}


@dataclass
class ResolvedSources:
    paths: list[str] = field(default_factory=list)
    include_dirs: list[str] = field(default_factory=list)
    defines: list[str] = field(default_factory=list)


def validate_top_module(name: str) -> str | None:
    if not _TOP_RE.fullmatch(name):
        return (
            "Invalid top_module. Must be a Verilog identifier "
            "(letters/digits/_/$, not starting with a digit)."
        )
    return None


def _allowed_project_roots() -> list[Path]:
    """Return directories that project_dir is allowed to be under."""
    roots = [Path.cwd().resolve()]
    # FPGAZERO_ALLOWED_DIRS: os.pathsep-separated list of extra allowed roots
    env_dirs = os.environ.get("FPGAZERO_ALLOWED_DIRS", "").strip()
    if env_dirs:
        for d in env_dirs.split(os.pathsep):
            d = d.strip()
            if d:
                roots.append(Path(d).resolve())
    # User home directory is always allowed
    roots.append(Path.home().resolve())
    # So is the server's own data root: tools create work dirs there (e.g.
    # close_timing's sweep dir) and pass them on, and FPGAZERO_DATA_DIR may
    # point outside cwd and home.
    from fpgazero_mcp.paths import data_root

    roots.append(data_root().resolve())
    return roots


def validate_path_in_roots(path: str, label: str) -> str | None:
    """Return an error string if path is outside all allowed roots."""
    try:
        resolved = Path(path).resolve()
        for root in _allowed_project_roots():
            if resolved.is_relative_to(root):
                return None
        return (
            f"{label} is outside allowed directories. "
            f"Got: {resolved}. Set FPGAZERO_ALLOWED_DIRS to add more roots."
        )
    except (OSError, ValueError) as exc:
        return f"Invalid {label}: {exc}"


def validate_project_dir(project_dir: str) -> str | None:
    """Return an error string if project_dir is outside all allowed roots."""
    return validate_path_in_roots(project_dir, "project_dir")


# Characters that separate commands or quote words in the scripts these names
# are written into: Yosys splits commands on ';' and newlines and quotes with
# ", and Tcl quotes with { } and " and substitutes $. No HDL source needs them
# in its file name. Square brackets are allowed (core[0].sv): Vivado's Tcl
# paths are brace-quoted by vivado._tcl_path, and Yosys's glob expansion of
# file names is checked separately by yosys_glob_conflict.
_FILENAME_SCRIPT_CHARS = frozenset(';{}$"`')
_GLOB_CHARS = re.compile(r"[*?[]")
# Bracket-expression forms glob(3) understands and Python's glob does not
# ([[:digit:]], [[=a=]], [[.hyphen.]]). A name using one cannot be checked
# for what Yosys would read, so it is refused.
_POSIX_BRACKET_FORMS = re.compile(r"\[[^\]/]*\[[:=.]")


def glob_syntax_error(path: str) -> str | None:
    """An error if path uses glob syntax the conflict check cannot evaluate."""
    if _POSIX_BRACKET_FORMS.search(path):
        return (
            f"Source path '{path}' contains a POSIX bracket expression such as "
            "'[[:digit:]]', which Yosys expands as a glob pattern. Rename the "
            "file or directory."
        )
    return None


def validate_filename(fname: str) -> str | None:
    """Return an error string if a filename in the files dict is unsafe."""
    if any(ord(c) < 0x20 or c == "\x7f" for c in fname):
        return f"Unsafe filename (control character): {fname!r}"
    bad = sorted(set(fname) & _FILENAME_SCRIPT_CHARS)
    if bad:
        return (
            f"Unsafe filename (contains {' '.join(bad)}, which would be "
            f"interpreted in the generated tool script): {fname}"
        )
    p = Path(fname)
    if p.is_absolute():
        return f"Unsafe filename (absolute path): {fname}"
    if ".." in p.parts:
        return f"Unsafe filename (path traversal): {fname}"
    return None


def yosys_glob_conflict(paths: list[str]) -> str | None:
    """Return an error if Yosys would read a different file than one listed.

    Yosys expands every frontend file name as a glob pattern on POSIX hosts,
    keeping the literal name only when the pattern matches nothing. A path
    with wildcard characters ('core[0].v', '/work/board[1]/top.v') is
    therefore read correctly unless the pattern also matches other files
    ('core0.v', '/work/board1/top.v'), in which case Yosys silently reads
    those instead.
    """
    for path in paths:
        if not _GLOB_CHARS.search(path):
            continue
        unsupported = glob_syntax_error(path)
        if unsupported:
            return unsupported
        own = os.path.normcase(os.path.abspath(path))
        # glob(3) also negates a set with '[^'; Python's glob only knows '[!'.
        pattern = path.replace("[^", "[!")
        others = sorted(
            m for m in glob.glob(pattern) if os.path.normcase(os.path.abspath(m)) != own
        )
        if others:
            return (
                f"Source path '{path}' contains wildcard characters, and Yosys "
                f"treats file names as glob patterns: it would read "
                f"'{others[0]}' instead. Rename the file or directory."
            )
    return None


def _split_plusargs(value: str) -> list[str]:
    """Split the '+'-separated values of a +incdir+/+define+ directive."""
    return [part for part in value.split("+") if part]


def parse_filelist(
    filelist_path: str, base_dir: str
) -> tuple[list[str], list[str], list[str]]:
    """Parse a files.f / filelist (one path per line, +incdir+, +define+).

    Returns (source_files, include_dirs, defines).
    Paths are resolved relative to base_dir.
    """
    sources: list[str] = []
    incdirs: list[str] = []
    defines: list[str] = []
    active: list[Path] = []

    def visit(path: Path, base: Path) -> None:
        if path in active:
            chain = " -> ".join(str(entry) for entry in [*active, path])
            raise ValueError(f"Cyclic filelist reference: {chain}")
        active.append(path)
        try:
            with path.open(encoding="utf-8") as stream:
                for raw_line in stream:
                    line = raw_line.strip()
                    if not line or line.startswith(("#", "//")):
                        continue
                    option = line.split(maxsplit=1)
                    # Both directives take several '+'-separated values, as in
                    # Icarus and Verilator: +incdir+rtl+common, +define+A+B=1.
                    if line.startswith("+incdir+"):
                        incdirs.extend(
                            str((base / d).resolve())
                            for d in _split_plusargs(line[len("+incdir+") :])
                        )
                    elif line.startswith("+define+"):
                        defines.extend(_split_plusargs(line[len("+define+") :]))
                    elif option[0] == "-f":
                        if len(option) != 2:
                            raise ValueError(f"Missing path after -f in '{path}'")
                        nested = (base / option[1]).resolve()
                        visit(nested, nested.parent)
                    else:
                        sources.append(str((base / line).resolve()))
        finally:
            active.pop()

    visit(Path(filelist_path).resolve(), Path(base_dir))
    return sources, incdirs, defines


def resolve_sources(
    code: str = "",
    files: dict[str, str] | None = None,
    project_dir: str | None = None,
    language: str = "verilog",
    tmpdir: str = "",
) -> tuple[list[str], str | None]:
    """Return (source paths, error) for callers that only need source files."""
    resolved, error = resolve_source_inputs(code, files, project_dir, language, tmpdir)
    return resolved.paths, error


def resolve_source_inputs(
    code: str = "",
    files: dict[str, str] | None = None,
    project_dir: str | None = None,
    language: str = "verilog",
    tmpdir: str = "",
) -> tuple[ResolvedSources, str | None]:
    """Resolve HDL sources and their filelist include directories and defines.

    Project paths are absolute. Inline and files inputs are written in tmpdir.

    In project_dir mode, if a files.f filelist exists in the project root,
    it is used instead of globbing. This supports compile order, +incdir+,
    and +define+ directives.
    """
    modes = sum([bool(code), bool(files), bool(project_dir)])
    if modes == 0:
        return ResolvedSources(), "Provide one of: code, files, or project_dir."
    if modes > 1:
        return ResolvedSources(), "Provide only one of: code, files, or project_dir."

    exts = LANG_EXT.get(language, [".v"])

    if project_dir:
        path_err = validate_project_dir(project_dir)
        if path_err:
            return ResolvedSources(), path_err
        if not os.path.isdir(project_dir):
            return ResolvedSources(), f"project_dir does not exist: '{project_dir}'"
        project_dir = os.path.abspath(project_dir)
        # Check for filelist first (files.f, sources.f)
        fallback: ResolvedSources | None = None
        for filelist_name in ("files.f", "sources.f"):
            filelist_path = os.path.join(project_dir, filelist_name)
            if os.path.isfile(filelist_path):
                try:
                    selected = ResolvedSources(
                        *parse_filelist(filelist_path, project_dir)
                    )
                except (OSError, ValueError) as exc:
                    return (
                        ResolvedSources(),
                        f"Could not read filelist '{filelist_path}': {exc}",
                    )
                if selected.paths:
                    conflict = yosys_glob_conflict(selected.paths)
                    if conflict:
                        return ResolvedSources(), conflict
                    return selected, None
                if fallback is None:
                    fallback = selected
        # Fallback: glob for HDL files. The root is escaped: a directory named
        # 'board[1]' is a literal name, not a pattern matching 'board1'.
        found: list[str] = []
        root = glob.escape(project_dir)
        for ext in exts:
            found.extend(glob.glob(os.path.join(root, "**", f"*{ext}"), recursive=True))
        if not found:
            return ResolvedSources(), f"No {language} files found in '{project_dir}'"
        selected = fallback or ResolvedSources()
        selected.paths = sorted(set(found))
        conflict = yosys_glob_conflict(selected.paths)
        if conflict:
            return ResolvedSources(), conflict
        return selected, None

    if files:
        written: list[str] = []
        suffix = exts[0]
        for fname, src in files.items():
            fname_err = validate_filename(fname)
            if fname_err:
                return ResolvedSources(), fname_err
            if not any(
                fname.lower().endswith(e) for e in (".v", ".sv", ".vhd", ".vhdl")
            ):
                fname = fname + suffix
            fpath = os.path.join(tmpdir, fname)
            # Verify resolved path is still inside tmpdir
            if not Path(fpath).resolve().is_relative_to(Path(tmpdir).resolve()):
                return ResolvedSources(), f"Unsafe filename (escapes tmpdir): {fname}"
            os.makedirs(os.path.dirname(fpath), exist_ok=True)
            with open(fpath, "w", encoding="utf-8") as f:
                f.write(src)
            written.append(fpath)
        conflict = yosys_glob_conflict(written)
        if conflict:
            return ResolvedSources(), conflict
        return ResolvedSources(written), None

    # Single code string
    suffix = exts[0]
    src_path = os.path.join(tmpdir, f"design{suffix}")
    with open(src_path, "w", encoding="utf-8") as f:
        f.write(code)
    return ResolvedSources([src_path]), None


def yosys_read_cmds(
    src_paths: list[str],
    language: str,
    top_module: str = "",
    include_dirs: list[str] | None = None,
    defines: list[str] | None = None,
) -> str:
    """Generate Yosys read commands for the given language and source files.

    For VHDL, emits a single ghdl invocation that analyzes all files and
    elaborates the top module (requires ghdl-yosys-plugin, shipped in OSS CAD Suite).
    include_dirs: directories to add as -I flags for Verilog/SV `include resolution.
    defines: preprocessor defines to add as -D flags for Verilog/SV.
    """
    paths = [p.replace("\\", "/") for p in src_paths]
    extra_flags = ""
    if language != "vhdl":
        parts: list[str] = []
        if include_dirs:
            parts.extend(f"-I{d.replace(chr(92), '/')}" for d in include_dirs)
        if defines:
            parts.extend(f"-D{d}" for d in defines)
        if parts:
            extra_flags = " ".join(parts) + " "

    if language == "vhdl":
        # Single ghdl command: analyze all files + elaborate in one invocation
        all_files = " ".join(paths)
        if top_module:
            return f"ghdl --std=08 {all_files} -e {top_module}\n"
        return f"ghdl --std=08 {all_files}\n"

    # Yosys splits script words on whitespace; a double-quoted file name is
    # one word, and the frontend strips the quotes before opening it.
    paths = [f'"{p}"' if any(c.isspace() for c in p) else p for p in paths]
    lines: list[str] = []
    if language == "systemverilog":
        for p in paths:
            lines.append(f"read_verilog -sv {extra_flags}{p}")
    else:
        for p in paths:
            lines.append(f"read_verilog {extra_flags}{p}")

    return "\n".join(lines) + "\n"
