#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网络结构指纹：只看"形状"（token 个数与长度序列），不看值。

用途：证明改动只发生在字面上——网络骨架（分支数、指令数、各字段宽度）没变。
这比 ldspec 的 span/body_len 更细一层：span 相同但 token 重组也会被抓出来。

用法:
  python ldstruct.py show <file.LD>
  python ldstruct.py compare <a.LD> <b.LD>      # 退出码 0=一致 2=有差异
"""
import hashlib
import json
import sys

try:
    from . import ldtool
except ImportError:
    import ldtool

HEAD_LEN = 64  # 每个网络 body 开头的固定头（前面探测到的 11/1/0xffffffff...）


def tokens(body):
    """返回 body 里的长度前缀 token 字符串列表（跳过 64 字节头）。"""
    out = []
    j = HEAD_LEN
    while j < len(body) - 1:
        L = body[j]
        if 1 <= L < 64 and j + 1 + L <= len(body):
            try:
                s = body[j + 1:j + 1 + L].decode("utf-8")
            except UnicodeDecodeError:
                s = None
            if s is not None and all(32 <= ord(c) for c in s):
                out.append(s)
                j += 1 + L
                continue
        j += 1
    return out


def shape_of(ld):
    """每个网络一条：(token 数, 长度序列哈希, 长度序列)。"""
    res = []
    n = len(ld.comments)
    for i, (off, ln, _c) in enumerate(ld.comments):
        end = ld.comments[i + 1][0] if i + 1 < n else len(ld.raw)
        body = ld.raw[off + 3 + ln:end]
        toks = tokens(body)
        lens = [len(t.encode("utf-8")) for t in toks]
        sig = hashlib.sha256(json.dumps(lens).encode()).hexdigest()[:12]
        res.append({"index": i, "tokens": len(toks), "sig": sig, "lens": lens})
    return res


def compare(a_path, b_path):
    a = shape_of(ldtool.LD(open(a_path, "rb").read()))
    b = shape_of(ldtool.LD(open(b_path, "rb").read()))
    diffs = []
    if len(a) != len(b):
        diffs.append({"kind": "network_count", "a": len(a), "b": len(b)})
    for i in range(min(len(a), len(b))):
        if a[i]["sig"] != b[i]["sig"]:
            diffs.append({"kind": "network_shape", "index": i,
                          "a": {"tokens": a[i]["tokens"], "lens": a[i]["lens"]},
                          "b": {"tokens": b[i]["tokens"], "lens": b[i]["lens"]}})
    return {"a": a_path, "b": b_path, "identical": not diffs, "differences": diffs,
            "networks_a": len(a), "networks_b": len(b)}


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: ldstruct.py show <file> | compare <a> <b>")
    cmd = sys.argv[1]
    if cmd == "show":
        ld = ldtool.LD(open(sys.argv[2], "rb").read())
        for row in shape_of(ld)[:12]:
            print("  [%2d] tokens=%-3d sig=%s lens=%s" % (
                row["index"], row["tokens"], row["sig"], row["lens"][:10]))
        return 0
    if cmd == "compare":
        r = compare(sys.argv[2], sys.argv[3])
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0 if r["identical"] else 2
    sys.exit("unknown command")


if __name__ == "__main__":
    raise SystemExit(main())
