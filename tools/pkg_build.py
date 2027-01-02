#!/usr/bin/env python3
"""Fetch the source of a package others publish, and build it twice.

`res/PACKAGE_REPOSITORY.md` §9 is the design. This is the half of the
publishing jobs that runs other people's code, so it stands alone: one file,
the standard library, nothing of kore's beside it. A build script can write
what it finds into the module it makes, and the module is public. The other
half, `tools/pkg_release.py`, packs and signs and never runs any of it.

    pkg_build.py plan    <repository> [--index <index>] [--before <repository>]
    pkg_build.py plan    <kore> --released <tags>
    pkg_build.py given   --with <builder>
    pkg_build.py toolchain --with <builder> --out <dir> [--given <dir>]
    pkg_build.py fetch   --recipe <package.toml> --toolchain <dir> --out <source.tar>
                         [--checkout <kore>]
    pkg_build.py build   --recipe <package.toml> --toolchain <dir>
                         --source <source.tar> --sha256 <hex>
                         --as first|second --out <dir>
    pkg_build.py compare <first> <second> --out <dir>

**plan** reads every description in a checkout of the packages repository and
says what is to be built: each version the source's list does not have yet.
`--before` is the checkout a change starts from, and a change that no release
could follow is refused there, before anyone reviews it. With `--released`, the
checkout is Kore's own, and what is planned is the packages of ours that no tag
of that file names yet.

**toolchain** has the network too, and installs the builder's compiler from its
publisher's archives, each checked by the digest this file has of it. One that
is not public is taken from the folder `--given`, and checked all the same.
**given** says which those are, each by the release it is in.

**fetch** has the network and runs nothing of the source's. It takes the one
commit the recipe names, file by file as git holds them (no attribute, filter
or hook changes a byte), and every crate or Dart package its lock names, which
cargo and pub check by the lock's digests. All of it goes into one archive that comes out the
same from any machine, and its SHA-256 is what the two builders are given. One
of ours is taken from the commit `--checkout` is at: its folder, and the paths
its recipe names beside it, and nothing else of Kore.

**build** has the source and no network. It starts as root to make a room with
no network, no other process and no privilege, and gives root up before
anything of the source's runs: a build script or a procedural macro is a
program like any other. The room is always at the same path, since a module may
hold the path it was built at. What may differ between two machines does differ
between `first` and `second`: the file mode mask, the time zone, the language,
the host's name and how many jobs run at once.

**compare** takes two builds' programs. A byte that differs stops the release.

**What is built** is WebAssembly modules from Rust, or one native program from a
Flutter application (`res/FLUTTER_PACKAGES.md` §6). The second is linked with a
kit that holds the engine, so nothing of Kore's own is compiled for it here.

**A source's own cargo and rustup settings are not used**
(`.cargo/config.toml`, `rust-toolchain.toml`). The builder's are, and they are
the same for everyone.
"""
from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import fcntl
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from typing import BinaryIO, ClassVar


class BuildError(Exception):
    """A refusal, in words, for the person publishing."""


# ── The recipe: `packages/<name>/package.toml` ──────────────────────────────

# `kore_abi::pkg`'s rules for what goes into a package, restated because this
# file stands alone. `tools/test_pkg_build.py` holds them, and the register's
# below, to `pack_pkg.py`'s.
NAME = re.compile(r"[a-z0-9][a-z0-9._+-]{0,31}")
VERSION = re.compile(r"(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})")
TARGET = re.compile(r"any|x86_64(-v[34])?|aarch64(-v2)?")
LICENCE = re.compile(r"(?=.*[A-Za-z0-9])[A-Za-z0-9.+:()-]+( [A-Za-z0-9.+:()-]+)*")
URL = re.compile(r"https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?(/[A-Za-z0-9\-._~/:@%!$&+,;=?]*)?")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
REASON = re.compile(r"[!-~]+( [!-~]+)*")
WORD = re.compile(r"[a-z][a-z0-9-]{0,31}")
# A cargo package or binary.
CRATE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}")
BLAKE3 = re.compile(r"[0-9a-f]{64}")
MAX_URL_BYTES = 192
MAX_REASON_BYTES = 80
MAX_LICENCE_BYTES = 64


@dataclass(frozen=True)
class Builder:
    """One way of building, which we maintain: a compiler, and each archive it
    is installed from by its SHA-256. A new compiler is a new builder's name
    only if what it builds is meant to be the same as before."""
    toolchain: str
    archives: tuple[tuple[str, str], ...]
    # Whether only what is described in Kore may use it.
    ours: bool = False

    # What a program of it is: the packer's word for one, how its file begins
    # and ends, and the machine it is for.
    kind: ClassVar[str]
    suffix: ClassVar[str]
    magic: ClassVar[bytes]
    noun: ClassVar[str]
    machine: ClassVar[str]

    @property
    def compiler(self) -> str:
        """What a person who reads the report knows it by."""
        raise NotImplementedError

    def address(self, archive: str) -> str | None:
        """Where an archive is public, or `None` for one that is given."""
        raise NotImplementedError

    def place(self, archive: str, parts: Path, out: Path) -> None:
        """Put what an archive held, in `parts`, where it goes in `out`."""
        raise NotImplementedError

    def settle(self, out: Path) -> None:
        """Make `out`, with every archive in its place, ready for a room that
        may only read it."""

    def gather(self, recipe: Recipe, toolchain: Path, source: Path, vendor: Path, home: Path,
               environment: dict[str, str]) -> bytes:
        """With the network: what the source's lock names into `vendor`, and
        what the build is to be told of it."""
        raise NotImplementedError

    def environment(self, toolchain: Path) -> dict[str, str]:
        return {}

    def command(self, recipe: Recipe, module: Module, toolchain: Path, jobs: int) -> list[str]:
        """What builds one program, alone in the room."""
        raise NotImplementedError

    def made(self, module: Module) -> str:
        """Where in the room that leaves it."""
        raise NotImplementedError

    def tests(self, toolchain: Path) -> list[str] | None:
        """What runs the tests in the source, alone in the room a program of it
        was built in, if this way of building has any to run."""
        return None


@dataclass(frozen=True)
class Cargo(Builder):
    """Rust into WebAssembly components."""
    target: str = "wasm32-wasip2"

    kind, suffix, magic, noun, machine = "wasm", ".wasm", b"\0asm\x0d\0\x01\0", "a WebAssembly component", "any"

    @property
    def compiler(self) -> str:
        return f"Rust {self.toolchain}"

    def address(self, archive: str) -> str:
        return f"{RUST}/{archive}"

    def place(self, archive: str, parts: Path, out: Path) -> None:
        """An archive is one folder of components, each with its files where
        they go."""
        (whole,) = parts.iterdir()
        for part in (whole / "components").read_text().split():
            shutil.copytree(whole / part, out, symlinks=True, dirs_exist_ok=True)

    def gather(self, recipe: Recipe, toolchain: Path, source: Path, vendor: Path, home: Path,
               environment: dict[str, str]) -> bytes:
        needs(source / recipe.directory, recipe, "Cargo.toml", "Cargo.lock")
        said = run([cargo(toolchain), "vendor", "--locked", "--versioned-dirs", "--manifest-path",
                    str(source / recipe.directory / "Cargo.toml"), str(vendor)],
                   "the source's crates could not be fetched", cwd=home,
                   env=environment | {"CARGO_HOME": str(home / "cargo"), "RUSTC": str(toolchain / "bin/rustc")})
        return said.decode().replace(str(vendor), VENDOR).encode()

    def environment(self, toolchain: Path) -> dict[str, str]:
        return {"PATH": f"{toolchain}/bin:/usr/bin:/bin", "CARGO_HOME": f"{ROOM}/home/cargo",
                "CARGO_TARGET_DIR": f"{ROOM}/target", "CARGO_NET_OFFLINE": "true", "CARGO_TERM_COLOR": "never",
                "CARGO_INCREMENTAL": "0"}

    def command(self, recipe: Recipe, module: Module, toolchain: Path, jobs: int) -> list[str]:
        return [cargo(toolchain), "build", "--release", "--locked", "--offline", "--jobs", str(jobs),
                "--target", self.target, "--manifest-path", f"{ROOM}/source/{recipe.directory}/Cargo.toml",
                "--package", module.package, "--bin", module.binary]

    def made(self, module: Module) -> str:
        return f"target/{self.target}/release/{module.binary}.wasm"


