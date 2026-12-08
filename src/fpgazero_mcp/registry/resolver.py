# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path

from fpgazero_mcp.paths import user_cores_dir
from fpgazero_mcp.registry.manifest import CoreManifest

_VERILOG_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
# Reserved words of Verilog-2005 and SystemVerilog-2017 that a generated
# instance name must not be.
_VERILOG_KEYWORDS = frozenset(
    """
    accept_on alias always always_comb always_ff always_latch and assert assign
    assume automatic before begin bind bins binsof bit break buf bufif0 bufif1
    byte case casex casez cell chandle checker class clocking cmos config const
    constraint context continue cover covergroup coverpoint cross deassign
    default defparam design disable dist do edge else end endcase endchecker
    endclass endclocking endconfig endfunction endgenerate endgroup
    endinterface endmodule endpackage endprimitive endprogram endproperty
    endsequence endspecify endtable endtask enum event eventually expect export
    extends extern final first_match for force foreach forever fork forkjoin
    function generate genvar global highz0 highz1 if iff ifnone ignore_bins
    illegal_bins implements implies import incdir include initial inout input
    inside instance int integer interconnect interface intersect join join_any
    join_none large let liblist library local localparam logic longint
    macromodule matches medium modport module nand negedge nettype new nexttime
    nmos nor noshowcancelled not notif0 notif1 null or output package packed
    parameter pmos posedge primitive priority program property protected pull0
    pull1 pulldown pullup pulsestyle_ondetect pulsestyle_onevent pure rand randc
    randcase randsequence rcmos real realtime ref reg reject_on release repeat
    restrict return rnmos rpmos rtran rtranif0 rtranif1 s_always s_eventually
    s_nexttime s_until s_until_with scalared sequence shortint shortreal
    showcancelled signed small soft solve specify specparam static string
    strong strong0 strong1 struct super supply0 supply1 sync_accept_on
    sync_reject_on table tagged task this throughout time timeprecision
    timeunit tran tranif0 tranif1 tri tri0 tri1 triand trior trireg type
    typedef union unique unique0 unsigned until until_with untyped use uwire
    var vectored virtual void wait wait_order wand weak weak0 weak1 while
    wildcard wire with within wor xnor xor
    """.split()
)

#: Read-only cores shipped inside the package.
BUILTIN_CORES_DIR = Path(__file__).parent.parent / "cores"
#: Backwards-compatible alias.
CORES_DIR = BUILTIN_CORES_DIR
CONFIG_FILE = Path.home() / ".fpgazero_mcp" / "config.json"
LOG = logging.getLogger(__name__)


def _extra_core_paths() -> list[Path]:
    """Collect extra core search paths from env var and config file.

    USERCORES_PATH  — os.pathsep-separated list of directories
    ~/.fpgazero_mcp/config.json — {"core_paths": ["/path/a", "/path/b"]}
    """
    paths: list[Path] = []

    # Environment variable (highest priority)
    env = os.environ.get("USERCORES_PATH", "")
    for p in env.split(os.pathsep):
        p = p.strip()
        if p:
            paths.append(Path(p))

    # Config file
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            for p in cfg.get("core_paths", []):
                paths.append(Path(p))
        except Exception as exc:
            LOG.warning("Could not read %s: %s", CONFIG_FILE, exc)

    return paths


