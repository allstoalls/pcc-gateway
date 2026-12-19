"""Build a single-event-loop verification provider on Darwin arm64.

Perl and Make configure the checked-in OpenSSL source and generate text.
PCC preprocesses and compiles the C sources, writes the two archives, and
links the provider. The no-threads configuration is for a single caller.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import subprocess
import sys
import tarfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PROVIDER = ROOT / "pcc_gateway/native/openssl_provider.c"
SOURCE = "projects/openssl-3.4.1"
TARGET = "arm64-apple-darwin"
CONFIG = ("darwin64-arm64-cc", "no-asm", "no-shared", "no-threads", "no-tests",
          "no-apps", "no-module", "no-dso", "no-engine", "no-async")
DISABLED = "/usr/bin/false"


def relative(text):
    path = Path(text)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"unexpected build path {text!r}")
    return path


def plan(text):
    """Use the exact source, definitions and member order from the dry run."""
    generated = []
    units = {}
    archives = {"libssl.a": [], "libcrypto.a": []}
    for line in text.splitlines():
        args = shlex.split(line)
        if not args or args[:2] == ["rm", "-f"]:
            continue
        if args[0] == "/usr/bin/perl" and args[-2] == ">":
            generated.append(str(relative(args[-1])))
        elif args[0] == DISABLED and args[-4:-2] == ["-c", "-o"]:
            obj, source = relative(args[-2]), relative(args[-1])
            if obj in units or source.suffix != ".c" or obj.suffix != ".o":
                raise ValueError(f"invalid or duplicate compile target {obj}")
            options = args[1:-4]
            includes = [str(relative(x[2:])) if x != "-I." else "."
                        for x in options if x.startswith("-I")]
            macros = [x for x in options if x.startswith(("-D", "-U"))]
            units[obj] = (source, includes, macros)
        elif args[:2] == [DISABLED, "qc"] and args[2] in archives:
            archives[args[2]].extend(relative(name) for name in args[3:])
        elif (args[0] == DISABLED and len(args) >= 2 and args[1] in archives
              and args[2:] in ([], ["||", "echo", "Never", "mind."])):
            # PCC's archive writer already emits the symbol index.
            continue
        else:
            raise ValueError(f"unknown OpenSSL build step {line[:160]}")
    members = [obj for group in archives.values() for obj in group]
    if (not all(archives.values()) or len(members) != len(set(members))
            or set(members) != set(units)):
        raise ValueError("OpenSSL archives do not cover the exact compiled object set")
    return generated, units, archives


def configure(pcc, directory, revision):
    source = directory / "openssl"
    source.mkdir()
    with (directory / "source.tar").open("wb") as stream:
        subprocess.run(["git", "-C", str(pcc), "archive", revision + ":" + SOURCE],
                       check=True, stdout=stream)
    with tarfile.open(directory / "source.tar") as archive:
        archive.extractall(source, filter="data")
    env = dict(PATH="/usr/bin:/bin", CC=DISABLED, AR=DISABLED, RANLIB=DISABLED,
               HOME=str(directory), LC_ALL="C")

    def generate(*args):
        return subprocess.run(args, cwd=source, env=env, check=True, text=True,
                              stdout=subprocess.PIPE).stdout

    generate("/usr/bin/perl", "Configure", *CONFIG)
    generate("/usr/bin/make", "build_generated")
    text = generate("/usr/bin/make", "-n", "libcrypto.a", "libssl.a")
    (directory / "plan.txt").write_text(text)
    generated, units, archives = plan(text)
    if generated:
        generate("/usr/bin/make", *generated)
    return source, units, archives


def forbid_external(*args, **kwargs):
    raise RuntimeError("external command during owned compilation or linking")


def initialize_worker(pcc, source):
    sys.path.insert(0, str(pcc))
    os.chdir(source)
    os.environ.update(PATH="/nonexistent", CC=DISABLED, AR=DISABLED, LD=DISABLED)


def compile_unit(job):
    source, includes, macros, output = job
    from pcc.backend.owned_object_emit import emit_owned_object
    from pcc.driver.project import TranslationUnit
    from pcc.frontends.c.evaluator.c_evaluator import CEvaluator

    output.parent.mkdir(parents=True, exist_ok=True)
    path = source.resolve()
    with patch("subprocess.Popen", forbid_external):
        compiler = CEvaluator(backend="self", target_triple=TARGET)
        [(name, ir, _, _)] = compiler.compile_translation_units(
            [TranslationUnit(path.name, str(path), path.read_text())],
            use_system_cpp=False, use_compile_cache=False, frontend_opt_level=0,
            include_dirs=[str(Path(item).resolve()) for item in includes], cpp_args=macros,
        )
        data = emit_owned_object(ir, TARGET)
        with output.open("xb") as stream:
            stream.write(data)
    return name, hashlib.sha256(data).hexdigest()


def link(directory, objects, archives):
    from pcc.backend.ar_writer import write_archive
    from pcc.backend.macho_exec import prepare_executable_object, _libsystem_exports_symbol
    from pcc.backend.macho_shared import link_shared_library

    payloads = []
    for name, members in archives.items():
        data = write_archive([(m.name, (objects / m).read_bytes()) for m in members])
        (directory / name).write_bytes(data)
        payloads.append(data)
    merged = prepare_executable_object(
        [(objects / "provider.o").read_bytes()], archives=payloads, _relinked=True
    )
    missing = [s.name for s in merged.symbols
               if not s.section_index and not _libsystem_exports_symbol(s.name)]
    if missing:
        raise ValueError(f"unresolved provider symbols: {missing[:20]}")
    return link_shared_library(
        [merged], target=TARGET, identity=hashlib.sha256(merged.to_macho()).hexdigest(),
        export_symbols=("_pcc_tls_provider_v1_call",),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pcc", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=6)
    args = parser.parse_args()
    if sys.platform != "darwin" or platform.machine() != "arm64":
        parser.error("this verification provider requires macOS arm64")
    directory = args.out.resolve()
    directory.mkdir(parents=True)
    pcc = args.pcc.resolve()
    sys.path.insert(0, str(pcc))
    revision = subprocess.check_output(["git", "-C", str(pcc), "rev-parse", "HEAD"],
                                       text=True).strip()
    source, units, archives = configure(pcc, directory, revision)
    objects = directory / "objects"
    jobs = [(path, includes, macros, objects / name)
            for name, (path, includes, macros) in units.items()]
    jobs.append((PROVIDER, ["include"], [], objects / "provider.o"))
    print(f"Compiling {len(jobs)} translation units", flush=True)
    with ProcessPoolExecutor(args.jobs, initializer=initialize_worker,
                             initargs=(pcc, source)) as pool:
        with (directory / "objects.jsonl").open("x") as log:
            for count, (name, digest) in enumerate(pool.map(compile_unit, jobs), 1):
                print(json.dumps({"name": name, "sha256": digest}), file=log, flush=True)
                if count % 100 == 0:
                    print(f"Compiled {count} of {len(jobs)}", flush=True)
    with patch("subprocess.Popen", forbid_external):
        image = link(directory, objects, archives)
    output = directory / "libpcc_tls_openssl.dylib"
    output.write_bytes(image)
    receipt = {"compiler": "pcc0/self", "pcc": revision, "target": TARGET,
               "config": CONFIG, "source": SOURCE, "units": len(jobs),
               "archives": {name: len(items) for name, items in archives.items()},
               "provider_source_sha256": hashlib.sha256(PROVIDER.read_bytes()).hexdigest(),
               "sha256": hashlib.sha256(image).hexdigest()}
    (directory / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