KIT = "flutter-kit.tar"


@dataclass(frozen=True)
class Flutter(Builder):
    """One Flutter application into one native program, with the kit that
    `tools/flutter/kit.py` makes."""
    kind, suffix, magic, noun, machine = "app", ".elf", b"\x7fELF\x02\x01", "an x86-64 program", "x86_64-v3"

    # What every program of it asks for. The first three are lent, and the
    # last is granted, so a person is told why.
    NEEDS: ClassVar[dict[str, str]] = {
        "heap": "", "channels": "", "filesystem": "", "engine-memory": "draws its window with it"}

    @property
    def compiler(self) -> str:
        return f"Flutter {self.toolchain} and the kit {dict(self.archives)[KIT][:12]}"

    def address(self, archive: str) -> str | None:
        return None if archive == KIT else archive

    def place(self, archive: str, parts: Path, out: Path) -> None:
        if archive != KIT:
            (whole,) = parts.iterdir()
            whole.rename(out / whole.name.split("-")[0])
            return
        parts.rename(out / "kit")
        said = json.loads((out / "kit/kit.json").read_text())
        release = dict(self.archives).get(said["release"]["url"])
        if said["format"] != 1 or release != said["release"]["sha256"]:
            raise BuildError(f"{KIT}: was made for {said['release']['url']}, or by another tool")

    def settle(self, out: Path) -> None:
        # Flutter's tool is a Dart program too, and would fetch its own packages
        # before it does anything else. The release has them with it.
        flutter, kept = out / "flutter", out / "flutter/.pub-preload-cache"
        dart, failed = str(flutter / "bin/cache/dart-sdk/bin/dart"), "Flutter's own packages could not be put in their place"
        with tempfile.TemporaryDirectory(prefix="kore-home-", dir=out.parent) as home:
            environment = {"PATH": "/usr/bin:/bin", "HOME": home, "PUB_CACHE": str(out / "pub"), "FLUTTER_ROOT": str(flutter)}
            run([dart, "pub", "cache", "preload", *map(str, sorted(kept.iterdir()))], failed, env=environment)
            run([dart, "pub", "get", "--offline", "--enforce-lockfile"], failed, cwd=flutter / "packages/flutter_tools",
                env=environment)
        # Pub makes a package's folder its owner's alone, and the room's user is
        # someone else.
        for package in (out / "pub/hosted/pub.dev").iterdir():
            package.chmod(0o755)
        shutil.rmtree(kept)

    def gather(self, recipe: Recipe, toolchain: Path, source: Path, vendor: Path, home: Path,
               environment: dict[str, str]) -> bytes:
        folder = source / recipe.directory
        needs(folder, recipe, "pubspec.yaml", "pubspec.lock")
        # A program writes this file, each package by the same lines.
        lock = (folder / "pubspec.lock").read_text()
        kinds = set(re.findall(r"(?m)^    source: (.*)$", lock)) - {"hosted", "sdk", "path"}
        hosts = set(re.findall(r"(?m)^      url: (.*)$", lock)) - {'"https://pub.dev"'}
        if kinds or hosts:
            raise BuildError(f"{recipe.directory}/pubspec.lock: takes a package from {', '.join(sorted(kinds | hosts))}: "
                             "one is pub.dev's, Flutter's own, or in the source")
        cache = home / "pub"
        run([str(toolchain / "flutter/bin/cache/dart-sdk/bin/dart"), "pub", "get", "--enforce-lockfile"],
            "the source's Dart packages could not be fetched", cwd=folder,
            env=environment | {"PUB_CACHE": str(cache), "FLUTTER_ROOT": str(toolchain / "flutter")})
        # Its packages by name and version, and the digest it had of each. What
        # else is there says when it was asked.
        for kept in ("hosted/pub.dev", "hosted-hashes/pub.dev"):
            for found in sorted((cache / kept).glob("[!.]*")):
                (vendor / kept).mkdir(parents=True, exist_ok=True)
                found.rename(vendor / kept / found.name)
        return b""

    def environment(self, toolchain: Path) -> dict[str, str]:
        return {"PATH": "/usr/bin:/bin", "PUB_CACHE": f"{ROOM}/target/pub", "FLUTTER_ROOT": f"{ROOM}/target/flutter",
                "FLUTTER_ALREADY_LOCKED": "true", "FLUTTER_SUPPRESS_ANALYTICS": "true", "CI": "true",
                "ZIG_GLOBAL_CACHE_DIR": f"{ROOM}/tmp/zig", "ZIG_LOCAL_CACHE_DIR": f"{ROOM}/tmp/zig"}

    def command(self, recipe: Recipe, module: Module, toolchain: Path, jobs: int) -> list[str]:
        return [sys.executable, "-I", f"{ROOM}/builder.py", "flutter", "--directory", recipe.directory,
                "--word", module.word, "--toolchain", str(toolchain)]

    def made(self, module: Module) -> str:
        return f"target/out/{module.word}"

    def tests(self, toolchain: Path) -> list[str]:
        return [sys.executable, "-I", f"{ROOM}/builder.py", "flutter-tests"]


def needs(folder: Path, recipe: Recipe, *files: str) -> None:
    for wanted in files:
        if not (folder / wanted).is_file():
            raise BuildError(f"the source has no {recipe.directory}/{wanted}: "
                             "a package is built from what its lock names")


BUILDERS: dict[str, Builder] = {
    # From `channel-rust-1.101.0.toml`, whose SHA-256 is
    # b750ac42a1da37e4f7cb272b27926dccfd7832a5c502ec5706a4bb9c6e1f441f.
    "cargo-wasm": Cargo(
        toolchain="1.101.0",
        archives=(
            ("2026-12-24/rustc-1.101.0-x86_64-unknown-linux-gnu.tar.xz",
             "e4b015cbd2cc8abd44ab79e97f813e9f6053069ef1cb3093829d2f25e1a6baed"),
            ("2026-12-24/cargo-1.101.0-x86_64-unknown-linux-gnu.tar.xz",
             "3e345d27736d3fd84da125f6d9023c493bceaa3a8a6d5007cb3988a28fbca20e"),
            ("2026-12-24/rust-std-1.101.0-x86_64-unknown-linux-gnu.tar.xz",
             "6114df92459b012144a6cdefd7779549344a115cb145d55541a51cba7719b3b4"),
            ("2026-12-24/rust-std-1.101.0-wasm32-wasip2.tar.xz",
             "770077f904cdcb0b10b07d5906c892547c220b540695f5a5563263e24de94c50"),
        ),
    ),
    # The compiler of `rust-toolchain.toml`, since Kore's crates use what only a
    # nightly has. It moves when that does. From `channel-rust-nightly.toml` of
    # its day, whose SHA-256 is
    # 24adc44abbb05b78c75b95bb57537c87a4acb52afd740b1e008f3c9e15397023.
    "kore-wasm": Cargo(
        toolchain="nightly-2026-09-24",
        archives=(
            ("2026-09-24/rustc-nightly-x86_64-unknown-linux-gnu.tar.xz",
             "e1b906d180380f6c10d88c9f7490b7041e230eb2fe23c04e749899ca53c25493"),
            ("2026-09-24/cargo-nightly-x86_64-unknown-linux-gnu.tar.xz",
             "07b380f9015f6de87d770bddfa44dae020fb722d8d60ae243c68cac0b653160c"),
            ("2026-09-24/rust-std-nightly-x86_64-unknown-linux-gnu.tar.xz",
             "c81134774722a441f07a390e6666a0abb154afc8b9d218152c27aeb14db4db8b"),
            ("2026-09-24/rust-std-nightly-wasm32-wasip2.tar.xz",
             "d9e38b66894e850fa2f5f0dbe80420b4a7ac169f2b872b8fa96fb33908f9eedf"),
        ),
        ours=True,
    ),
    # Flutter and Zig as `tools/flutter/kit.toml` pins them, and the kit that
    # `flutter-kit.yml` made of it, which is in MicroPerceptron/kore-package-tools.
    "kore-flutter": Flutter(
        toolchain="3.50.3",
        archives=(
            ("https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/flutter_linux_3.50.3-stable.tar.xz",
             "2e33e549e2dc61593bad95296ca55da2bae072c2d84e9c010d80a982037364ce"),
            ("https://ziglang.org/download/0.16.0/zig-x86_64-linux-0.16.0.tar.xz",
             "70e49664a74374b48b51e6f3fdfbf437f6395d42509050588bd49abe52ba3d00"),
            (KIT, "93dea52a2459f4011859863fa8058cc051dc541a08c22f1e7bc10241d77a5bcb"),
        ),
        ours=True,
    ),
}
RUST = "https://static.rust-lang.org/dist"


