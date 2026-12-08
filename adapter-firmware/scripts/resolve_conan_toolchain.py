#!/usr/bin/env python3
# Copyright 2026 Khalil Estell and the libhal contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Regenerate .vscode/c_cpp_properties.json and the debug config's gdbPath in
.vscode/launch.json from Conan's own generated build output.

Conan 2's local package cache (~/.conan2/p/...) uses short, non-deterministic
per-package hash folder names. Those hashes are stable only until a
`conan cache clean` / package re-download, so hand-pasting one into
launch.json rots the moment that happens. Conan already writes the correct,
current absolute paths into every build's own
`generators/conan_toolchain.cmake` (CMAKE_PROGRAM_PATH) -- this script reads
that file instead of guessing, so it stays correct across cache rebuilds and
across switching this project between toolchain versions/variants.

Run this any time after `conan install`/`conan build` (build type/profile
changed, or the Conan cache was cleaned) via the "Resolve Conan Toolchain"
VSCode task, or directly:

    python3 scripts/resolve_conan_toolchain.py
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BUILD_DIR = PROJECT_ROOT / "build" / "stm32f103c8" / "MinSizeRel"

# This project's own build tool_requires an LLVM toolchain (via the profile),
# which does not ship a debugger for the ARM Cortex-M ("arm-embedded")
# variant -- only clang/lld/binutils. Debugging still works fine against
# clang-built ELF+DWARF output, so the GDB used here comes from a different
# Conan package than the one used to compile.
GDB_TOOLCHAIN_RECIPE = "multiarch-gnu-toolchain"
GDB_VARIANT_CONF = "user.multiarch-gnu-toolchain:variant"
GDB_VARIANT = "arm-none-eabi"
GDB_BINARY_NAME = "arm-none-eabi-gdb"

# pyOCD's target pack has no dedicated stm32f103c8 entry; stm32f103rc is the
# confirmed-working target for this chip (per user's own working command:
# `pyocd gdbserver --target=stm32f103rc --semihost -Osemihost_console_type=True`).
PYOCD_TARGET = "stm32f103rc"
# cortex-debug's "device" field is NOT translated into pyOCD's --target for
# the pyocd servertype (verified: the actual `pyocd gdbserver` command line
# it launches omits --target entirely) -- pyOCD then silently falls back to
# the generic "cortex_m" target, which has no flash algorithm, so any load
# fails. --target must be passed explicitly here instead.
# pyOCD's default erase mode is per-sector, which isn't sufficient for this
# chip -- a full chip erase is required before programming.
PYOCD_SERVER_ARGS = [
    f"--target={PYOCD_TARGET}", "--erase=chip",
    "--semihost", "-Osemihost_console_type=True",
]


def parse_cmake_list_prepend(text: str, variable: str) -> list[str]:
    """Collect every path from `list(PREPEND <variable> "a" "b" ...)` calls."""
    pattern = re.compile(
        r"list\(PREPEND\s+" + re.escape(variable) + r"\s+(.*?)\)", re.DOTALL
    )
    paths: list[str] = []
    for match in pattern.finditer(text):
        paths.extend(re.findall(r'"([^"]*)"', match.group(1)))
    return paths


def parse_cmake_set(text: str, variable: str) -> str | None:
    matches = re.findall(
        r'set\(' + re.escape(variable) + r'\s+"?([^")\s]+)"?\)', text
    )
    return matches[-1] if matches else None


def find_toolchain_bin_dir(program_paths: list[str], compiler_name: str) -> Path:
    for candidate in program_paths:
        candidate_path = Path(candidate)
        if (candidate_path / compiler_name).exists():
            return candidate_path
    raise RuntimeError(
        f"Could not find '{compiler_name}' in any of the CMAKE_PROGRAM_PATH "
        f"entries recorded in conan_toolchain.cmake:\n  "
        + "\n  ".join(program_paths)
    )


