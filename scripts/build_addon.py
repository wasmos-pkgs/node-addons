#!/usr/bin/env python3
"""Cross-compile Node.js native addons from `addons.toml` for WasmOS and pack them for npm.

An addon is a `.node` file that is a wasm64 side module (WasmOS `docs/abi.md` section 13):
Node's `process.dlopen` loads it and WasmOS's dynamic loader binds its imports (N-API, libc)
against `node` and `libc.so` by name. Inside WasmOS Node reports linux / riscv64 / musl, so each
addon is packed as the `linux-riscv64-musl` variant of its npm package: `<npm>-<version>.tgz`,
laid out like `npm pack` output.

The napi-rs driver, generic for any napi-rs binding:

- toolchain: the release pinned in `toolchain.toml`, fetched by `fetch-toolchain.py`;
- a PIC `cdylib` target spec derived from rustc's builtin `wasm64-submilli-linux-musl`, and a
  `clang -shared` linker wrapper (as wasmos-pkgs/wheels `prepare_sdk.py`);
- `RUSTC_BOOTSTRAP=1`, `-Z build-std`, `-C relocation-model=pic --cfg rustix_use_libc`;
- `[patch.crates-io]` overrides: the toolchain's patched `libc`, and every crate under
  `patches/crates/<crate>/` that the lockfile pulls from crates.io, at its locked version with
  those patches applied (rustix, linux-raw-sys, napi, napi-sys);
- `cargo rustc --crate-type cdylib` with fat LTO and one codegen unit. Not an optimisation:
  napi-rs registers each `#[napi]` item from a `#[used]` `.init_array` static, and for wasm
  targets rustc writes no `symbols.o` that keeps such statics of upstream crates linked. Without
  whole-program LTO an rlib that nothing else references (rolldown's `oxc_parser_napi`: parse,
  parseSync, ...) is left out and its functions silently missing. A crate whose manifest lists
  `lib` as well as `cdylib` gets no LTO from a plain `cargo build` (rustc drops `-C lto` when
  an rlib is among the crate types), hence `cargo rustc --crate-type cdylib`;
- strip (keeping `dylink.0`, `submilli.target`, `submilli.fork_exports`), then check: wasm64
  side module, the pinned ABI major in `submilli.target`, exports `napi_register_wasm_v1`, no
  unresolved `_Unwind_*` imports.

Usage: build_addon.py <name,...|all> [--dist-dir dist] [--work-dir build] [--continue-on-error]
       build_addon.py --list            (JSON list of catalog names, for the CI matrix)
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

try:
    import tomllib
except ModuleNotFoundError:  # Cargo.lock needs a real TOML parser
    raise SystemExit("build_addon.py needs Python 3.11+ (tomllib)")

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

TRIPLE = "wasm64-submilli-linux-musl"
TRIPLE_ENV = TRIPLE.replace("-", "_")
CATALOG = REPO_ROOT / "addons.toml"
MANIFEST = REPO_ROOT / "toolchain.toml"
PATCHES = REPO_ROOT / "patches"
CRATE_PATCHES = PATCHES / "crates"
REQUIRED_EXPORT = "napi_register_wasm_v1"
# A fixed mtime keeps the tarballs reproducible (npm pack uses 1985-10-26).
PACK_MTIME = 499162500


def run(cmd: list[str], **kw) -> None:
    print("+ " + " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def load_fetch_toolchain():
    import importlib.util

    spec = importlib.util.spec_from_file_location("fetch_toolchain", REPO_ROOT / "scripts/fetch-toolchain.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def load_catalog(path: pathlib.Path = CATALOG) -> list[dict]:
    entries = tomllib.loads(path.read_text(encoding="utf-8")).get("addon") or []
    seen: set[str] = set()
    for e in entries:
        for key in ("name", "npm", "version", "driver", "git", "tag", "crate", "node_file"):
            if not e.get(key):
                raise SystemExit(f"addons.toml: entry {e.get('name')!r} is missing `{key}`")
        if e["driver"] != "napi-rs":
            raise SystemExit(f"addons.toml: {e['name']}: unknown driver {e['driver']!r}")
        if e["name"] in seen:
            raise SystemExit(f"addons.toml: duplicate name {e['name']!r}")
        if not e["node_file"].endswith(".node"):
            raise SystemExit(f"addons.toml: {e['name']}: node_file must end in .node")
        seen.add(e["name"])
    return entries


def tarball_name(npm: str, version: str) -> str:
    """`npm pack` naming: `@scope/name` -> `scope-name-<version>.tgz`."""
    return f"{npm.lstrip('@').replace('/', '-')}-{version}.tgz"


# --- toolchain ------------------------------------------------------------------------------


def ensure_toolchain(sdk: pathlib.Path) -> pathlib.Path:
    """Fetch the pinned toolchain into `<sdk>/toolchain` unless it is already that one."""
    ft = load_fetch_toolchain()
    digest = ft.get_toolchain_digest(MANIFEST)
    tc = sdk / "toolchain"
    stamp = sdk / "toolchain.digest"
    if not (stamp.is_file() and stamp.read_text().strip() == digest and (tc / f"bin/{TRIPLE}-clang").is_file()):
        run(
            [
                sys.executable,
                REPO_ROOT / "scripts/fetch-toolchain.py",
                "--manifest",
                MANIFEST,
                "--dest",
                tc,
                "--cache-dir",
                sdk / "tc-cache",
            ]
        )
        stamp.write_text(digest + "\n")
    return tc


def write_target_and_linker(sdk: pathlib.Path, tc: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Same derivation as wasmos-pkgs/wheels `prepare_sdk.py:prepare_rust_pyo3`."""
    raw = subprocess.check_output(
        [str(tc / "rustc/bin/rustc"), "-Z", "unstable-options", "--print", "target-spec-json", "--target", TRIPLE],
        env=dict(os.environ, RUSTC_BOOTSTRAP="1"),
        text=True,
    )
    spec = json.loads(raw)
    spec.pop("is-builtin", None)
    spec["relocation-model"] = "pic"
    spec["position-independent-executables"] = True
    spec["dynamic-linking"] = True
    spec["has-rpath"] = True
    spec["crt-static-default"] = False
    spec["crt-static-respected"] = True
    spec["crt-static-allows-dylibs"] = True
    spec["dll-prefix"] = "lib"
    spec["dll-suffix"] = ".so"
    if spec.get("tls-model") == "local-exec":
        spec["tls-model"] = "local-dynamic"
    target_json = sdk / f"pic-target/{TRIPLE}.json"
    target_json.parent.mkdir(parents=True, exist_ok=True)
    target_json.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")

    sysroot = tc / "sysroot"
    linker_py = sdk / "wasm64_rust_pic_linker.py"
    linker_py.write_text(
        f"""#!/usr/bin/env python3
import os, subprocess, sys
args = [a for a in sys.argv[1:] if a != "-static" and not a.startswith("--target=")]
if os.environ.get("WASMOS_LINK_LOG"):
    with open(os.environ["WASMOS_LINK_LOG"], "a") as f:
        f.write(repr(args) + "\\n")
cmd = [
    {str(tc / 'llvm/bin/clang')!r},
    "-shared",
    "--target={TRIPLE}",
    {f'--sysroot={sysroot}'!r},
    {f'-L{sysroot / "lib"}'!r},
    *args,
    {str(sysroot / 'lib/libclang_rt.builtins-wasm64.a')!r},
]
sys.exit(subprocess.call(cmd))
""",
        encoding="utf-8",
    )
    linker_py.chmod(0o755)
    linker_sh = sdk / "wasm64-rust-pic-linker.sh"
    linker_sh.write_text(f'#!/bin/sh\nexec python3 "{linker_py}" "$@"\n', encoding="utf-8")
    linker_sh.chmod(0o755)
    return target_json, linker_sh