@dataclass(frozen=True)
class Module:
    """One program of the package: a WebAssembly module, or a native one."""
    word: str
    # Cargo's names for it, and none for a Flutter application's.
    package: str
    binary: str
    # In the source: its `app.toml` or web manifest, and how a web manifest's
    # window opens. A module with no `app` is a command.
    app: str | None
    launch: str | None
    # What it asks for, and why.
    asks: dict[str, str]


@dataclass(frozen=True)
class Recipe:
    name: str
    version: str
    publisher: str
    licence: str
    # Where the source is, and how it is built.
    git: str = ""
    commit: str = ""
    directory: str = "."
    builder: str = ""
    modules: tuple[Module, ...] = field(default=())
    # One of ours, described in Kore beside its source: `directory` is where, and
    # `also` what else of Kore it is built from. Its commit is the checkout's.
    own: bool = False
    also: tuple[str, ...] = ()
    # The same one as the packages repository describes it: `kore`'s own job
    # built and signed it, and this says which it is, and for what machine.
    blake3: str = ""
    target: str = "any"

    @property
    def signed(self) -> bool:
        return bool(self.blake3)

    @property
    def machine(self) -> str:
        return self.target if self.signed else BUILDERS[self.builder].machine

    @property
    def tag(self) -> str:
        """The release it is in, where it is made and where it is published."""
        return f"{self.name}-{self.version}"


def inside(text: object) -> str | None:
    """`text` as a path within a source, or `None` if it is not one."""
    if not isinstance(text, str) or not text or "\\" in text or not text.isprintable():
        return None
    parts = PurePosixPath(text).parts
    return None if text.startswith("/") or ".." in parts else "/".join(parts) or "."


def described(path: Path, under: int) -> dict:
    """The TOML file at `path`, `under` folders into the packages repository.
    A link is refused: a change is read beside files it must not reach."""
    if any(at.is_symlink() for at in (path, *list(path.parents)[:under])):
        raise BuildError(f"{path}: is a link, or in a folder that is one")
    try:
        return tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise BuildError(f"{path}: {error}") from None


def read_recipe(path: Path) -> Recipe:
    """The recipe at `path`, refused if it says anything this tool does not
    know: a word it passed over would be one the reviewer took as said."""
    data = described(path, under=2)

    def only(table: object, where: str, known: set[str]) -> dict:
        if not isinstance(table, dict):
            raise BuildError(f"{path}: {where} is missing or not a table")
        if extra := sorted(set(table) - known):
            raise BuildError(f"{path}: {where} says {', '.join(extra)}, which this tool does not know")
        return table

    def text(table: dict, name: str, form: re.Pattern, most: int, what: str, default: str | None = None) -> str:
        value = table.get(name, default)
        if not isinstance(value, str) or len(value) > most or not form.fullmatch(value):
            raise BuildError(f"{path}: `{name}` is {what}, not {value!r}")
        return value

    def within(table: dict, name: str, default: str | None = None) -> str | None:
        if name not in table:
            return default
        if (found := inside(table[name])) is None:
            raise BuildError(f"{path}: `{name}` is a path within the source, not {table[name]!r}")
        return found

    top = {"name", "version", "publisher", "licence"}
    signed = "signed" in data
    only(data, "the file", top | ({"signed"} if signed else {"source", "build", "module", "program"}))
    word = "one word of a-z, 0-9, '.', '_', '+', '-', at most 32 bytes"
    name = text(data, "name", NAME, 32, word)
    # The register's folders and the review of a change go by it.
    if path.parent.name != name:
        raise BuildError(f"{path}: `{name}` is described in a folder of its own name")
    head = dict(name=name, version=text(data, "version", VERSION, 14, "MAJOR.MINOR.PATCH"),
                publisher=text(data, "publisher", NAME, 32, word),
                licence=text(data, "licence", LICENCE, MAX_LICENCE_BYTES, "an SPDX expression"))
    if signed:
        table = only(data["signed"], "[signed]", {"blake3", "target"})
        return Recipe(**head, blake3=text(table, "blake3", BLAKE3, 64, "64 hex digits"),
                      target=text(table, "target", TARGET, 16, "a machine by the packer's word", "any"))

    # One of ours in Kore is beside its source, so it names no repository.
    source = data.get("source", {} if head["publisher"] == OURS else None)
    own = head["publisher"] == OURS and isinstance(source, dict) and "git" not in source
    only(source, "[source]", {"also"} if own else {"git", "commit", "directory"})
    build = only(data.get("build"), "[build]", {"with"})
    if build.get("with") not in (known := [word for word, builder in BUILDERS.items() if own or not builder.ours]):
        raise BuildError(f"{path}: `with` is one of {', '.join(known)}, not {build.get('with')!r}")
    flutter = isinstance(BUILDERS[build["with"]], Flutter)
    if ("program" if not flutter else "module") in data:
        raise BuildError(f"{path}: a Flutter application is its [program], and anything else its [[module]]s")
    # It goes by the package's name, and always has a window.
    listed = [only(data.get("program"), "[program]", {"app", "asks"}) | {"word": name}] if flutter else data.get("module")
    if not isinstance(listed, list) or not listed:
        raise BuildError(f"{path}: it has no [[module]]")
    modules, words = [], set()
    for at in listed:
        table = only(at, "a [[module]]", {"word", "package", "binary", "app", "launch", "asks"})
        launched = text(table, "word", NAME, 32, word)
        if launched in words:
            raise BuildError(f"{path}: two modules are `{launched}`")
        words.add(launched)
        crate = "a cargo package or binary"
        package = text(table, "package", CRATE, 64, crate, launched)
        asks = only(table.get("asks", {}), f"what `{launched}` asks", set(table.get("asks", {})))
        for asked, reason in asks.items():
            if not WORD.fullmatch(asked):
                raise BuildError(f"{path}: `{asked}` is not a capability's word")
            text(asks, asked, REASON, MAX_REASON_BYTES, "why it is asked, in 1 to 80 printable ASCII bytes")
        app, launch = within(table, "app"), within(table, "launch")
        if launch is not None and (app is None or app.endswith(".toml")):
            raise BuildError(f"{path}: `launch` goes beside a web manifest, which does not say how its window opens")
        if flutter:
            if app is None or not app.endswith(".toml"):
                raise BuildError(f"{path}: `app` is the application's app.toml, in its source")
            if said := sorted(set(asks) & {*Flutter.NEEDS, "engine"}):
                raise BuildError(f"{path}: every Flutter application asks for {', '.join(said)}, and it is not said here")
            modules.append(Module(launched, "", "", app, None, Flutter.NEEDS | asks))
            continue
        modules.append(Module(launched, package, text(table, "binary", CRATE, 64, crate, package), app, launch, asks))
    if len(modules) == 1 and modules[0].word != name:
        raise BuildError(f"{path}: a package's one module goes by the package's name, `{name}`")
    if own:
        directory, named = f"packages/{name}", source.get("also", [])
        also = tuple(map(inside, named)) if isinstance(named, list) else (None,)
        # A file is archived once, so no path is in another, or there twice.
        ends = sorted(f"{at}/" for at in (directory, *also) if at and at != ".")
        if len(ends) <= len(also) or any(after.startswith(before) for before, after in zip(ends, ends[1:])):
            raise BuildError(f"{path}: `also` is a list of paths of Kore, none of them in another, not {named!r}")
        return Recipe(**head, own=True, also=also, directory=directory, builder=build["with"], modules=tuple(modules))
    return Recipe(**head, git=text(source, "git", URL, MAX_URL_BYTES, "an https URL"),
                  commit=text(source, "commit", COMMIT, 64, "a whole commit in lower-case hexadecimal"),
                  directory=within(source, "directory", "."), builder=build["with"], modules=tuple(modules))