def resolve_gdb_path() -> str | None:
    """Resolve arm-none-eabi-gdb via `conan cache path`, not a hardcoded hash.

    Looks for the newest cached `multiarch-gnu-toolchain` package built with
    the `arm-none-eabi` variant, then asks Conan for its *current* cache
    folder -- the one thing that's guaranteed to stay correct even after the
    hash-named cache directory gets regenerated.
    """
    try:
        listing = subprocess.run(
            ["conan", "list", f"{GDB_TOOLCHAIN_RECIPE}/*:*", "--format=json"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        print(f"warning: could not query Conan cache for gdb: {error}",
              file=sys.stderr)
        return None

    data = json.loads(listing.stdout)
    candidates: list[tuple[str, str, str]] = []  # (version, rrev, package_id)
    cache = data.get("Local Cache", {})
    # Top-level keys are full refs, e.g. "multiarch-gnu-toolchain/15", not
    # nested under the bare recipe name.
    for ref, ref_data in cache.items():
        name, _, version = ref.partition("/")
        if name != GDB_TOOLCHAIN_RECIPE:
            continue
        for rrev, rrev_data in ref_data.get("revisions", {}).items():
            for package_id, package_data in rrev_data.get("packages", {}).items():
                variant = (
                    package_data.get("info", {})
                    .get("conf", {})
                    .get(GDB_VARIANT_CONF)
                )
                if variant == GDB_VARIANT:
                    candidates.append((version, rrev, package_id))

    if not candidates:
        print(
            f"warning: no cached '{GDB_TOOLCHAIN_RECIPE}' package with "
            f"variant '{GDB_VARIANT}' found. Install one, e.g.:\n"
            f"  conan install --tool-requires={GDB_TOOLCHAIN_RECIPE}/[*] "
            f"-pr:h hal/mcu/stm32f103c8 -pr:b default --build=missing",
            file=sys.stderr,
        )
        return None

    # Prefer the highest version string (plain lexicographic is good enough
    # for the "14" vs "15" style versions this recipe uses today).
    version, rrev, package_id = sorted(candidates, key=lambda c: c[0])[-1]
    ref = f"{GDB_TOOLCHAIN_RECIPE}/{version}#{rrev}:{package_id}"

    cache_path = subprocess.run(
        ["conan", "cache", "path", ref],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    gdb_path = Path(cache_path) / "bin" / GDB_BINARY_NAME
    if not gdb_path.exists():
        print(f"warning: resolved {ref} but {gdb_path} does not exist",
              file=sys.stderr)
        return None
    return str(gdb_path)


def write_c_cpp_properties(vscode_dir: Path, compiler_path: Path,
                            include_paths: list[str], cxx_standard: str) -> None:
    path = vscode_dir / "c_cpp_properties.json"
    config = {
        "configurations": [
            {
                "name": "Conan (stm32f103c8, MinSizeRel)",
                "compilerPath": str(compiler_path),
                "cStandard": "c17",
                "cppStandard": f"c++{cxx_standard}",
                "intelliSenseMode": "clang-arm",
                "includePath": [
                    "${workspaceFolder}/include/**",
                    "${workspaceFolder}/src/**",
                    "${workspaceFolder}/platforms/**",
                    *include_paths,
                ],
                "defines": [],
            }
        ],
        "version": 4,
    }
    path.write_text(json.dumps(config, indent=2) + "\n")
    print(f"wrote {path}")


def write_launch_json(vscode_dir: Path, elf_path: Path, gdb_path: str | None) -> None:
    """Create or update the "Debug (pyOCD)" launch config.

    Only the fields this script can actually derive from Conan (gdbPath,
    executable) are overwritten on an existing config -- everything else
    (device, serverArgs, interface, ...) is left as the user last set it,
    so re-running this after a cache change doesn't clobber hand-tuned
    debug settings.
    """
    path = vscode_dir / "launch.json"
    config_name = "Debug (pyOCD)"

    if path.exists():
        existing = json.loads(path.read_text())
    else:
        existing = {"version": "0.2.0", "configurations": []}

    configurations = existing.get("configurations", [])
    debug_config = next(
        (c for c in configurations if c.get("name") == config_name), None
    )
    if debug_config is None:
        debug_config = {
            "name": config_name,
            "cwd": "${workspaceFolder}",
            "request": "launch",
            "type": "cortex-debug",
            "servertype": "pyocd",
            "device": PYOCD_TARGET,
            "serverArgs": PYOCD_SERVER_ARGS,
            "interface": "swd",
            "runToEntryPoint": "main",
            "preLaunchTask": "Resolve Conan Toolchain",
            # Skip sourcing ~/.gdbinit -- this GDB build has no Python
            # scripting support, and a Python-scripting .gdbinit (e.g. from
            # GEF/pwndbg) errors out on every launch otherwise.
            "debuggerArgs": ["-nx"],
        }
        configurations.append(debug_config)

    # Don't clobber a deliberate ${input:...} picker (e.g. Command Variable's
    # file-pickFile) with the auto-derived single-elf path.
    if not str(debug_config.get("executable", "")).startswith("${input:"):
        debug_config["executable"] = str(elf_path)
    debug_config.pop("_comment", None)
    if gdb_path:
        debug_config["gdbPath"] = gdb_path
    else:
        debug_config["_comment"] = (
            "gdbPath could not be auto-resolved -- see warnings from "
            "resolve_conan_toolchain.py. Set it manually or re-run the task "
            "once multiarch-gnu-toolchain (arm-none-eabi) is in the cache."
        )

    existing["configurations"] = configurations
    path.write_text(json.dumps(existing, indent=2) + "\n")
    print(f"wrote {path}")


def write_tasks_json(vscode_dir: Path) -> None:
    path = vscode_dir / "tasks.json"
    task = {
        "label": "Resolve Conan Toolchain",
        "type": "shell",
        "command": "python3",
        "args": ["${workspaceFolder}/scripts/resolve_conan_toolchain.py"],
        "problemMatcher": [],
        "presentation": {"reveal": "silent"},
    }

    if path.exists():
        existing = json.loads(path.read_text())
    else:
        existing = {"version": "2.0.0", "tasks": []}

    tasks = [t for t in existing.get("tasks", []) if t.get("label") != task["label"]]
    tasks.append(task)
    existing["tasks"] = tasks

    path.write_text(json.dumps(existing, indent=2) + "\n")
    print(f"wrote {path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--build-dir", type=Path, default=DEFAULT_BUILD_DIR,
        help="Conan/CMake build directory containing generators/conan_toolchain.cmake",
    )
    args = parser.parse_args()

    toolchain_file = args.build_dir / "generators" / "conan_toolchain.cmake"
    if not toolchain_file.exists():
        print(f"error: {toolchain_file} not found -- run `conan build .` first",
              file=sys.stderr)
        return 1

    text = toolchain_file.read_text()

    cxx_compiler = parse_cmake_set(text, "CMAKE_CXX_COMPILER")
    if not cxx_compiler:
        print("error: could not find CMAKE_CXX_COMPILER in toolchain file",
              file=sys.stderr)
        return 1

    program_paths = parse_cmake_list_prepend(text, "CMAKE_PROGRAM_PATH")
    include_paths = parse_cmake_list_prepend(text, "CMAKE_INCLUDE_PATH")
    cxx_standard = parse_cmake_set(text, "CMAKE_CXX_STANDARD") or "23"

    toolchain_bin_dir = find_toolchain_bin_dir(program_paths, cxx_compiler)
    compiler_path = toolchain_bin_dir / cxx_compiler
    print(f"resolved compiler: {compiler_path}")

    gdb_path = resolve_gdb_path()
    if gdb_path:
        print(f"resolved gdb: {gdb_path}")

    vscode_dir = PROJECT_ROOT / ".vscode"
    vscode_dir.mkdir(exist_ok=True)

    write_c_cpp_properties(vscode_dir, compiler_path, include_paths, cxx_standard)

    elf_path = Path("${workspaceFolder}") / args.build_dir.relative_to(PROJECT_ROOT) / "app.elf"
    write_launch_json(vscode_dir, elf_path, gdb_path)
    write_tasks_json(vscode_dir)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