# --- sources and patches --------------------------------------------------------------------


def checkout(entry: dict, work: pathlib.Path) -> pathlib.Path:
    src = work / "src" / f"{entry['name']}"
    stamp = src / ".wasmos-patched"
    # A build rewrites Cargo.lock with the `[patch]` path sources, which hides the locked
    # crates.io versions from `crate_overrides`: every build starts from the checkout's lock.
    lock_copy = src / ".wasmos-Cargo.lock"
    if src.is_dir() and not (stamp.is_file() and lock_copy.is_file()):
        shutil.rmtree(src)
    if not src.is_dir():
        src.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--depth", "1", "--branch", entry["tag"], entry["git"], src])
        if entry.get("patches"):
            for patch in sorted((PATCHES / entry["patches"]).glob("*.patch")):
                run(["git", "apply", "--verbose", patch], cwd=src)
        shutil.copy2(src / "Cargo.lock", lock_copy)
        stamp.write_text("ok\n")
    else:
        shutil.copy2(lock_copy, src / "Cargo.lock")
    return src


def locked_versions(lock: pathlib.Path) -> dict[str, list[str]]:
    """crates.io packages of a Cargo.lock: name -> versions."""
    out: dict[str, list[str]] = {}
    for pkg in tomllib.loads(lock.read_text(encoding="utf-8")).get("package") or []:
        if str(pkg.get("source", "")).startswith("registry+"):
            out.setdefault(pkg["name"], []).append(pkg["version"])
    return out