# ── The register: `publishers/<publisher>.toml` ────────────────────────────

SHOWN = re.compile(r"(?=.*[A-Za-z0-9])[A-Za-z0-9.,&'+!-]+( [A-Za-z0-9.,&'+!-]+)*")
LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"({LABEL}\.)+(?!\d+$){LABEL}")
MAX_SHOWN_BYTES = 48
MAX_DOMAIN_BYTES = 96
# What we publish goes by this name and is signed by `kore`'s own job, and no
# one else's name begins as ours do (`kore_abi::pkg::our_name`).
OURS = "microperceptron"
# Kore describes ours in `packages/`, as the packages repository does everyone's.
# This is where it has the register that says how we are shown.
OUR_REGISTER = "tools/kore-packages"
OUR_NAMES = ("kore", "sys", "spica", "virgo")


@dataclass(frozen=True)
class Publisher:
    word: str
    # The name to show, and the domain they proved is theirs, when they did.
    name: str
    domain: str
    # How it was proved, for whoever asks later.
    proved: str


def read_publisher(repository: Path, word: str) -> Publisher:
    path = repository / "publishers" / f"{word}.toml"
    if not path.exists():
        raise BuildError(f"`{word}` is not in the register of publishers ({path})")
    data = described(path, under=1)
    if extra := sorted(set(data) - {"name", "domain", "proved"}):
        raise BuildError(f"{path}: says {', '.join(extra)}, which this tool does not know")
    name, domain, proved = (data.get(key, "") for key in ("name", "domain", "proved"))
    if not isinstance(name, str) or len(name) > MAX_SHOWN_BYTES or not SHOWN.fullmatch(name):
        raise BuildError(f"{path}: `name` is 1 to {MAX_SHOWN_BYTES} letters, digits, single spaces and .,&'+!-")
    if "domain" in data and not (isinstance(domain, str) and len(domain) <= MAX_DOMAIN_BYTES
                                 and DOMAIN.fullmatch(domain)):
        raise BuildError(f"{path}: `domain` is a domain in lower case, or left out")
    if not isinstance(proved, str) or bool(domain) != bool(proved.strip()):
        raise BuildError(f"{path}: a domain goes with how it was proved (`proved`), and neither stands alone")
    return Publisher(word, name, domain, proved)


# ── What there is to do ─────────────────────────────────────────────────────


def ordered(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def listed(index: bytes) -> dict[str, dict[str, str]]:
    """Each package the source's list has: its versions, and the publisher of
    each. The list is ours and signed; its reader is `tools/pkg-check`."""
    found: dict[str, dict[str, str]] = {}
    for line in index.decode("ascii").splitlines():
        if line.startswith("package "):
            _, name, version, _, publisher, *_ = line.split(" ")
            found.setdefault(name, {})[version] = publisher
    return found


def recipes(repository: Path) -> dict[str, Path]:
    return {path.parent.name: path for path in sorted((repository / "packages").glob("*/package.toml"))}


def plan(repository: Path, index: bytes, before: Path | None) -> list[Recipe]:
    """The recipes whose version is not out yet, each one that could be. With
    `before`, those that are not as they were there."""
    out, faults, known = [], [], listed(index)
    earlier = recipes(before) if before else {}
    for name, path in recipes(repository).items():
        try:
            recipe = read_recipe(path)
            read_publisher(repository, recipe.publisher)
        except BuildError as error:
            faults.append(str(error))
            continue
        ours, versions = recipe.publisher == OURS, known.get(name, {})
        if name.startswith(OUR_NAMES) and not ours:
            faults.append(f"{path}: `{name}` begins as the names we keep do")
        if ours != recipe.signed:
            faults.append(f"{path}: what `{OURS}` publishes comes signed, and nothing else does")
        # A person who has it keeps its folder and what they allowed by who
        # published it, so a name is never handed on.
        if others := set(versions.values()) - {recipe.publisher}:
            faults.append(f"{path}: `{name}` is {', '.join(sorted(others))}'s, and a name keeps its publisher")
        if recipe.version in versions:
            if name in earlier and earlier[name].read_bytes() != path.read_bytes():
                faults.append(f"{path}: {recipe.version} is out and never changes. A change needs a new version")
            continue
        if versions and ordered(recipe.version) < max(map(ordered, versions)):
            faults.append(f"{path}: {recipe.version} is lower than a version that is out")
        publisher = Path("publishers", f"{recipe.publisher}.toml")
        if name not in earlier or any(not then.is_file() or then.read_bytes() != now.read_bytes() for then, now in (
                (earlier[name], path), (before / publisher, repository / publisher))):
            out.append(recipe)
    if gone := sorted(set(earlier) - set(recipes(repository))):
        faults.append(f"{', '.join(gone)}: a package that is out stays described. A recall is what withdraws one")
    if faults:
        raise BuildError("\n".join(faults))
    return out


def plan_ours(kore: Path, tags: list[str]) -> list[Recipe]:
    """The packages described in Kore whose version no release has yet."""
    known: dict[str, set[str]] = {}
    for tag in tags:
        name, _, version = tag.rpartition("-")
        if NAME.fullmatch(name) and VERSION.fullmatch(version):
            known.setdefault(name, set()).add(version)
    read_publisher(kore / OUR_REGISTER, OURS)
    out, faults = [], []
    for name, path in recipes(kore).items():
        try:
            recipe = read_recipe(path)
        except BuildError as error:
            faults.append(str(error))
            continue
        versions = known.get(name, set())
        if not recipe.own:
            faults.append(f"{path}: Kore's own job builds what `{OURS}` publishes, from Kore")
        elif versions and ordered(recipe.version) < max(map(ordered, versions)):
            faults.append(f"{path}: {recipe.version} is lower than a version that was released")
        elif recipe.version not in versions:
            out.append(recipe)
    if faults:
        raise BuildError("\n".join(faults))
    return out


# ── The archive between the network and the builders ────────────────────────

# A source and its crates, at most. A Rust application with a few hundred
# crates is under 100 MiB and 40,000 files. More would fill a builder's disk
# before anything said why.
MAX_SOURCE_BYTES = 1 << 30
MAX_SOURCE_FILES = 200_000
LFS_POINTER = b"version https://git-lfs.github.com/spec/v1"
FETCHED = "fetched.json"
INSTALLED = "kore-builder"
# What `gather` says to the build. Cargo's is a configuration of cargo's.
CONFIG = "cargo.toml"
# Stands in a cargo configuration for the folder the crates end up in.
VENDOR = "@VENDOR@"


class SourceTar:
    """An archive of plain files and links that is the same bytes whoever
    writes it: no time, no owner, one of two modes, in the order given."""

    def __init__(self, out: BinaryIO) -> None:
        self.tar = tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT)
        self.bytes = self.files = 0

    def count(self, size: int) -> None:
        self.files += 1
        self.bytes += size
        if self.files > MAX_SOURCE_FILES or self.bytes > MAX_SOURCE_BYTES:
            raise BuildError(f"the source and its crates are more than {MAX_SOURCE_FILES} files or "
                             f"{MAX_SOURCE_BYTES >> 20} MiB")

    def file(self, name: str, data: bytes, executable: bool = False) -> None:
        self.count(len(data))
        entry = tarfile.TarInfo(name)
        entry.size, entry.mode = len(data), 0o755 if executable else 0o644
        self.tar.addfile(entry, io.BytesIO(data))

    def link(self, name: str, to: str) -> None:
        self.count(0)
        entry = tarfile.TarInfo(name)
        entry.type, entry.linkname, entry.mode = tarfile.SYMTYPE, to, 0o777
        self.tar.addfile(entry)

    def close(self) -> None:
        self.tar.close()


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


