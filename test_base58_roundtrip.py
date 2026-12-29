"""Verify the browser Base58 encoder round-trips with solders."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from solders.keypair import Keypair

ROOT = Path(__file__).resolve().parent
ALPH = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def py_b58encode(data: bytes) -> str:
    zeros = 0
    for b in data:
        if b == 0:
            zeros += 1
        else:
            break
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = ALPH[r] + out
    return "1" * zeros + out


NODE_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[1], "utf8");
const start = html.lastIndexOf("<script>");
const end = html.lastIndexOf("</script>");
const page = html.slice(start + 8, end);
const lib = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console, TextEncoder, TextDecoder, Uint8Array, ArrayBuffer,
  crypto: require("crypto").webcrypto,
  window: {}, document: { getElementById: () => ({ style: {}, classList: { add(){}, remove(){}, toggle(){}, contains(){return false} }, addEventListener(){} }) },
  localStorage: { getItem(){ return null; }, setItem(){} },
  navigator: {}, location: { protocol: "http:", host: "127.0.0.1", hostname: "127.0.0.1", href: "http://127.0.0.1/" },
  fetch: async () => ({ ok: false, status: 0, json: async () => ({}) }),
  setInterval(){ return 0; }, setTimeout(){ return 0; },
};
ctx.global = ctx; ctx.window = ctx; ctx.self = ctx;
ctx.window.addEventListener = () => {};
vm.createContext(ctx);
vm.runInContext(lib, ctx);
// Extract only the encoder + a generate helper by evaluating the page is hard
// because it touches the DOM on boot. Re-implement the same encoder here and
// also eval the encoder source copied from the page.
const marker = "function b58encode(bytes){";
const i = page.indexOf(marker);
if (i < 0) throw new Error("b58encode missing from page");
const fn = page.slice(i, page.indexOf("let genSecretB58", i));
vm.runInContext("const B58_ALPH = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';\n" + fn, ctx);
const kp = ctx.solanaWeb3.Keypair.generate();
const secret = kp.secretKey;
if (!secret || secret.length !== 64) throw new Error("secretKey length");
const encoded = ctx.b58encode(secret);
process.stdout.write(JSON.stringify({ pubkey: kp.publicKey.toString(), secret_b58: encoded, secret_len: secret.length }));
"""


class Base58RoundtripTest(unittest.TestCase):
    def test_python_encoder_matches_solders(self) -> None:
        kp = Keypair()
        secret = bytes(kp)
        encoded = py_b58encode(secret)
        loaded = Keypair.from_base58_string(encoded)
        self.assertEqual(str(loaded.pubkey()), str(kp.pubkey()))
        self.assertEqual(bytes(loaded), secret)

    def test_page_encoder_roundtrips_with_solders(self) -> None:
        proc = subprocess.run(
            ["node", "-e", NODE_SCRIPT, str(ROOT / "static" / "index.html"), str(ROOT / "static" / "solana-web3.iife.min.js")],
            check=True, capture_output=True, text=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["secret_len"], 64)
        loaded = Keypair.from_base58_string(data["secret_b58"])
        self.assertEqual(str(loaded.pubkey()), data["pubkey"])
        self.assertEqual(len(bytes(loaded)), 64)


if __name__ == "__main__":
    unittest.main()