def fetch_crate(name: str, version: str, dest_dir: pathlib.Path) -> pathlib.Path:
    dst = dest_dir / f"{name}-{version}"
    if dst.is_dir():
        shutil.rmtree(dst)
    dest_dir.mkdir(parents=True, exist_ok=True)
    url = f"https://static.crates.io/crates/{name}/{name}-{version}.crate"
    print(f"Downloading {url}", flush=True)
    with urllib.request.urlopen(url, timeout=300) as resp:
        data = resp.read()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for member in tf.getmembers():
            if member.name.startswith("/") or ".." in pathlib.PurePosixPath(member.name).parts:
                raise SystemExit(f"{name}-{version}.crate: unsafe path {member.name}")
        tf.extractall(dest_dir)
    if not dst.is_dir():
        raise SystemExit(f"{name}-{version}.crate did not unpack to {dst}")
    return dst


def crate_overrides(src: pathlib.Path, work: pathlib.Path) -> list[str]:
    """`--config` arguments for every patched crate the lockfile takes from crates.io."""
    locked = locked_versions(src / "Cargo.lock")
    args: list[str] = []
    out_dir = work / "crate-patches"
    for patch_dir in sorted(p for p in CRATE_PATCHES.iterdir() if p.is_dir()):
        name = patch_dir.name
        versions = locked.get(name, [])
        for ver in versions:
            crate = fetch_crate(name, ver, out_dir / src.name)
            for patch in sorted(patch_dir.glob("*.patch")):
                run(["patch", "-p1", "--forward", "--batch", "-i", patch], cwd=crate)
            # One `[patch]` entry per locked version; a second one needs its own key.
            key = name if len(versions) == 1 else f'"{name}-{ver}"'
            args += ["--config", f'patch.crates-io.{key}.path="{crate}"']
            if len(versions) > 1:
                args += ["--config", f'patch.crates-io.{key}.package="{name}"']
    return args