# ── Fetch ───────────────────────────────────────────────────────────────────

# What git may fetch over. A test adds its own repository's.
PROTOCOLS = "https"
# How a host is told of its proxy and its trust, and nothing else of its
# environment.
PASSED = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO",
          "CARGO_HTTP_CAINFO", "CARGO_HTTP_PROXY")


def run(argv: list[str], what: str, **options) -> bytes:
    done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, **options)
    if done.returncode:
        raise BuildError(f"{what}: {shown(done.stderr)[-2000:]}")
    return done.stdout


def shown(output: bytes) -> str:
    """What a program printed, for a log. GitHub's runner takes a line that
    begins `::`, and `##[` anywhere, as a command to itself."""
    text = output.decode(errors="replace").replace("##[", "## [")
    return "\n".join("| " + "".join(byte if byte.isprintable() or byte == "\t" else "?" for byte in line)
                     for line in text.splitlines())


def tree(repository: Path, commit: str, environment: dict[str, str], under: str = ""):
    """Each file of `commit`, or of it under the one path, as git holds it: its
    path, whether it is a program, whether it is a link, and its bytes."""
    listing = run(["git", "-C", str(repository), "ls-tree", "-r", "-z", "--full-tree", commit,
                   *(["--", under] if under else [])], "git ls-tree", env=environment)
    rows = []
    for row in listing.split(b"\0")[:-1]:
        head, _, raw = row.partition(b"\t")
        mode, _, object_id = head.decode().split(" ")
        try:
            path = raw.decode()
        except UnicodeDecodeError:
            raise BuildError(f"the source holds {raw!r}, whose name is not UTF-8") from None
        # A tree can be made to say anything. Git checks names as it checks
        # one out, and nothing is checked out here.
        parts = path.split("/")
        if any(part in ("", ".", "..") or part.lower() == ".git" for part in parts) or not path.isprintable():
            raise BuildError(f"the source holds {path!r}, which is no file's name")
        if mode == "160000":
            raise BuildError(f"the source holds a submodule at `{path}`: a package's source is one repository and "
                             "the crates it names")
        rows.append((path, mode, object_id))
    # A tree can also name one path twice. A link and a folder of one name
    # would put the folder's files wherever the link leads.
    names = [path for path, _, _ in rows]
    folders = {str(above) for path in names for above in PurePosixPath(path).parents}
    if twice := sorted(path for path, times in Counter(names).items() if times > 1 or path in folders):
        raise BuildError(f"the source is no tree: `{twice[0]}` is there twice")
    with subprocess.Popen(["git", "-C", str(repository), "cat-file", "--batch"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, env=environment) as held:
        for path, mode, object_id in rows:
            held.stdin.write(object_id.encode() + b"\n")
            held.stdin.flush()
            said = held.stdout.readline().split()
            if len(said) != 3 or said[1] != b"blob":
                raise BuildError(f"git has no `{path}`")
            size = int(said[2])
            if size > MAX_SOURCE_BYTES:
                raise BuildError(f"`{path}` is larger than a whole source may be")
            data = held.stdout.read(size)
            held.stdout.read(1)
            if data.startswith(LFS_POINTER) and size < 1024:
                raise BuildError(f"`{path}` is kept in Git LFS: a source holds its own files")
            yield path, mode == "100755", mode == "120000", data
        held.stdin.close()


def own_tree(recipe: Recipe, checkout: Path, commit: str, environment: dict[str, str]):
    """What one of ours is built from, as `tree` gives it: its folder, and each
    path it names beside it. One of those may be in a submodule, which is read at
    the commit that Kore's own names."""
    for wanted in (recipe.directory, *recipe.also):
        repository, at, before, rest, parts = checkout, commit, "", wanted.split("/"), 1
        while parts <= len(rest):
            row = run(["git", "-C", str(repository), "ls-tree", "-z", "--full-tree", at, "--", "/".join(rest[:parts])],
                      "git ls-tree", env=environment)
            if row.startswith(b"160000 "):
                at, folder = row.split(b"\t")[0].split(b" ")[2].decode(), "/".join(rest[:parts])
                repository, before, rest, parts = repository / folder, f"{before}{folder}/", rest[parts:], 0
            parts += 1
        found = False
        for path, executable, link, data in tree(repository, at, environment, "/".join(rest)):
            found = True
            yield f"{before}{path}", executable, link, data
        if not found:
            raise BuildError(f"Kore has no `{wanted}` at {commit}")


def link_target(path: str, data: bytes) -> str:
    """Where the link at `path` says it leads, if that is within the source.
    One that goes by way of another can lead elsewhere: `place_links` looks."""
    try:
        to = data.decode()
    except UnicodeDecodeError:
        to = ""
    landed = os.path.normpath(os.path.join(os.path.dirname(path), to))
    if not to or to.startswith("/") or not to.isprintable() or landed.split("/")[0] == "..":
        raise BuildError(f"the source's link `{path}` leads out of it")
    return to


def place_links(source: Path, links: dict[str, str]) -> None:
    """Make each link of `links` in `source`, and refuse one that leads out of
    it by way of another. Every file is there already, so none is written
    through a link."""
    for path, to in links.items():
        placed = source / path
        placed.parent.mkdir(parents=True, exist_ok=True)
        placed.symlink_to(to)
    top = os.path.realpath(source)
    for path in links:
        if not Path(os.path.realpath(source / path)).is_relative_to(top):
            raise BuildError(f"the source's link `{path}` leads out of it")


def cargo(toolchain: Path) -> str:
    return str(toolchain / "bin/cargo")


def check_toolchain(toolchain: Path, builder: Builder) -> None:
    """That `install` made `toolchain`, whole and from this builder's archives."""
    try:
        said = (toolchain / INSTALLED).read_text()
    except OSError:
        raise BuildError(f"{toolchain}: is not a toolchain `pkg_build.py toolchain` installed") from None
    if said != installed(builder):
        raise BuildError(f"{toolchain}: is another builder's toolchain, not {builder.compiler}")


def given(builder: Builder) -> list[tuple[str, str]]:
    """The archives of `builder` that are not public: the release each is in,
    which its digest names, and its file."""
    return [(f"{name.removesuffix('.tar')}-{digest[:12]}", name)
            for name, digest in builder.archives if builder.address(name) is None]


def installed(builder: Builder) -> str:
    return "".join(f"{digest}  {name}\n" for name, digest in builder.archives)


def install(builder: Builder, out: Path, given: Path | None = None) -> None:
    """The builder's compiler into the new folder `out`. An archive that is not
    public is in the folder `given`, by its name."""
    out.mkdir(parents=True)
    for name, digest in builder.archives:
        with tempfile.TemporaryDirectory(prefix="kore-toolchain-", dir=out.parent) as work:
            archive, parts, address = Path(work) / "archive", Path(work) / "parts", builder.address(name)
            if address is None:
                if given is None or not (archive := given / name).is_file():
                    raise BuildError(f"{name}: is not public: give the folder it is in with --given")
            else:
                with urllib.request.urlopen(address, timeout=60) as source, archive.open("wb") as file:
                    shutil.copyfileobj(source, file, 1 << 20)
            if (found := sha256(archive)) != digest:
                raise BuildError(f"{address or archive}: is {found}, not {digest}")
            with tarfile.open(archive, mode="r:*") as tar:
                tar.extractall(parts, filter="data")
            builder.place(name, parts, out)
    builder.settle(out)
    # Last: a folder without it is one that was not finished.
    (out / INSTALLED).write_text(installed(builder))


def fetch(recipe: Recipe, toolchain: Path, out: Path, checkout: Path | None = None) -> str:
    """Write the source and its crates to `out`, and return its SHA-256. One of
    ours is taken from `checkout`, and any other from where it says it is."""
    if recipe.own != (checkout is not None):
        raise BuildError(f"`{recipe.name}` is {'ours: give the checkout of Kore it is' if recipe.own else 'not'} in Kore")
    builder = BUILDERS[recipe.builder]
    check_toolchain(toolchain, builder)
    with tempfile.TemporaryDirectory(prefix="kore-fetch-") as work:
        work = Path(work)
        # Cargo and git take settings from the folder they run in and those
        # above it. This one has none.
        home, repository, source, vendor = (work / name for name in ("home", "repository", "source", "vendor"))
        for folder in (home, repository, source):
            folder.mkdir()
        environment = {name: os.environ[name] for name in PASSED if name in os.environ} | {
            "PATH": "/usr/bin:/bin", "HOME": str(home), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": PROTOCOLS}
        git = ["git", "-C", str(checkout or repository)]
        if checkout:
            commit = run([*git, "rev-parse", "--verify", "HEAD^{commit}"], "git rev-parse", env=environment).decode().strip()
        else:
            commit, kind = recipe.commit, "sha256" if len(recipe.commit) == 64 else "sha1"
            run([*git, "init", "--quiet", "--template=", f"--object-format={kind}"], "git init", env=environment)
            run([*git, "fetch", "--quiet", "--no-tags", "--depth=1", "--no-recurse-submodules", recipe.git, commit],
                f"{recipe.git} at {commit} could not be fetched", env=environment)
            found = run([*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"], "git rev-parse", env=environment)
            if found.decode().strip() != commit:
                raise BuildError(f"{recipe.git} gave {found.decode().strip()} for {commit}")
        made = int(run([*git, "show", "--no-patch", "--format=%ct", commit], "git show", env=environment))

        partial = out.with_name(out.name + ".partial")
        try:
            with partial.open("wb") as file:
                tar = SourceTar(file)
                tar.file(FETCHED, json.dumps(as_fetched(recipe) | {"commit": commit, "made": made}, sort_keys=True).encode())
                links = {}
                files = own_tree(recipe, checkout, commit, environment) if checkout else tree(repository, commit, environment)
                for path, executable, link, data in files:
                    if link:
                        links[path] = link_target(path, data)
                        tar.link(f"source/{path}", links[path])
                    else:
                        placed = source / path
                        placed.parent.mkdir(parents=True, exist_ok=True)
                        placed.write_bytes(data)
                        tar.file(f"source/{path}", data, executable)
                place_links(source, links)
                vendor.mkdir()
                tar.file(CONFIG, builder.gather(recipe, toolchain, source, vendor, home, environment))
                for path in sorted(path for path in vendor.rglob("*") if not path.is_dir()):
                    name = f"vendor/{path.relative_to(vendor).as_posix()}"
                    if path.is_symlink():
                        raise BuildError(f"{name}: a crate or a Dart package holds files only")
                    tar.file(name, path.read_bytes(), bool(path.stat().st_mode & stat.S_IXUSR))
                tar.close()
            partial.replace(out)
        finally:
            partial.unlink(missing_ok=True)
    return sha256(out)


def as_fetched(recipe: Recipe) -> dict:
    """What an archive says of itself that its recipe says too. One of ours has
    no commit in its recipe: the archive's digest is what holds it to one."""
    said = {"format": 1, "git": recipe.git, "directory": recipe.directory, "builder": recipe.builder,
            "toolchain": BUILDERS[recipe.builder].toolchain}
    return said | ({"also": list(recipe.also)} if recipe.own else {"commit": recipe.commit})


# ── Build ───────────────────────────────────────────────────────────────────

# `nobody`: whoever runs a source's code owns nothing on the machine.
NOBODY = 65534
# Where the room is, whatever the machine calls the folder outside it. A
# module can hold the path it was built at, so that is part of the builder.
ROOM = "/mnt"
# A build takes minutes. An hour is one that will not end.
BUILD_SECONDS = 3600
# The largest package an installer takes (`kore_abi::pkg::container`).
MAX_MODULE_BYTES = 256 << 20
BUILT = "built.json"


@dataclass(frozen=True)
class Conditions:
    """What differs between two machines and must not change a byte."""
    mask: int
    zone: str
    language: str
    host: str
    # Of the machine's processors.
    jobs: float


CONDITIONS = {
    "first": Conditions(0o022, "UTC", "C.UTF-8", "first", 1.0),
    "second": Conditions(0o027, "Pacific/Kiritimati", "C", "another-machine", 0.5),
}


def about(archive: Path, recipe: Recipe) -> dict:
    """What fetched `archive` says of it, if it is the source of `recipe`."""
    with tarfile.open(archive, mode="r:") as tar:
        first = tar.next()
        if first is None or first.name != FETCHED or not first.isfile():
            raise BuildError(f"{archive}: is not a source this tool fetched")
        said = json.load(tar.extractfile(first))
    wanted = as_fetched(recipe)
    if {name: said.get(name) for name in wanted} != wanted:
        raise BuildError(f"{archive}: is not the source the recipe names")
    return said


def unpack(archive: Path, room: Path, recipe: Recipe) -> dict:
    """Take the archive apart into `room`, and return what fetched it says."""
    said = about(archive, recipe)
    with tarfile.open(archive, mode="r:") as tar:
        # The filter refuses a path or a link that leaves the folder.
        tar.extractall(room, filter="data")
    return said


def walls(host: str, room: Path, argv: list[str]) -> list[str]:
    """`argv` in a room of its own: no network, no other process, no way to
    be root again, and `room` at `ROOM`."""
    return ["unshare", "--net", "--pid", "--ipc", "--uts", "--mount", "--fork", "--kill-child", "--mount-proc", "--",
            sys.executable, "-I", str(Path(__file__).resolve()), "enter", "--host", host, "--room", str(room), "--",
            "setpriv", f"--reuid={NOBODY}", f"--regid={NOBODY}", "--clear-groups", "--no-new-privs", "--inh-caps=-all",
            "--bounding-set=-all", "--", sys.executable, "-I", f"{ROOM}/builder.py", "alone", "--", *argv]


def enter(host: str, room: str, argv: list[str]) -> None:
    """In the new namespaces and still root: name the host and put the room in
    its place."""
    socket.sethostname(host)
    # Flutter's tests talk to the tool that runs them over this. It leads nowhere
    # else: these are SIOCGIFFLAGS, SIOCSIFFLAGS and IFF_UP.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as any_socket:
        flags, = struct.unpack_from("16xH", fcntl.ioctl(any_socket, 0x8913, struct.pack("40s", b"lo")))
        fcntl.ioctl(any_socket, 0x8914, struct.pack("16sH22x", b"lo", flags | 1))
    subprocess.run(["mount", "--bind", room, ROOM], check=True)
    os.chdir(ROOM)
    os.execvp(argv[0], argv)


def alone(argv: list[str]) -> None:
    """The last of our own code before the source's: go on only if every wall
    is up. `unshare` and `setpriv` said they were."""
    status = dict(line.split(":\t", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":\t" in line)
    faults = []
    if networks := [name for _, name in socket.if_nameindex() if name != "lo"]:
        faults.append(f"it has the network ({', '.join(networks)})")
    if os.getresuid() != (NOBODY,) * 3 or os.getresgid() != (NOBODY,) * 3 or os.getgroups():
        faults.append("it runs as somebody")
    if status.get("NoNewPrivs") != "1" or any(int(status[name], 16) for name in ("CapPrm", "CapEff", "CapBnd")):
        faults.append("it could gain a privilege")
    if len(processes := [entry for entry in os.listdir("/proc") if entry.isdigit()]) != 1:
        faults.append(f"it sees {len(processes)} processes")
    if faults:
        raise BuildError(f"the source is not built, because {' and '.join(faults)}")
    os.execve(argv[0], argv, dict(os.environ))


# What Flutter leaves beside an application's assets that is none of them.
NOT_AN_ASSET = {".last_build_id"}
ASSETS = "assets.S"


def shadow(real: Path, made: Path) -> None:
    """`real`, a Flutter that may only be read, as one that its own tool can
    write its notes into. They are small files in three of its folders, and
    everything else is a link."""
    (made / "bin/cache").mkdir(parents=True)
    for at in ("", "bin", "bin/cache"):
        for one in (real / at).iterdir():
            to = made / at / one.name
            if at == "bin/cache" and one.is_file() and one.stat().st_size < 4096:
                shutil.copyfile(one, to)
            elif not to.exists():
                to.symlink_to(one)


def assembled(assets: dict[str, Path]) -> str:
    """The table of an application's assets, which the engine takes as
    `kAssets` (`window_host.h`): a name, where it is, and its length."""
    def name(text: str) -> str:
        return "".join(chr(at) if 32 <= at < 127 and at not in b'"\\' else f"\\{at:03o}" for at in text.encode())

    out, table = ['.section .rodata.assets,"a",@progbits'], []
    for at, (word, path) in enumerate(assets.items()):
        # ICU reads its data as aligned words.
        out += [".balign 16", f"asset_{at}:", f'.incbin "{name(str(path))}"', f"asset_{at}_end:",
                f'name_{at}: .asciz "{name(word)}"']
        table.append(f".quad name_{at}, asset_{at}, asset_{at}_end - asset_{at}")
    return "\n".join([*out, ".balign 8", ".globl kAssetCount", "kAssetCount:", f".quad {len(assets)}",
                      '.section .data.rel.ro,"aw",@progbits', ".balign 8", ".globl kAssets", "kAssets:", *table, ""])


def unanswered(folders: list[Path], channels: list[str]) -> set[str]:
    """Kore's channels that the Dart in `folders` names and an installed
    application's window doesn't answer."""
    return {found for folder in folders for path in folder.rglob("*.dart")
            for found in re.findall(r"""['"](kore/[a-z_]+)['"]""", path.read_text(errors="replace"))} - set(channels)


def step(*argv: object, cwd: Path = Path(ROOM) / "target") -> None:
    if subprocess.run([str(part) for part in argv], cwd=cwd, check=False).returncode:
        said = " ".join(Path(str(part)).name for part in argv if not str(part).startswith("-"))
        raise BuildError(f"{shown(said.encode())[:120]}: failed")


def flutter_tool(*argv: str, cwd: Path) -> None:
    sdk = Path(ROOM) / "target/flutter"
    step(sdk / "bin/cache/dart-sdk/bin/dart", sdk / "bin/cache/flutter_tools.snapshot", "--no-version-check",
         "--suppress-analytics", *argv, cwd=cwd)


def flutter(directory: str, word: str, toolchain: Path) -> None:
    """Alone in the room: the Flutter application in `directory` of the source
    into the program `target/out/<word>`."""
    room, work = Path(ROOM), Path(ROOM) / "target"
    sdk, kit, bundle, out = work / "flutter", toolchain / "kit", work / "bundle", work / "out"
    shadow(toolchain / "flutter", sdk)
    # Pub writes beside its packages, and Flutter into the project.
    (work / "pub").mkdir()
    for kept in (room / "vendor").iterdir():
        (work / "pub" / kept.name).symlink_to(kept)
    shutil.copytree(room / "source", work / "source", symlinks=True)
    out.mkdir()
    project = work / "source" / directory
    said = json.loads((kit / "kit.json").read_text())
    if asked := unanswered([work / "source"], said["channels"]):
        raise BuildError(f"{', '.join(sorted(asked))}: an installed application's window doesn't answer that")

    flutter_tool("pub", "get", "--offline", "--enforce-lockfile", cwd=project)
    # Its Dart is compiled as for Linux, which Flutter and its packages know.
    # Flutter writes this list of its plugins only if it has any.
    listed = project / ".flutter-plugins-dependencies"
    plugins = json.loads(listed.read_text())["plugins"].get("linux", []) if listed.exists() else []
    if native := sorted(at["name"] for at in plugins if at.get("native_build", True)):
        raise BuildError(f"{', '.join(native)}: has code of its own for Linux, which Kore can't run")
    flutter_tool("assemble", f"--output={bundle}", "-dTargetPlatform=linux-x64", "-dBuildMode=release",
                 "-dTreeShakeIcons=true", "-dTargetFile=lib/main.dart", "copy_flutter_bundle", cwd=project)
    (kernel,) = project.glob(".dart_tool/flutter_build/*/app.dill")
    if any(path.is_file() for path in (bundle / "native_assets").rglob("*")):
        raise BuildError("a package of it builds a library for Linux, which Kore can't run")
    step(sdk / "bin/cache/dart-sdk/bin/utils/gen_snapshot", "--deterministic", "--snapshot_kind=app-aot-assembly",
         f"--assembly={work / 'app.S'}", "--strip", kernel)

    assets = {name: path for path in sorted(bundle.rglob("*"))
              if path.is_file() and (name := path.relative_to(bundle).as_posix()) not in NOT_AN_ASSET}
    assets["icudtl.dat"] = sdk / "bin/cache/artifacts/engine/linux-x64/icudtl.dat"
    (work / ASSETS).write_text(assembled(assets))
    zig, objects = toolchain / "zig/zig", []
    for source in ("app.S", ASSETS):
        objects.append(f"{source}.o")
        step(zig, "clang", "--target=x86_64-unknown-none-elf", "-c", "-x", "assembler", source, "-o", objects[-1])
    link = [part for flag in said["link"]
            for part in (objects if flag == "{program}" else [flag.replace("{kit}", str(kit))])]
    step(zig, "ld.lld", *link, "-o", out / word)


def flutter_tests() -> None:
    """Alone in the room `flutter` built in: the tests of the application and
    of every package of ours it is built from."""
    for at in sorted((Path(ROOM) / "target/source").rglob("pubspec.yaml")):
        if (at.parent / "test").is_dir():
            flutter_tool("pub", "get", "--offline", "--enforce-lockfile", cwd=at.parent)
            flutter_tool("test", "--no-pub", "--reporter", "expanded", cwd=at.parent)


def taken(path: Path, most: int, builder: Builder) -> bytes:
    """What the build left at `path`. Its code could have left a link there,
    to a file only root may read, so what is read is a file of `nobody`'s."""
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            found = os.fstat(file.fileno())
            if not stat.S_ISREG(found.st_mode) or found.st_uid != NOBODY:
                raise BuildError(f"{path.name}: the build left something other than its program there")
            data = file.read(most + 1)
    except OSError as error:
        raise BuildError(f"the build made no {path.name}: {error.strerror}") from None
    if len(data) > most:
        raise BuildError(f"{path.name}: is larger than a package may be ({most} bytes)")
    if not data.startswith(builder.magic):
        raise BuildError(f"{path.name}: is not {builder.noun}")
    return data


def build(recipe: Recipe, toolchain: Path, archive: Path, digest: str, kind: str, out: Path) -> None:
    """Build every module of `recipe` as `kind` into the new folder `out`."""
    if os.geteuid():
        raise BuildError("run this as root: it gives root up before anything of the source's runs")
    builder, conditions = BUILDERS[recipe.builder], CONDITIONS[kind]
    check_toolchain(toolchain, builder)
    # The room has it at its own path, and nobody in there is root.
    if shut := [str(at) for at in (toolchain, *toolchain.parents) if not at.stat().st_mode & stat.S_IXOTH]:
        raise BuildError(f"{shut[0]}: only its owner may enter it, so the build could not reach the toolchain")
    if (found := sha256(archive)) != digest:
        raise BuildError(f"{archive}: is {found}, not the source that was fetched, {digest}")
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="kore-build-") as room:
        room = Path(room)
        room.chmod(0o755)
        said = unpack(archive, room, recipe)
        shutil.copyfile(Path(__file__).resolve(), room / "builder.py")
        home = room / "home"
        (home / "cargo").mkdir(parents=True)
        config = (room / CONFIG).read_text().replace(VENDOR, f"{ROOM}/vendor")
        (home / "cargo/config.toml").write_text(config)
        # The source and its crates stay root's, so the build only reads them.
        (room / "target").mkdir()
        (room / "tmp").mkdir()
        for path in (home, home / "cargo", home / "cargo/config.toml", room / "target", room / "tmp"):
            os.chown(path, NOBODY, NOBODY)
        environment = builder.environment(toolchain) | {
            "HOME": f"{ROOM}/home", "TMPDIR": f"{ROOM}/tmp",
            "SOURCE_DATE_EPOCH": str(said["made"]), "TZ": conditions.zone, "LC_ALL": conditions.language}
        jobs = max(1, int((os.cpu_count() or 1) * conditions.jobs))
        modules = {}
        with (out / "log").open("wb") as log:
            def run_alone(argv: list[str], late: str, failed: str) -> None:
                try:
                    done = subprocess.run(walls(conditions.host, room, argv), stdin=subprocess.DEVNULL, stdout=log,
                                          stderr=subprocess.STDOUT, env=environment, umask=conditions.mask,
                                          timeout=BUILD_SECONDS, check=False)
                except subprocess.TimeoutExpired:
                    raise BuildError(f"{late} within {BUILD_SECONDS // 60} minutes") from None
                if done.returncode:
                    last = b"\n".join((out / "log").read_bytes().splitlines()[-60:])
                    raise BuildError(f"{failed}:\n{shown(last)}")

            for module in recipe.modules:
                run_alone(builder.command(recipe, module, toolchain, jobs), f"`{module.word}` was not built",
                          f"`{module.word}` does not build")
                # Every process of the room ended with it, so what is read
                # here no longer changes.
                data = taken(room / builder.made(module), MAX_MODULE_BYTES, builder)
                (out / f"{module.word}{builder.suffix}").write_bytes(data)
                modules[module.word] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            # Every program is out of the room, so no test, and nothing only a
            # test uses, can change what is signed. Nobody else's are run.
            if recipe.own and (argv := builder.tests(toolchain)):
                run_alone(argv, "its tests did not end", "its tests fail")
    (out / BUILT).write_text(json.dumps({"format": 1, "source": digest, "toolchain": builder.toolchain, "as": kind,
                                         "suffix": builder.suffix, "modules": modules}, indent=1, sort_keys=True) + "\n")


# ── Compare ─────────────────────────────────────────────────────────────────


def first_difference(a: bytes, b: bytes) -> int:
    """Where two different files first differ."""
    low, high = 0, min(len(a), len(b))
    while low < high:
        middle = (low + high + 1) // 2
        if a[low:middle] == b[low:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def compare(first: Path, second: Path, out: Path) -> None:
    """Both builds' programs into the new folder `out`, if they are one."""
    said = [json.loads((folder / BUILT).read_text()) for folder in (first, second)]
    for name in ("format", "source", "toolchain", "suffix"):
        if said[0].get(name) != said[1].get(name):
            raise BuildError(f"the two builds are not of one {name}")
    if said[0]["as"] == said[1]["as"]:
        raise BuildError(f"both builds are the {said[0]['as']} one")
    words = [set(at["modules"]) for at in said]
    if words[0] != words[1]:
        raise BuildError(f"only one build made {', '.join(sorted(words[0] ^ words[1]))}")
    # A word is a file's name here, and a builder is not believed about it.
    if bad := [word for word in words[0] if not NAME.fullmatch(word)]:
        raise BuildError(f"{bad[0]!r} is no program's name")
    if (suffix := said[0]["suffix"]) not in {builder.suffix for builder in BUILDERS.values()}:
        raise BuildError(f"{suffix!r} is no program's ending")
    faults, modules = [], {}
    for word in sorted(words[0]):
        a, b = ((folder / f"{word}{suffix}").read_bytes() for folder in (first, second))
        if a != b:
            faults.append(f"`{word}` differs from byte {first_difference(a, b)} on ({len(a)} and {len(b)} bytes)")
        elif any(at["modules"][word]["sha256"] != hashlib.sha256(a).hexdigest() for at in said):
            faults.append(f"`{word}` is not what its builder said it built")
        modules[word] = a
    if faults:
        raise BuildError("two builds of one source are not the same: " + "; ".join(faults))
    out.mkdir(parents=True)
    for word, data in modules.items():
        (out / f"{word}{suffix}").write_bytes(data)
    (out / BUILT).write_text(json.dumps({key: said[0][key] for key in ("format", "source", "toolchain", "suffix", "modules")},
                                        indent=1, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    planned = commands.add_parser("plan")
    planned.add_argument("repository", type=Path)
    planned.add_argument("--index", type=Path)
    planned.add_argument("--before", type=Path)
    planned.add_argument("--released", type=Path)
    tools = commands.add_parser("toolchain")
    tools.add_argument("--with", dest="builder", choices=list(BUILDERS), required=True)
    tools.add_argument("--out", type=Path, required=True)
    tools.add_argument("--given", type=Path)
    commands.add_parser("given").add_argument("--with", dest="builder", choices=list(BUILDERS), required=True)
    for name in ("fetch", "build"):
        sub = commands.add_parser(name)
        sub.add_argument("--recipe", type=Path, required=True)
        sub.add_argument("--toolchain", type=Path, required=True)
        sub.add_argument("--out", type=Path, required=True)
        if name == "fetch":
            sub.add_argument("--checkout", type=Path)
        else:
            sub.add_argument("--source", type=Path, required=True)
            sub.add_argument("--sha256", required=True)
            sub.add_argument("--as", dest="kind", choices=list(CONDITIONS), required=True)
    both = commands.add_parser("compare")
    both.add_argument("first", type=Path)
    both.add_argument("second", type=Path)
    both.add_argument("--out", type=Path, required=True)
    # This tool's own, inside the room.
    entered = commands.add_parser("enter")
    entered.add_argument("--host", required=True)
    entered.add_argument("--room", required=True)
    entered.add_argument("argv", nargs="+")
    commands.add_parser("alone").add_argument("argv", nargs="+")
    one = commands.add_parser("flutter")
    one.add_argument("--directory", required=True)
    one.add_argument("--word", required=True)
    one.add_argument("--toolchain", type=Path, required=True)
    commands.add_parser("flutter-tests")
    args = parser.parse_args(argv)
    try:
        if args.command == "enter":
            enter(args.host, args.room, args.argv)
        elif args.command == "alone":
            alone(args.argv)
        elif args.command == "flutter":
            flutter(args.directory, args.word, args.toolchain)
        elif args.command == "flutter-tests":
            flutter_tests()
        elif args.command == "plan" and args.released:
            work = plan_ours(args.repository, args.released.read_text().split())
            print("packages=" + json.dumps([{"name": at.name, "version": at.version, "with": at.builder} for at in work]))
        elif args.command == "plan":
            index = args.index.read_bytes() if args.index else b""
            work = plan(args.repository, index, args.before)
            # As a GitHub job's outputs are written, and its matrix reads them.
            for what, signed in (("build", False), ("signed", True)):
                print(f"{what}=" + json.dumps([{"name": at.name, "version": at.version, "with": at.builder}
                                               for at in work if at.signed == signed]))
        elif args.command == "given":
            for release, name in given(BUILDERS[args.builder]):
                print(release, name)
        elif args.command == "toolchain":
            install(BUILDERS[args.builder], args.out, args.given)
            print(f"{args.out}: {BUILDERS[args.builder].compiler}")
        elif args.command == "compare":
            compare(args.first, args.second, args.out)
            print("both builds made the same " + ", ".join(sorted(json.loads((args.out / BUILT).read_text())["modules"])))
        else:
            recipe = read_recipe(args.recipe)
            if recipe.signed:
                raise BuildError(f"{args.recipe}: `{recipe.name}` comes signed, and is not built here")
            elif args.command == "fetch":
                print(fetch(recipe, args.toolchain.resolve(), args.out, args.checkout and args.checkout.resolve()))
            else:
                build(recipe, args.toolchain.resolve(), args.source, args.sha256, args.kind, args.out)
                print((args.out / BUILT).read_text(), end="")
    except BuildError as error:
        with contextlib.suppress(OSError):
            sys.stdout.flush()
        print(f"pkg_build: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
