# wasmos-pkgs/node-addons

[![Build & Publish linux-riscv64-musl Node Addons](https://github.com/wasmos-pkgs/node-addons/actions/workflows/ci.yml/badge.svg)](https://github.com/wasmos-pkgs/node-addons/actions/workflows/ci.yml)

Prebuilt Node.js native addons for [WasmOS](https://github.com/submilli/wasm-os), packed as npm tarballs and published as GitHub Release assets.

Inside WasmOS, Node.js reports `process.platform === "linux"`, `process.arch === "riscv64"` and a musl libc. So each addon here is the **`linux-riscv64-musl`** variant of its upstream npm package, and upstream's loader finds it under the name it already expects. The `.node` file itself is not RISC-V code. It is a **wasm64 side module** (`wasm64-submilli-linux-musl`, WasmOS ABI v2) that Node's `process.dlopen` loads. WasmOS's dynamic loader binds its N-API and libc imports against `node` and `libc.so` by name, the same way it binds addons that node-gyp builds inside WasmOS.

## Catalog

[`addons.toml`](addons.toml) lists every addon:

| npm package | versions | upstream | notes |
| --- | --- | --- | --- |
| `@rolldown/binding-linux-riscv64-musl` | 1.2.14, 1.2.15 | [rolldown](https://github.com/rolldown/rolldown) `crates/rolldown_binding` | the binding behind `rolldown`, and through it Vite 8 and Vitest; built with musl malloc (`default_global_allocator`) |
| `@oxfmt/binding-linux-riscv64-musl` | 0.74.0 | [oxc](https://github.com/oxc-project/oxc) `apps/oxfmt` (tag `oxfmt_v0.74.0`) | the binding behind `oxfmt`; built without the `allocator` feature (musl malloc, no mimalloc) |

The release is [`addons-v2`](https://github.com/wasmos-pkgs/node-addons/releases/tag/addons-v2), named for the WasmOS ABI major as in [wasmos-pkgs/wheels](https://github.com/wasmos-pkgs/wheels). Each tarball is a release asset named the way `npm pack` names it:

```
https://github.com/wasmos-pkgs/node-addons/releases/download/addons-v2/rolldown-binding-linux-riscv64-musl-1.2.14.tgz
```

`addons.json` in the same release lists every tarball with its sha256 and size.

## Usage

rolldown 1.2.14 does not list `@rolldown/binding-linux-riscv64-musl` among its optional dependencies, so your project has to add it. The tarball's `package.json` declares `os: ["linux"]`, `cpu: ["riscv64"]` and `libc: ["musl"]`, so package managers install it only inside WasmOS (or when you ask for that platform).

### pnpm

Add it to rolldown's optional dependencies with `packageExtensions`, in `pnpm-workspace.yaml`:

```yaml
packageExtensions:
  rolldown@1.2.14:
    optionalDependencies:
      "@rolldown/binding-linux-riscv64-musl": "https://github.com/wasmos-pkgs/node-addons/releases/download/addons-v2/rolldown-binding-linux-riscv64-musl-1.2.14.tgz"
```

You can also put it under `"pnpm": { "packageExtensions": { ... } }` in `package.json`. Match the version to the rolldown your lockfile resolves; Vite 8.3.5 asks for `~1.2.14`.

### npm

npm has no `packageExtensions`. Add the binding to your own project instead. rolldown's loader `require`s `@rolldown/binding-linux-riscv64-musl`, and Node finds it in the top-level `node_modules`:

```json
{
  "optionalDependencies": {
    "@rolldown/binding-linux-riscv64-musl": "https://github.com/wasmos-pkgs/node-addons/releases/download/addons-v2/rolldown-binding-linux-riscv64-musl-1.2.14.tgz"
  },
  "overrides": {
    "rolldown": "1.2.14"
  }
}
```

The `overrides` entry keeps rolldown on the version the binding was built for. A binding and a rolldown of different versions are not compatible.

To prepare a `node_modules` for WasmOS on another machine, such as macOS, keep the binding an optional dependency and name the target platform: `npm install --os=linux --cpu=riscv64 --libc=musl`. npm then installs it and skips the host's own `@rolldown/binding-*`. As a regular dependency, npm refuses it on a non-matching host (`EBADPLATFORM`).

### oxfmt

oxfmt 0.74.0 already lists `@oxfmt/binding-linux-riscv64-musl` among its optional dependencies, but the one on npm is a RISC-V ELF, which WasmOS's Node cannot load (`Exec format error`). Point the dependency at the tarball instead, with an override. For pnpm, in `pnpm-workspace.yaml`:

```yaml
overrides:
  "@oxfmt/binding-linux-riscv64-musl@0.74.0": "https://github.com/wasmos-pkgs/node-addons/releases/download/addons-v2/oxfmt-binding-linux-riscv64-musl-0.74.0.tgz"
```

For npm, put the same entry under `"overrides"` in `package.json`. Keep oxfmt itself on 0.74.0.

### Without a package manager

napi-rs loaders honour `NAPI_RS_NATIVE_LIBRARY_PATH`. Point it at the `.node` file, or at the package name:

```sh
NAPI_RS_NATIVE_LIBRARY_PATH=/path/to/rolldown-binding.linux-riscv64-musl.node node build.mjs
```

### musl detection

napi-rs's loaders, npm (`npm-install-checks`) and `detect-libc`, which pnpm uses, decide between the musl and glibc builds mainly by reading `/usr/bin/ldd` and looking for `musl`. WasmOS Node's process report has no glibc version, but it lists no musl library either. So without that file the loaders pick the glibc binary, and rolldown looks for `@rolldown/binding-linux-riscv64-gnu`. The `musl` package ships a `/usr/bin/ldd` that says it is musl from rev 1 (wasmos-pkgs/packages `0886ac0`), as Alpine does. On an older rootfs, use `NAPI_RS_NATIVE_LIBRARY_PATH`, or mount such a file.

## How an addon is built

[`scripts/build_addon.py`](scripts/build_addon.py) has one driver, `napi-rs`, and everything in it is generic for napi-rs bindings:

- **Toolchain.** The release pinned by digest in [`toolchain.toml`](toolchain.toml), fetched by [`scripts/fetch-toolchain.py`](scripts/fetch-toolchain.py) (shared with wasmos-pkgs/wheels): LLVM/clang, the musl and libc++ sysroot, and rustc 1.99.1 with std for `wasm64-submilli-linux-musl`.
- **Target spec and linker.** A PIC `cdylib` target spec derived from rustc's builtin target, and a `clang -shared` linker wrapper. Rust is built with `-Z build-std`, `RUSTC_BOOTSTRAP=1` and `-C relocation-model=pic --cfg rustix_use_libc`.
- **`libc`.** The toolchain's patched `libc` crate replaces crates.io's.
- **Crate patches.** [`patches/crates/<crate>/`](patches/crates) holds patches for crates.io crates. Each one the lockfile uses is fetched at its locked version, patched, and used as a `[patch.crates-io]` override:
  - `rustix` and `linux-raw-sys` learn wasm64.
  - `napi-sys` binds N-API at load time instead of through `dlopen(NULL)`/`dlsym`.
  - `napi` exports `napi_register_wasm_v1`, the initializer WasmOS's Node looks up (`node_api.h`'s `__wasm__` branch).
- **Upstream patches.** Patches for the upstream checkout live in `patches/<addon>/`:
  - `rolldown` keeps mimalloc's C sources out of the wasm64 build.
  - `oxfmt` turns off oxc's `tail_expr_drop_order` lint. With it on, rustc 1.99.1 panics building MIR for the glue napi-derive generates for oxfmt's `async fn`s (`format`, `run_cli`, `js_text_to_doc`).
- **Build.** The build runs `cargo rustc --crate-type cdylib` with fat LTO and one codegen unit. This is required, not an optimisation:
  - napi-rs registers each `#[napi]` function and class from a `#[used]` `.init_array` static.
  - For wasm targets rustc writes no `symbols.o` that keeps such statics of dependency crates linked.
  - Without whole-program LTO, a crate that nothing else references is left out. rolldown's `oxc_parser_napi` (`parse`, `parseSync`) is one, and its functions silently go missing.
  - A plain `cargo build` of a crate that is both `lib` and `cdylib` gets no LTO at all.
- **Strip and check.** The `.node` is stripped (keeping `dylink.0`, `submilli.target` and `submilli.fork_exports`). It is then checked: it must be a wasm64 side module of the pinned ABI that exports `napi_register_wasm_v1` and has no unresolved `_Unwind_*` imports.
- **Pack.** It is packed with a `package.json` (`main` is the `.node` file) into a reproducible `npm pack`-style tarball.

To build locally (Python 3.11+, `git`, `patch`, `zstd`):

```sh
python3 scripts/build_addon.py rolldown-binding-1.2.14   # or: all
ls dist/   # rolldown-binding-linux-riscv64-musl-1.2.14.tgz  report-rolldown-binding-1.2.14.json
```

## CI

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs the unit tests, then builds every catalog entry on `ubuntu-latest`, one job per addon. On a push to `main`, or on a manual run with `publish`, it uploads the tarballs and `addons.json` to the release `addons-v<abi>`.

## Adding an addon

1. Add an `[[addon]]` entry to `addons.toml`: its npm name with the `-linux-riscv64-musl` suffix, version, git and tag, binding crate, features, and the `.node` file name the upstream loader `require`s for linux riscv64 musl.
2. Put patches for the upstream source in `patches/<name>/`. Patches for further crates.io crates go in `patches/crates/<crate>/`, which applies them to every addon that uses that crate.
3. Build it locally, then load it under WasmOS before pushing.