def libc_override(base_libc: pathlib.Path, src: pathlib.Path, work: pathlib.Path) -> pathlib.Path:
    """The toolchain's patched `libc`, renumbered when the lockfile pins a newer 0.2.x
    (as wasmos-pkgs/wheels `prepare_libc_override`); never below the toolchain's own."""
    base_ver = re.search(r'^version\s*=\s*"([^"]+)"', (base_libc / "Cargo.toml").read_text(), re.M)
    locked = sorted(locked_versions(src / "Cargo.lock").get("libc", []), key=lambda v: tuple(map(int, v.split("."))))
    if not base_ver or not locked:
        return base_libc
    newest = locked[-1]
    if tuple(map(int, newest.split("."))) <= tuple(map(int, base_ver.group(1).split("."))):
        return base_libc
    dst = work / "libc-overrides" / f"libc-{newest}"
    if not dst.is_dir():
        shutil.copytree(base_libc, dst)
        toml = dst / "Cargo.toml"
        toml.write_text(re.sub(r'^version\s*=\s*"[^"]+"', f'version = "{newest}"', toml.read_text(), count=1, flags=re.M))
    return dst


# --- build ----------------------------------------------------------------------------------


def build_napi_rs(entry: dict, sdk: pathlib.Path, work: pathlib.Path) -> pathlib.Path:
    tc = ensure_toolchain(sdk)
    target_json, linker_sh = write_target_and_linker(sdk, tc)
    src = checkout(entry, work)
    rustc_prefix = tc / "rustc"
    cargo = rustc_prefix / "bin/cargo"

    env = os.environ.copy()
    env["PATH"] = f"{tc / 'bin'}:{rustc_prefix / 'bin'}:{env.get('PATH', '')}"
    env["RUSTC"] = str(rustc_prefix / "bin/rustc")
    for var in ("RUSTUP_TOOLCHAIN", "RUSTFLAGS", "CARGO_BUILD_RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS"):
        env.pop(var, None)
    env["RUSTC_BOOTSTRAP"] = "1"
    env["__CARGO_TESTS_ONLY_SRC_ROOT"] = str(rustc_prefix / "lib/rustlib/src/rust/library")
    env[f"CC_{TRIPLE_ENV}"] = str(tc / f"bin/{TRIPLE}-clang")
    env[f"CXX_{TRIPLE_ENV}"] = str(tc / f"bin/{TRIPLE}-clang++")
    env[f"AR_{TRIPLE_ENV}"] = str(tc / f"bin/{TRIPLE}-ar")
    env[f"CFLAGS_{TRIPLE_ENV}"] = "-O2 -fPIC"
    env[f"CXXFLAGS_{TRIPLE_ENV}"] = "-O2 -fPIC"
    env["CARGO_PROFILE_RELEASE_LTO"] = "fat"
    env["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"] = "1"
    env["CARGO_PROFILE_RELEASE_DEBUG"] = "false"
    env["CARGO_PROFILE_RELEASE_STRIP"] = "none"
    env["CARGO_PROFILE_RELEASE_PANIC"] = "abort"
    env[f"CARGO_TARGET_{TRIPLE_ENV.upper()}_LINKER"] = str(linker_sh)
    env[f"CARGO_TARGET_{TRIPLE_ENV.upper()}_RUSTFLAGS"] = (
        f"--sysroot={rustc_prefix} -C relocation-model=pic --cfg rustix_use_libc"
    )

    libc_dir = libc_override(rustc_prefix / "share/wasmos/libc", src, work)
    patch_args = ["--config", f'patch.crates-io.libc.path="{libc_dir}"', *crate_overrides(src, work)]
    manifest = src / "Cargo.toml"
    run([cargo, "update", "-p", "libc", "--manifest-path", manifest, *patch_args], env=env)
    target_dir = work / "target"
    features = entry.get("features") or []
    run(
        [
            cargo,
            "rustc",
            "--release",
            "--manifest-path",
            manifest,
            "-p",
            entry["crate"],
            "--lib",
            "--crate-type",
            "cdylib",
            *(["--features", ",".join(features)] if features else []),
            *(["--no-default-features"] if entry.get("no_default_features") else []),
            "--target-dir",
            target_dir,
            "--target",
            target_json,
            *patch_args,
            "-Z",
            "build-std=core,alloc,std,panic_abort",
            "-Z",
            "json-target-spec",
        ],
        env=env,
    )
    lib_name = entry.get("lib_name") or entry["crate"].replace("-", "_")
    built = target_dir / TRIPLE / "release" / f"lib{lib_name}.so"
    if not built.is_file():
        raise SystemExit(f"{entry['name']}: expected {built}")
    out = work / "out" / entry["name"] / entry["node_file"]
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, out)
    run(
        [
            tc / f"bin/{TRIPLE}-strip",
            "--strip-all",
            "--keep-section=dylink.0",
            "--keep-section=submilli.target",
            "--keep-section=submilli.fork_exports",
            out,
        ]
    )
    validate_side_module(out.read_bytes(), out.name, load_fetch_toolchain().get_abi_major(MANIFEST))
    return out


