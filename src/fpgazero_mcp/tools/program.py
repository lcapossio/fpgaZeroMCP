# SPDX-FileCopyrightText: 2026 Leonardo Capossio (bard0) <hello@bard0.com>
# SPDX-License-Identifier: MIT
"""Flash a bitstream to an FPGA board using iceprog or openFPGALoader."""

from __future__ import annotations

import base64
import re
import subprocess
import tempfile
from pathlib import Path

from fpgazero_mcp.tools.errors import err, TOOL_NOT_FOUND, TIMEOUT, INVALID_INPUT

# Default programmer per target
_DEFAULT_PROGRAMMER = {
    "ice40": "iceprog",
    "ecp5": "openFPGALoader",
    "nexus": "openFPGALoader",
    "gowin": "openFPGALoader",
    "xilinx": "openFPGALoader",
}

_ROUTED_EXTENSIONS = {".asc", ".config", ".fasm", ".json"}
_TEXT_PROGRAMMING_EXTENSIONS = {".svf", ".jed"}
_BINARY_TARGETS = {"ice40", "ecp5", "nexus"}
_XILINX_BIT_HEADER = bytes.fromhex("0009 0ff00ff00ff00ff000 0001 61")
_ASCII_TEXT = re.compile(rb"[\t\r\n\x20-\x7e]+")
_PACKING_REQUIRED = "Pack the routed nextpnr output into a programming bitstream first."
_SNIFF_BYTES = 4096
# First statement of an SVF file (after comments): ecppack --svf starts with
# HDR/TRST/STATE/FREQUENCY-style commands.
_SVF_START = re.compile(
    rb"(?:(?:!|//)[^\n]*\n|\s)*(?:HDR|HIR|TDR|TIR|ENDDR|ENDIR|FREQUENCY|STATE|"
    rb"TRST|SDR|SIR|RUNTEST)\b"
)


def _is_unpacked(head: bytes, target: str, prog: str) -> bool:
    """Whether the first bytes look like routed nextpnr output, not a bitstream.

    The open targets that use binary bitstreams get plain text from nextpnr;
    Gowin's routed output is JSON and its packed .fs is also text, so for
    Gowin only JSON is rejected.
    """
    prefix = head.lstrip()
    return prefix.startswith((b"{", b".comment", b".device")) or bool(
        (target in _BINARY_TARGETS or prog == "iceprog")
        and _ASCII_TEXT.fullmatch(prefix)
    )


def program_fpga(
    target: str,
    bitstream_b64: str = "",
    bitstream_path: str = "",
    programmer: str = "",
    board: str = "",
    timeout: int = 60,
) -> dict:
    """Flash a bitstream to an FPGA.

    Provide either bitstream_b64 (base64-encoded) or bitstream_path (file on disk).
    Routed nextpnr output must be packed before programming.
    programmer: "iceprog", "openFPGALoader", or auto-detect from target.
    board: openFPGALoader board flag (e.g. "ulx3s", "tangnano9k") — optional.
    """
    if not bitstream_b64 and not bitstream_path:
        return err(INVALID_INPUT, "Provide either bitstream_b64 or bitstream_path.")
    if bitstream_b64 and bitstream_path:
        return err(
            INVALID_INPUT, "Provide only one of bitstream_b64 or bitstream_path."
        )

    prog = programmer or _DEFAULT_PROGRAMMER.get(target, "openFPGALoader")

    # Write base64 to a temp file if needed
    tmp_file: str | None = None
    try:
        if bitstream_b64:
            try:
                data = base64.b64decode("".join(bitstream_b64.split()), validate=True)
            except ValueError:
                return err(INVALID_INPUT, "Invalid base64 in bitstream_b64.")
            if not data:
                return err(INVALID_INPUT, "The programming bitstream is empty.")
            # SVF is text by design; openFPGALoader picks the format from
            # the file extension, so it needs a .svf name.
            is_svf = prog != "iceprog" and bool(_SVF_START.match(data[:_SNIFF_BYTES]))
            if not is_svf and _is_unpacked(data[:_SNIFF_BYTES], target, prog):
                return err(INVALID_INPUT, _PACKING_REQUIRED)
            suffix = ".bin"
            if is_svf:
                suffix = ".svf"
            elif target == "gowin":
                suffix = ".fs"
            elif target == "xilinx" and data.startswith(_XILINX_BIT_HEADER):
                suffix = ".bit"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as stream:
                tmp_file = stream.name
                stream.write(data)
            file_path = tmp_file
        else:
            path = Path(bitstream_path)
            if not path.is_file():
                return err(INVALID_INPUT, f"Bitstream file not found: {bitstream_path}")
            if path.suffix.lower() in _ROUTED_EXTENSIONS:
                return err(INVALID_INPUT, _PACKING_REQUIRED)
            # The suffix alone is not enough: routed text copied to a .bin
            # name would otherwise reach the programmer.
            try:
                with open(path, "rb") as stream:
                    head = stream.read(_SNIFF_BYTES)
            except OSError as exc:
                return err(INVALID_INPUT, f"Cannot read bitstream file: {exc}")
            if not head:
                return err(INVALID_INPUT, "The programming bitstream is empty.")
            # SVF and JEDEC files are text by design (ecppack --svf writes
            # one, and openFPGALoader programs both), so only the routed-output
            # signatures, not "is it text", can disqualify them.
            if path.suffix.lower() in _TEXT_PROGRAMMING_EXTENSIONS and (
                prog != "iceprog"
            ):
                unpacked = head.lstrip().startswith((b"{", b".comment", b".device"))
            else:
                unpacked = _is_unpacked(head, target, prog)
            if unpacked:
                return err(INVALID_INPUT, _PACKING_REQUIRED)
            file_path = bitstream_path

        cmd = _build_program_cmd(prog, file_path, board)

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
        except FileNotFoundError:
            return err(TOOL_NOT_FOUND, f"'{prog}' not found. Install OSS CAD Suite.")
        except subprocess.TimeoutExpired:
            return err(TIMEOUT, f"Programming timed out after {timeout} s.")

        return {
            "success": result.returncode == 0,
            "programmer": prog,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    finally:
        if tmp_file:
            Path(tmp_file).unlink(missing_ok=True)


def _build_program_cmd(programmer: str, file_path: str, board: str) -> list[str]:
    if programmer == "iceprog":
        return ["iceprog", file_path]

    # openFPGALoader
    cmd = ["openFPGALoader"]
    if board:
        cmd += ["--board", board]
    cmd.append(file_path)
    return cmd