class CoreRegistry:
    def __init__(self, cores_dir: Path | None = None) -> None:
        """Load the core registry.

        cores_dir pins both the search path and the import destination to a
        single directory; it is used by tests and by callers embedding the
        registry. The default instead searches the package's bundled cores
        read-only and imports into a writable directory under the data root,
        because the installed package lives in site-packages.
        """
        if cores_dir is not None:
            self._dir = cores_dir
            self._search_dirs = [cores_dir]
        else:
            self._dir = user_cores_dir()
            self._search_dirs = [BUILTIN_CORES_DIR, self._dir]
        self._cache: dict[str, tuple[CoreManifest, Path]] = {}
        self._reload_lock = threading.Lock()
        self._load_all()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _load_dir(
        self, directory: Path, cache: dict[str, tuple[CoreManifest, Path]]
    ) -> None:
        """Scan one directory for core.json manifests and add them to cache."""
        if not directory.exists():
            return
        for core_dir in sorted(directory.iterdir()):
            manifest_path = core_dir / "core.json"
            if not manifest_path.exists():
                continue
            try:
                manifest = CoreManifest.model_validate(
                    json.loads(manifest_path.read_text(encoding="utf-8"))
                )
                # Reject manifests with unsafe file paths
                for fname in manifest.files:
                    rel = Path(fname)
                    if rel.is_absolute() or ".." in rel.parts or fname.startswith("/"):
                        raise ValueError(f"Unsafe file path: {fname}")
                # Later paths override earlier ones for the same name
                cache[manifest.name] = (manifest, core_dir)
            except Exception as exc:
                LOG.warning("Could not load %s: %s", manifest_path, exc)

    def _load_all(self) -> int:
        # Queries can keep reading the previous snapshot while a reload scans
        # the filesystem. Publish only after all paths have been scanned.
        with self._reload_lock:
            cache: dict[str, tuple[CoreManifest, Path]] = {}
            # Built-in cores first, then imported cores, then extra paths.
            for directory in [*self._search_dirs, *_extra_core_paths()]:
                self._load_dir(directory, cache)
            self._cache = cache
            return len(cache)

    def reload(self) -> dict:
        """Re-scan all core directories and rebuild the cache.

        Call this after modifying config.json, adding cores to disk,
        or changing the USERCORES_PATH environment variable.
        """
        return {
            "success": True,
            "cores_loaded": self._load_all(),
            "message": "Registry reloaded.",
        }

    def _manifest_dict(self, manifest: CoreManifest) -> dict:
        return manifest.model_dump()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def list_cores(self, category: str | None = None) -> list[dict]:
        """Return a summary list of all available IP cores, optionally filtered by category."""
        results = []
        for manifest, core_dir in self._cache.values():
            if category and manifest.category != category:
                continue
            results.append(
                {
                    "name": manifest.name,
                    "version": manifest.version,
                    "category": manifest.category,
                    "description": manifest.description,
                    "tags": manifest.tags,
                    "language": manifest.language,
                    "parameters": list(manifest.parameters.keys()),
                    "path": str(core_dir),
                }
            )
        return results

    def get_core(self, name: str) -> dict:
        """Return the full manifest and HDL source for a named core."""
        entry = self._cache.get(name)
        if entry is None:
            return {
                "error": f"Core '{name}' not found. Use list_ip_cores to see available cores.",
                "error_code": "core_not_found",
            }

        manifest, core_dir = entry
        files: dict[str, str] = {}
        for filename in manifest.files:
            rel = Path(filename)
            if rel.is_absolute() or ".." in rel.parts or filename.startswith("/"):
                return {
                    "error": f"Unsafe file path in core '{name}': {filename}",
                    "error_code": "path_security",
                }
            path = (core_dir / rel).resolve()
            if not path.is_relative_to(core_dir.resolve()):
                return {
                    "error": f"Path traversal in core '{name}': {filename}",
                    "error_code": "path_security",
                }
            if path.exists():
                files[filename] = path.read_text(encoding="utf-8")
            else:
                files[filename] = f"// ERROR: file '{filename}' not found in registry"

        return {
            "manifest": self._manifest_dict(manifest),
            "files": files,
        }

    def import_github_core(
        self,
        owner_repo: str,
        subdir: str = "",
        ref: str = "",
    ) -> dict:
        """Download a GitHub repo and register it as a local core."""
        from fpgazero_mcp.registry.github import import_core

        self._dir.mkdir(parents=True, exist_ok=True)
        result = import_core(
            owner_repo=owner_repo,
            subdir=subdir,
            ref=ref,
            dest_parent=self._dir,
        )
        if result.get("imported"):
            self._load_all()
        return result

    def import_fusesoc_core(self, path: str) -> dict:
        """Import a local CAPI2 .core file. HDL files must be in the same directory."""
        from fpgazero_mcp.registry.fusesoc import load_core_file

        src = Path(path)
        if not src.exists():
            return {"error": f"File not found: {path}", "error_code": "file_not_found"}

        manifest_dict = load_core_file(src)
        if not manifest_dict:
            return {
                "error": f"Could not parse CAPI2 .core file: {path}",
                "error_code": "invalid_input",
            }

        core_name = manifest_dict["name"]
        dest_dir = self._dir / core_name
        dest_dir.mkdir(parents=True, exist_ok=True)

        copied: list[str] = []
        for fname in manifest_dict.get("files", []):
            rel = Path(fname)
            if rel.is_absolute() or rel.drive or ".." in rel.parts:
                return {
                    "error": f"Unsafe file path in core file: {fname}",
                    "error_code": "path_security",
                }
            src_hdl = (src.parent / rel).resolve()
            if not src_hdl.is_relative_to(src.parent.resolve()):
                return {
                    "error": f"Unsafe source path in core file: {fname}",
                    "error_code": "path_security",
                }
            if src_hdl.exists():
                dest_file = (dest_dir / rel).resolve()
                if not dest_file.is_relative_to(dest_dir.resolve()):
                    return {
                        "error": f"Unsafe destination path in core file: {fname}",
                        "error_code": "path_security",
                    }
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                dest_file.write_text(
                    src_hdl.read_text(encoding="utf-8"), encoding="utf-8"
                )
                copied.append(rel.as_posix())

        manifest_dict["files"] = copied or manifest_dict.get("files", [])
        (dest_dir / "core.json").write_text(
            json.dumps(manifest_dict, indent=2), encoding="utf-8"
        )

        self._load_all()
        return {
            "imported": True,
            "core_name": core_name,
            "files_copied": copied,
            "manifest": manifest_dict,
        }

    def generate_ip(
        self,
        name: str,
        parameters: dict | None = None,
        instance_name: str | None = None,
    ) -> dict:
        """Return core HDL files plus a Verilog instantiation snippet with the given parameters."""
        core = self.get_core(name)
        if "error" in core:
            return core

        manifest_data = core["manifest"]
        declared = manifest_data["parameters"]
        overrides = parameters or {}

        # Validate: reject unknown parameter names
        unknown = set(overrides) - set(declared)
        if unknown:
            return {
                "error": f"Unknown parameter(s): {', '.join(sorted(unknown))}. "
                f"Available: {', '.join(sorted(declared))}",
                "error_code": "invalid_input",
            }

        # Merge defaults with overrides, validate types and ranges
        params: dict[str, int | str | bool] = {}
        for k, spec in declared.items():
            val = overrides.get(k, spec["default"])
            ptype = spec["type"]

            if ptype == "integer":
                if isinstance(val, bool) or not isinstance(val, int):
                    return {
                        "error": f"Parameter '{k}' must be an integer, got {type(val).__name__}",
                        "error_code": "invalid_input",
                    }
                if spec.get("minimum") is not None and val < spec["minimum"]:
                    return {
                        "error": f"Parameter '{k}' = {val} is below minimum {spec['minimum']}",
                        "error_code": "invalid_input",
                    }
                if spec.get("maximum") is not None and val > spec["maximum"]:
                    return {
                        "error": f"Parameter '{k}' = {val} exceeds maximum {spec['maximum']}",
                        "error_code": "invalid_input",
                    }
            elif ptype == "boolean":
                if not isinstance(val, (bool, int)):
                    return {
                        "error": f"Parameter '{k}' must be a boolean, got {type(val).__name__}",
                        "error_code": "invalid_input",
                    }
                val = bool(val)
            elif ptype == "string":
                val = str(val)

            params[k] = val

        if instance_name:
            if instance_name in _VERILOG_KEYWORDS:
                return {
                    "error": f"instance_name '{instance_name}' is a Verilog "
                    "keyword; choose another name",
                    "error_code": "invalid_input",
                }
            if not _VERILOG_IDENT.fullmatch(instance_name):
                return {
                    "error": f"instance_name '{instance_name}' is not a Verilog "
                    "identifier (letters, digits, _ and $, not starting with "
                    "a digit or $)",
                    "error_code": "invalid_input",
                }
            inst = instance_name
        else:
            # Registry names may hold characters an identifier cannot
            # (e.g. "uart-lite"), so derive a legal default.
            inst = re.sub(r"[^A-Za-z0-9_$]", "_", name) + "_inst"
            if not re.match(r"[A-Za-z_]", inst):
                inst = "u_" + inst

        # Format values for Verilog
        def _verilog_val(v: int | str | bool) -> str:
            if isinstance(v, bool):
                return "1" if v else "0"
            if isinstance(v, int):
                return str(v)
            escaped = v.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'

        param_lines = [f"        .{k}({_verilog_val(v)})" for k, v in params.items()]
        param_block = ""
        if param_lines:
            param_block = " #(\n" + ",\n".join(param_lines) + "\n    )"

        port_lines = [f"        .{port}({port})" for port in manifest_data["ports"]]
        port_block = "\n" + ",\n".join(port_lines) + "\n    "

        module = manifest_data.get("top_module", name)
        snippet = f"    {module}{param_block} {inst} ({port_block});\n"

        return {
            "manifest": manifest_data,
            "parameters_used": params,
            "instantiation": snippet,
            "files": core["files"],
        }