# --- validation -----------------------------------------------------------------------------


def _uleb(buf: bytes, i: int) -> tuple[int, int]:
    res = shift = 0
    while True:
        b = buf[i]
        i += 1
        res |= (b & 0x7F) << shift
        if not b & 0x80:
            return res, i
        shift += 7


def _name(buf: bytes, i: int) -> tuple[str, int]:
    n, i = _uleb(buf, i)
    return buf[i : i + n].decode("utf-8", "replace"), i + n


def wasm_summary(raw: bytes) -> dict:
    """Custom sections, imports (module, name), exports and memory64 flag of a wasm module."""
    if not raw.startswith(b"\0asm\x01\0\0\0"):
        raise ValueError("not a WebAssembly module")
    info: dict = {"custom": {}, "imports": [], "exports": [], "memory64": False}
    i = 8
    while i < len(raw):
        sid = raw[i]
        size, i = _uleb(raw, i + 1)
        end = i + size
        if sid == 0:
            name, p = _name(raw, i)
            info["custom"].setdefault(name, raw[p:end])
        elif sid == 2:
            count, p = _uleb(raw, i)
            for _ in range(count):
                mod, p = _name(raw, p)
                field, p = _name(raw, p)
                kind = raw[p]
                p += 1
                if kind == 0:
                    _, p = _uleb(raw, p)
                elif kind in (1, 2):
                    if kind == 1:
                        p += 1
                    flags, p = _uleb(raw, p)
                    _, p = _uleb(raw, p)
                    if flags & 1:
                        _, p = _uleb(raw, p)
                    if kind == 2 and flags & 4:
                        info["memory64"] = True
                elif kind == 3:
                    p += 2
                elif kind == 4:
                    _, p = _uleb(raw, p + 1)
                info["imports"].append((mod, field))
        elif sid == 7:
            count, p = _uleb(raw, i)
            for _ in range(count):
                field, p = _name(raw, p)
                _, p = _uleb(raw, p + 1)
                info["exports"].append(field)
        i = end
    return info


def validate_side_module(raw: bytes, what: str, abi_major: int) -> None:
    info = wasm_summary(raw)
    first_custom = raw[8] == 0 and _name(raw, _uleb(raw, 9)[1])[0] == "dylink.0"
    if not first_custom:
        raise SystemExit(f"{what}: not a side module (no leading dylink.0 section)")
    if not info["memory64"]:
        raise SystemExit(f"{what}: does not import a 64-bit memory (not wasm64)")
    target = info["custom"].get("submilli.target", b"")
    if len(target) < 6 or target[:4] != b"smli":
        raise SystemExit(f"{what}: missing submilli.target section")
    got = int.from_bytes(target[4:6], "little")
    if got != abi_major:
        raise SystemExit(f"{what}: submilli.target ABI major {got}, expected {abi_major}")
    if REQUIRED_EXPORT not in info["exports"]:
        raise SystemExit(f"{what}: does not export {REQUIRED_EXPORT}")
    unwind = [f"{m}.{f}" for m, f in info["imports"] if f.startswith("_Unwind_")]
    if unwind:
        raise SystemExit(f"{what}: unresolved unwind imports {unwind}")
    print(f"{what}: wasm64 side module, ABI v{got}, exports {REQUIRED_EXPORT}", flush=True)


