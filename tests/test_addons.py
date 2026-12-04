"""Unit tests for the addon pipeline that need no toolchain or network."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import tarfile
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_addon", ROOT / "scripts/build_addon.py")
ba = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(ba)


def leb(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def name(s: str) -> bytes:
    return leb(len(s)) + s.encode()


def section(sid: int, payload: bytes) -> bytes:
    return bytes([sid]) + leb(len(payload)) + payload


def side_module(abi: int = 2, export: str = "napi_register_wasm_v1", imports: tuple = ()) -> bytes:
    dylink = section(0, name("dylink.0") + b"\x01\x04\x00\x00\x00\x00")
    imps = [name("submilli") + name("memory") + b"\x02\x04" + leb(0)]  # memory64, min 0
    imps += [name("env") + name(f) + b"\x00" + leb(0) for f in imports]
    imp = section(2, leb(len(imps)) + b"".join(imps))
    exp = section(7, leb(1) + name(export) + b"\x00" + leb(0))
    target = section(0, name("submilli.target") + b"smli" + abi.to_bytes(2, "little") + b"\x00\x00")
    return b"\0asm\x01\0\0\0" + dylink + imp + exp + target


class CatalogTest(unittest.TestCase):
    def test_catalog_entries_are_complete(self) -> None:
        entries = ba.load_catalog()
        self.assertTrue(entries)
        for e in entries:
            self.assertTrue(e["node_file"].endswith(".node"))
            if e.get("patches"):
                self.assertTrue(sorted((ROOT / "patches" / e["patches"]).glob("*.patch")), e["name"])

    def test_tarballs_are_unique(self) -> None:
        names = [ba.tarball_name(e["npm"], e["version"]) for e in ba.load_catalog()]
        self.assertEqual(len(names), len(set(names)))

    def test_tarball_name_follows_npm_pack(self) -> None:
        self.assertEqual(
            ba.tarball_name("@rolldown/binding-linux-riscv64-musl", "1.2.14"),
            "rolldown-binding-linux-riscv64-musl-1.2.14.tgz",
        )
        self.assertEqual(ba.tarball_name("plain", "1.0.0"), "plain-1.0.0.tgz")

    def test_crate_patches_are_unified_diffs(self) -> None:
        dirs = [p for p in (ROOT / "patches/crates").iterdir() if p.is_dir()]
        self.assertEqual({p.name for p in dirs}, {"linux-raw-sys", "rustix", "napi", "napi-sys"})
        for d in dirs:
            for patch in d.glob("*.patch"):
                text = patch.read_text()
                self.assertIn("\n--- a/", text, patch)
                self.assertIn("\n+++ b/", text, patch)


class ValidateTest(unittest.TestCase):
    def test_accepts_side_module(self) -> None:
        ba.validate_side_module(side_module(), "ok.node", 2)

    def test_rejects_wrong_abi(self) -> None:
        with self.assertRaises(SystemExit):
            ba.validate_side_module(side_module(abi=1), "abi.node", 2)

    def test_rejects_missing_initializer(self) -> None:
        with self.assertRaises(SystemExit):
            ba.validate_side_module(side_module(export="napi_register_module_v1"), "init.node", 2)

    def test_rejects_unwind_imports(self) -> None:
        with self.assertRaises(SystemExit):
            ba.validate_side_module(side_module(imports=("_Unwind_RaiseException",)), "unwind.node", 2)

    def test_rejects_non_side_module(self) -> None:
        raw = side_module()
        main = b"\0asm\x01\0\0\0" + raw[8 + 2 + raw[9] :]
        with self.assertRaises(SystemExit):
            ba.validate_side_module(main, "main.node", 2)


class PackTest(unittest.TestCase):
    def test_pack_layout(self) -> None:
        entry = {
            "name": "x",
            "npm": "@scope/addon-linux-riscv64-musl",
            "version": "1.0.0",
            "node_file": "addon.linux-riscv64-musl.node",
            "git": "https://example.invalid/x.git",
            "tag": "v1.0.0",
            "crate": "x",
            "license": "MIT",
        }
        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td)
            node = tdir / entry["node_file"]
            node.write_bytes(side_module())
            (tdir / "LICENSE").write_text("MIT\n")
            tgz = ba.pack(entry, node, tdir, tdir / "dist")
            self.assertEqual(tgz.name, "scope-addon-linux-riscv64-musl-1.0.0.tgz")
            first = tgz.read_bytes()
            tgz2 = ba.pack(entry, node, tdir, tdir / "dist2")
            self.assertEqual(first, tgz2.read_bytes(), "tarballs are reproducible")
            with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as tf:
                names = sorted(tf.getnames())
                pkg = json.loads(tf.extractfile("package/package.json").read())
        self.assertEqual(names, ["package/LICENSE", "package/addon.linux-riscv64-musl.node", "package/package.json"])
        self.assertEqual(pkg["main"], entry["node_file"])
        self.assertEqual((pkg["os"], pkg["cpu"], pkg["libc"]), (["linux"], ["riscv64"], ["musl"]))


if __name__ == "__main__":
    unittest.main()
