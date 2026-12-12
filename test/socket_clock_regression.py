#!/usr/bin/env python3
"""Linux socket timeout regression, without privileges or changing host time.

Builds current product kselector.c/krbtree.c in a temporary directory. Only the
fixture gets LD_PRELOAD. Python's monotonic clock and fixture CLOCK_MONOTONIC are
independent oracles. No Python assert: checks must survive python -O / NDEBUG.

CMake supplies the compiler, the generated kasync_config.h directory and the
platform libraries its own checks found (rt/pthread).

--selector-source is a historical-comparison entry point ONLY: it replays a
pre-fix export to show the same cases fail, and is never an acceptance or CI
parameter. Leave it unset (the default) so the run compiles the working tree;
passing it to CTest would test the wrong revision.
"""
import argparse
import os
from pathlib import Path
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read_arm(stream, result):
    try:
        result.put(stream.readline())
    except Exception as exc:
        result.put(exc)


def run_case(fixture, preload, directory, mode, offset):
    control = directory / "control"
    control.write_bytes(struct.pack("=q", 0))
    env = os.environ.copy()
    env["LD_PRELOAD"] = str(preload)
    env["KANGLE_CLOCK_CONTROL"] = str(control)
    process = subprocess.Popen(
        [str(fixture), mode, str(offset)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    lines = []
    reader = None
    try:
        # A bounded handshake also catches constructor/linker failures. Do not
        # mutate the control file until the product has armed its real queue.
        deadline = time.monotonic() + 5
        while True:
            result = queue.Queue()
            reader = threading.Thread(target=read_arm, args=(process.stdout, result), daemon=True)
            reader.start()
            line = result.get(timeout=max(0.01, deadline - time.monotonic()))
            require(isinstance(line, str) and line, "fixture exited before ARM")
            lines.append(line)
            if line.startswith("ARM "):
                break
            require(time.monotonic() < deadline, "ARM handshake timed out")
        # Jump 100ms after ARM, well before the nominal 700ms deadline.
        time.sleep(0.1)
        with control.open("r+b", buffering=0) as handle:
            handle.write(struct.pack("=q", offset))
        released = time.monotonic()
        process.stdin.write("G")
        process.stdin.flush()
        out, err = process.communicate(timeout=6)
        transcript = "".join(lines) + out
        print("CASE mode={} offset_us={}\n{}{}".format(mode, offset, transcript, err), flush=True)
        require(process.returncode == 0, "fixture failed with status {}".format(process.returncode))
        require("PROBE offset_us={}".format(offset) in out, "missing post-ARM hook verification")
        match = re.search(r"HOOK_CALLS=(\d+)", err)
        require(match and int(match.group(1)) > 2, "gettimeofday hook was not exercised")
        if offset:
            require("APPLIED offset_us={}".format(offset) in err, "jump was not applied")
        require(time.monotonic() - released < 4, "controller monotonic deadline exceeded")
        require("CALLBACK " in out if mode == "callback" else "EOF " in out,
                "missing product timeout/EOF result")
    except Exception as exc:
        if process.poll() is None:
            process.kill()
        out, err = process.communicate()
        # Keep the original failure (read timeout, assertion, ...) visible: a
        # transcript alone does not say why, e.g. the ARM handshake timed out.
        raise RuntimeError("{!r} for mode={} offset={}\n{}{}{}".format(
            exc, mode, offset, "".join(lines), out, err)) from exc
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if reader is not None:
            reader.join(timeout=1)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--cc", required=True)
    parser.add_argument("--include", action="append", default=[])
    # CMake passes the libraries its own platform checks selected (rt/pthread);
    # the fixture must not guess them.
    parser.add_argument("--link-library", action="append", default=[])
    # Historical comparison only (reproducing the pre-fix failure); CTest never
    # passes this, so an acceptance run always compiles the working tree.
    parser.add_argument("--selector-source", type=Path)
    args = parser.parse_args()
    require(sys.platform.startswith("linux"), "LD_PRELOAD regression requires Linux")
    source = args.source.resolve()
    selector_source = args.selector_source or source / "kasync/src/kselector.c"
    with tempfile.TemporaryDirectory(prefix="kangle-socket-clock-") as tmp:
        directory = Path(tmp)
        fixture, preload = directory / "fixture", directory / "clock.so"
        includes = ["-I" + str(Path(path).resolve()) for path in args.include]
        # Include the current working-tree headers, never a copied baseline.
        includes += ["-I" + str(source / "kasync/include"),
                     "-I" + str(source / "kasync/fcontext/src")]
        libraries = ["-l" + name for name in args.link_library]
        commands = [
            [args.cc, "-std=gnu99", "-O2", "-DNDEBUG", "-ffunction-sections", "-fdata-sections"]
            + includes + [str(source / "test/socket_clock_fixture.c"),
                          str(selector_source.resolve()),
                          str(source / "kasync/src/krbtree.c"),
                          "-Wl,--gc-sections", "-o", str(fixture)] + libraries,
            [args.cc, "-std=gnu99", "-O2", "-fPIC", "-shared",
             str(source / "test/socket_clock_preload.c"), "-o", str(preload)],
        ]
        for command in commands:
            print("BUILD", " ".join(command), flush=True)
            subprocess.run(command, check=True, timeout=60)
        failures = []
        for mode in ("rw", "tmo", "callback", "ready"):
            for offset in (0, 30000000, -30000000):
                try:
                    run_case(fixture, preload, directory, mode, offset)
                except Exception as exc:
                    failures.append(str(exc))
        require(not failures, "\n".join(failures))
        print("PASS: 12 real selector/socket cases; checks enabled with NDEBUG", flush=True)


if __name__ == "__main__":
    main()