# --- packing --------------------------------------------------------------------------------


def pack(entry: dict, node: pathlib.Path, src: pathlib.Path, dist: pathlib.Path) -> pathlib.Path:
    pkg = {
        "name": entry["npm"],
        "version": entry["version"],
        "description": entry.get("description", ""),
        "main": entry["node_file"],
        "files": [entry["node_file"]],
        "os": ["linux"],
        "cpu": ["riscv64"],
        "libc": ["musl"],
        "license": entry.get("license", ""),
        "repository": {"type": "git", "url": "git+https://github.com/wasmos-pkgs/node-addons.git"},
        "wasmos": {"upstream": entry["git"], "tag": entry["tag"], "crate": entry["crate"]},
    }
    files: dict[str, bytes] = {
        "package/package.json": (json.dumps(pkg, indent=2) + "\n").encode(),
        f"package/{entry['node_file']}": node.read_bytes(),
    }
    for lic in ("LICENSE", "LICENSE.md", "LICENSE-MIT"):
        if (src / lic).is_file():
            files["package/LICENSE"] = (src / lic).read_bytes()
            break
    dist.mkdir(parents=True, exist_ok=True)
    out = dist / tarball_name(entry["npm"], entry["version"])
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name, data in sorted(files.items()):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = PACK_MTIME
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
    with out.open("wb") as f, gzip.GzipFile(fileobj=f, mode="wb", mtime=PACK_MTIME, filename="") as gz:
        gz.write(buf.getvalue())
    return out


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("names", nargs="?", default="all", help="comma-separated catalog names, or 'all'")
    ap.add_argument("--list", action="store_true", help="print the catalog names as JSON and exit")
    ap.add_argument("--dist-dir", type=pathlib.Path, default=REPO_ROOT / "dist")
    ap.add_argument("--work-dir", type=pathlib.Path, default=REPO_ROOT / "build")
    ap.add_argument("--sdk-dir", type=pathlib.Path, default=None, help="default: <work-dir>/sdk")
    ap.add_argument("--continue-on-error", action="store_true")
    args = ap.parse_args()

    catalog = load_catalog()
    if args.list:
        print(json.dumps([e["name"] for e in catalog]))
        return
    wanted = [n.strip() for n in args.names.split(",") if n.strip()]
    entries = catalog if wanted == ["all"] else [e for e in catalog if e["name"] in wanted]
    missing = set(wanted) - {e["name"] for e in catalog} - {"all"}
    if missing:
        raise SystemExit(f"not in addons.toml: {sorted(missing)}")

    work = args.work_dir.resolve()
    sdk = (args.sdk_dir or work / "sdk").resolve()
    dist = args.dist_dir.resolve()
    failed: list[str] = []
    for entry in entries:
        t0 = time.time()
        print(f"=== {entry['name']}: {entry['npm']}@{entry['version']} ({entry['git']} {entry['tag']})", flush=True)
        try:
            node = build_napi_rs(entry, sdk, work)
            tgz = pack(entry, node, work / "src" / entry["name"], dist)
        except (subprocess.CalledProcessError, SystemExit, OSError) as err:
            if not args.continue_on_error:
                raise
            print(f"FAILED {entry['name']}: {err}", flush=True)
            failed.append(entry["name"])
            continue
        report = {
            "name": entry["name"],
            "npm": entry["npm"],
            "version": entry["version"],
            "tarball": tgz.name,
            "sha256": sha256(tgz),
            "size": tgz.stat().st_size,
            "node_file": entry["node_file"],
            "node_size": node.stat().st_size,
            "seconds": round(time.time() - t0),
        }
        (dist / f"report-{entry['name']}.json").write_text(json.dumps(report, indent=2) + "\n")
        print(f"Packed {tgz} ({report['size']} bytes, .node {report['node_size']} bytes)", flush=True)
    if failed:
        raise SystemExit(f"failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
