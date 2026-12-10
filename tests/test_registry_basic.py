# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from fpgazero_mcp.registry.resolver import CoreRegistry


def _write_core(tmp_path: Path) -> None:
    core_dir = tmp_path / "uart_core"
    core_dir.mkdir(parents=True, exist_ok=True)
    (core_dir / "uart.v").write_text("// uart\n", encoding="utf-8")
    manifest = {
        "name": "uart_core",
        "version": "1.0.0",
        "description": "UART test core",
        "author": "test",
        "license": "MIT",
        "language": "verilog",
        "category": "communication",
        "tags": ["uart"],
        "parameters": {
            "CLKS_PER_BIT": {
                "type": "integer",
                "default": 16,
                "description": "clock divisor",
            }
        },
        "ports": {
            "clk": {"direction": "input", "width": 1, "description": ""},
            "rx": {"direction": "input", "width": 1, "description": ""},
            "tx": {"direction": "output", "width": 1, "description": ""},
        },
        "files": ["uart.v"],
    }
    (core_dir / "core.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )


def _mk_tmp_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix=f"reg_{uuid4().hex}_"))


def test_registry_list_get_generate() -> None:
    tmp_path = _mk_tmp_dir()
    _write_core(tmp_path)
    reg = CoreRegistry(cores_dir=tmp_path)

    listed = reg.list_cores()
    assert len(listed) == 1
    assert listed[0]["name"] == "uart_core"

    core = reg.get_core("uart_core")
    assert "manifest" in core
    assert "files" in core
    assert "uart.v" in core["files"]

    gen = reg.generate_ip(
        "uart_core", parameters={"CLKS_PER_BIT": 32}, instance_name="u0"
    )
    assert "instantiation" in gen
    assert "CLKS_PER_BIT" in gen["instantiation"]
    assert "u0" in gen["instantiation"]


def test_registry_reads_remain_available_during_reload(monkeypatch) -> None:
    from fpgazero_mcp.registry import resolver

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        _write_core(directory)
        monkeypatch.delenv("USERCORES_PATH", raising=False)
        monkeypatch.setattr(resolver, "CONFIG_FILE", directory / "unused.json")
        reg = CoreRegistry(cores_dir=directory)
        scanning = threading.Event()
        proceed = threading.Event()
        iterdir = Path.iterdir

        def paused_iterdir(path):
            if path == directory:
                scanning.set()
                assert proceed.wait(timeout=5)
            return iterdir(path)

        monkeypatch.setattr(Path, "iterdir", paused_iterdir)
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(reg.reload)
            try:
                assert scanning.wait(timeout=5)
                assert [core["name"] for core in reg.list_cores()] == ["uart_core"]
                assert "error" not in reg.get_core("uart_core")
            finally:
                proceed.set()
            assert result.result(timeout=5)["cores_loaded"] == 1


def test_generate_ip_uses_manifest_module_name() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        _write_core(directory)
        manifest_path = directory / "uart_core" / "core.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["top_module"] = "uart_impl"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        result = CoreRegistry(cores_dir=directory).generate_ip("uart_core")
        assert result["manifest"]["top_module"] == "uart_impl"
        assert result["instantiation"].lstrip().startswith("uart_impl #(")
