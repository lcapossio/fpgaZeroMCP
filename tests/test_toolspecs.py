# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Consistency of the MCP tool specs: each schema agrees with its binding,
and each binding with the implementation it calls."""

from __future__ import annotations

import inspect
import subprocess
import sys

import pytest

from fpgazero_mcp.toolspecs import all_specs
from fpgazero_mcp.toolspecs._base import ToolSpec

SPECS = list(all_specs().values())
IDS = [s.name for s in SPECS]


def _props(spec: ToolSpec) -> dict:
    return spec.input_schema.get("properties", {})


def _sentinels(spec: ToolSpec) -> dict:
    """A distinct value per property. timeout is clamped, so it gets an int
    the clamp keeps; everything else an object nothing could equal by
    accident."""
    return {p: (1234 if p == "timeout" else object()) for p in _props(spec)}


def _required(spec: ToolSpec, values: dict) -> dict:
    return {p: values[p] for p in spec.input_schema.get("required", [])}


def _receiver(kwargs: dict, value: object) -> str | None:
    """The keyword argument that received value (by identity)."""
    for k, v in kwargs.items():
        if v is value or (isinstance(value, int) and v == value):
            return k
    return None


@pytest.mark.parametrize("spec", SPECS, ids=IDS)
def test_schema_is_well_formed(spec: ToolSpec) -> None:
    schema = spec.input_schema
    assert schema["type"] == "object"
    assert set(schema.get("required", [])) <= set(_props(spec))
    assert spec.description.strip()


@pytest.mark.parametrize("spec", SPECS, ids=IDS)
def test_every_property_reaches_the_implementation(spec: ToolSpec) -> None:
    values = _sentinels(spec)
    kwargs = spec.bind(values)
    unused = [p for p, v in values.items() if _receiver(kwargs, v) is None]
    assert not unused, f"{spec.name}: schema properties never passed on: {unused}"


@pytest.mark.parametrize("spec", SPECS, ids=IDS)
def test_only_required_arguments_are_needed(spec: ToolSpec) -> None:
    values = _sentinels(spec)
    spec.bind(_required(spec, values))  # no KeyError for an optional one
    for missing in spec.input_schema.get("required", []):
        partial = {p: v for p, v in _required(spec, values).items() if p != missing}
        with pytest.raises(KeyError):
            spec.bind(partial)


@pytest.mark.parametrize("spec", SPECS, ids=IDS)
def test_schema_defaults_are_the_defaults_used(spec: ToolSpec) -> None:
    values = _sentinels(spec)
    full = spec.bind(values)
    used = spec.bind(_required(spec, values))
    for prop, schema in _props(spec).items():
        if "default" not in schema:
            continue
        kw = _receiver(full, values[prop])
        assert kw is not None
        assert used[kw] == schema["default"], (
            f"{spec.name}.{prop}: schema says {schema['default']!r}, "
            f"the call uses {used[kw]!r}"
        )


@pytest.mark.parametrize("spec", SPECS, ids=IDS)
def test_bound_arguments_fit_the_implementation(spec: ToolSpec) -> None:
    func = spec.load()
    assert callable(func)
    kwargs = spec.bind(_sentinels(spec))
    if spec.progress:
        kwargs["progress"] = None
    inspect.signature(func).bind(**kwargs)  # TypeError on a wrong name


def test_tool_names_are_unique_across_modules() -> None:
    # all_specs() raises on a duplicate; reaching here means none.
    assert len(IDS) == len(set(IDS))


def test_listing_tools_imports_no_implementation() -> None:
    """tools/list must stay cheap: implementations load on first call."""
    code = (
        "import asyncio, sys\n"
        "from fpgazero_mcp import server\n"
        "assert len(asyncio.run(server.handle_list_tools())) > 20\n"
        "heavy = sorted(m for m in sys.modules if m.startswith("
        "('fpgazero_mcp.tools.', 'fpgazero_mcp.registry')))\n"
        "print(heavy)\n"
        "sys.exit(1 if heavy else 0)\n"
    )
    r = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stdout + r.stderr
