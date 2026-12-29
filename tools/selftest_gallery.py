# -*- coding: utf-8 -*-
"""
图库自检（可重复运行 · 只读，跑完会把扫描目录还原成 Krea2 单目录）

用法：
    python selftest_gallery.py                 # 测 127.0.0.1:8777
    python selftest_gallery.py --port 8778

覆盖点（都是踩过坑或容易被改坏的地方）：
  1. 列表接口能出图、带尺寸、按时间倒序
  2. 缩略图 / 原图 / 元数据（提示词）三个接口都通
  3. **多根目录的越界防护**：从 root1 用 .. 爬回 root0 必须被 403（新增目录后最容易破的一处）
  4. 非法 root 序号 / 乱七八糟的 k 一律 403
  5. 改扫描目录：加目录后总数应增加、条目 root 字段正确
  6. 全非法路径时**保持原样**，不把图库变成空壳
  7. 系统文件夹对话框的 PowerShell 通路可用（COM 能起、UTF-8 往返不乱码，但不真弹窗）
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from urllib.parse import quote

PASS, FAIL = [], []


def _tiny_png():
    """造一张 4×4 的真 PNG —— 必须是能真的被 PIL 打开的，否则测不出缩略图那条路。"""
    def chunk(t, d):
        c = t + d
        return struct.pack(">I", len(d)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * 4 for _ in range(4))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _recycle_count(path_hint):
    """数该盘回收站里的 $R 条目 —— 用来证明文件是「进了回收站」而不是「被永久删除」。"""
    drive = str(Path(path_hint).drive or "C:")
    return len(glob.glob(f"{drive}\\$Recycle.Bin\\*\\$R*"))


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append((name, detail))
    print(f"  {'✓' if ok else '✗'} {name}" + (f"   {detail}" if detail else ""))


class Api:
    def __init__(self, base):
        # 本机一律绕开系统代理，否则 localhost 请求会被代理吞掉
        self.op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.base = base.rstrip("/")

    def get(self, path, raw=False):
        with self.op.open(self.base + path, timeout=60) as r:
            b = r.read()
            return b if raw else json.loads(b)

    def post(self, path, obj):
        req = urllib.request.Request(
            self.base + path, method="POST",
            data=json.dumps(obj).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with self.op.open(req, timeout=600) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def code(self, path):
        try:
            with self.op.open(self.base + path, timeout=60) as r:
                r.read(1)
                return r.status
        except urllib.error.HTTPError as e:
            return e.code


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    api = Api(f"http://{a.host}:{a.port}")

    print(f"\n目标 {api.base}\n" + "=" * 64)

    # ---------- 0. 连通 + 记录初始状态 ----------
    try:
        roots0 = api.get("/api/roots")["roots"]
    except Exception as e:
        print(f"[致命] 连不上服务：{e}")
        return 2
    check("服务连通", True, f"当前 {len(roots0)} 个目录")
    check("初始至少有一个扫描目录", len(roots0) >= 1, str(roots0))

    MAIN = roots0[0]

    # ---------- 1. 列表 ----------
    print("\n[1] 列表接口")
    lst = api.get("/api/list?force=1")
    items = lst["items"]
    check("返回条目", len(items) > 0, f"{len(items)} 张 / {lst['bytes'] / 2**30:.2f} GB")
    check("带分辨率", all(i.get("w") and i.get("h") for i in items[:50]),
          f"示例 {items[0]['w']}×{items[0]['h']}")
    check("按时间倒序", all(items[i]["mtime"] >= items[i + 1]["mtime"]
                        for i in range(min(50, len(items) - 1))))
    check("mtime 合理（不是 0 或未来时间）",
          all(1_500_000_000 < i["mtime"] < 4_000_000_000 for i in items[:50]))

    # ---------- 2. 三个取图接口 ----------
    print("\n[2] 取图 / 取提示词接口")
    k0 = items[0]["k"]
    check("原图 200", api.code(f"/img?k={k0}") == 200)
    tb = api.get(f"/thumb?k={k0}&s=320", raw=True)
    check("缩略图 200 且是 WebP", tb[:4] == b"RIFF" and b"WEBP" in tb[:16], f"{len(tb) / 1024:.0f} KB")
    m = api.get(f"/api/meta?k={k0}")
    check("元数据能取到提示词", bool(m.get("prompt")), f"{m.get('prompt_len')} 字 · {m.get('prompt_src')}")
    check("提示词不是 LoRA 标签串", not m.get("prompt", "").lstrip().startswith("<lora:"))
    check("参数面板已收窄到 K2 节点",
          all(("K2" in g["group"] or "Prompt" in g["group"] or "Krea" in g["group"]
               or "Anima" in g["group"]) for g in m.get("params", [])),
          f"{[g['group'] for g in m.get('params', [])]}")
    check("首页可访问", api.code("/") == 200)

    # ---------- 3. 越界防护（单根） ----------
    print("\n[3] 路径越界防护")
    for bad in ["0%2F..%2F..%2F..%2F..%2FWindows%2Fwin.ini", "..%2F..%2Fetc%2Fpasswd",
                "9%2Fx.png", "abc", "%00", "0%2F..%2F..%2F%E5%9B%BE%E7%89%87"]:
        check(f"越界拦  {bad[:34]}", api.code(f"/img?k={bad}") == 403)

    # ---------- 4. 加目录 ----------
    print("\n[4] 增加扫描目录")
    cands = [str(Path(MAIN).parent / d) for d in ("Krea2三视图", "Anima", "SeedVR2放大")]
    extra = next((c for c in cands if Path(c).is_dir()), None)
    if extra is None:
        print("  （同级下没有可用于测试的第二个目录，跳过）")
    else:
        # 先压成单目录，拿到干净的基线 —— 否则"总数增加"这个断言会拿脏数据比
        api.post("/api/roots", {"roots": [MAIN]})
        base = api.get("/api/list?force=1")
        api.post("/api/roots", {"roots": [MAIN, extra]})
        lst2 = api.get("/api/list?force=1")
        check("总数增加", lst2["total"] > base["total"],
              f"{base['total']}（单目录）→ {lst2['total']}（加 {Path(extra).name}）")
        sub = [i for i in lst2["items"] if i["root"] == 1]
        check("新目录条目 root=1", len(sub) > 0, f"{len(sub)} 张")
        if sub:
            k1 = sub[0]["k"]
            check("新目录原图可取", api.code(f"/img?k={k1}") == 200)
            check("新目录缩略图可取", api.code(f"/thumb?k={k1}&s=320") == 200)
            # ⭐ 关键：从 root1 用 .. 爬回 root0 —— 多根目录时最容易漏的一处
            esc = quote(f"1/../../{Path(MAIN).name}/{Path(sub[0]['rel']).name}", safe="")
            check("多根越界（root1 爬回 root0）被拦", api.code(f"/img?k={esc}") == 403)
        st, r = api.post("/api/roots", {"roots": [MAIN, "C:\\__不存在的目录__\\xyz"]})
        check("无效路径被忽略且不报错", r.get("ok") is True and len(r["roots"]) == 1,
              f"bad={r.get('bad')}")

    # ---------- 5. 全非法 → 保持原样 ----------
    print("\n[5] 异常输入")
    before = api.get("/api/roots")["roots"]
    st, r = api.post("/api/roots", {"roots": ["C:\\__没有这个目录__\\nope"]})
    check("全非法时显式拒绝", r.get("ok") is False)
    check("全非法时不改坏配置", api.get("/api/roots")["roots"] == before)
    check("roots 不是数组 → 400", api.post("/api/roots", {"roots": "abc"})[0] == 400)

    # ---------- 6. 系统目录选择器通路 ----------
    print("\n[6] 系统文件夹对话框通路（只验通路，不真弹窗）")
    ps = ("$ErrorActionPreference='Stop';"
          "$sh=New-Object -ComObject Shell.Application;"
          "if($sh.BrowseForFolder){'COM-OK'}")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-Command", ps],
                             capture_output=True, timeout=90,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        check("Shell.Application 可用（能弹文件夹框）", b"COM-OK" in out.stdout,
              out.stdout.decode("utf-8", "replace").strip()[:60])
    except Exception as e:
        check("Shell.Application 可用（能弹文件夹框）", False, str(e))

    tmp = Path(__file__).resolve().parent / ".cache" / "_enc_probe.txt"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    probe = "S:\\ComfyUI LX\\output\\图片\\中文目录测试"
    # 用和服务端**完全相同**的写法，这样这里过了那边才算真的过
    ps2 = ("[IO.File]::WriteAllText('%s','%s',(New-Object System.Text.UTF8Encoding($false)))"
           % (str(tmp).replace("'", "''"), probe.replace("'", "''")))
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps2],
                       capture_output=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        got = tmp.read_text(encoding="utf-8-sig")
        check("中文路径经 PowerShell 往返不乱码", got == probe, repr(got))
        check("读回的路径不带 BOM", not got.startswith("\ufeff"), repr(got[:4]))
    except Exception as e:
        check("中文路径经 PowerShell 往返不乱码", False, str(e))
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass

    # ---------- 7. 删除 → 回收站（★ 全程在自建临时目录里做，绝不碰真实出图） ----------
    print("\n[7] 删除（移入回收站）")
    # ⚠️ 沙箱必须建在**和出图目录同一块盘**上：tempfile 默认落在 C 盘，
    #    而回收站是每盘一个，数 S 盘的 $Recycle.Bin 会数不到，得出"没进回收站"的错误结论。
    sand = Path(__file__).resolve().parent.parent / "_tmp_deltest"
    shutil.rmtree(sand, ignore_errors=True)
    sand.mkdir(parents=True, exist_ok=True)
    try:
        names = []
        for i in range(3):
            p = sand / f"自检删除_{i}.png"
            p.write_bytes(_tiny_png())
            names.append(p.name)
        api.post("/api/roots", {"roots": [MAIN, str(sand)]})
        subs = [i for i in api.get("/api/list?force=1")["items"] if i["root"] == 1]
        check("临时目录的 3 张已出现在列表", len(subs) == 3, f"{len(subs)} 张")
        keys = [i["k"] for i in subs]
        rb0 = _recycle_count(MAIN)
        st, r = api.post("/api/delete", {"keys": keys})
        left = [n for n in names if (sand / n).exists()]
        check("删除接口返回 ok", r.get("ok") is True, str(r))
        check("3 张全部从磁盘移走", r.get("deleted") == 3 and not left,
              f"deleted={r.get('deleted')} 残留={left}")
        check("★ 确实进了回收站（可恢复，不是永久删除）",
              _recycle_count(MAIN) - rb0 >= 3, f"{rb0} → {_recycle_count(MAIN)}")
        check("删除后列表里不再出现",
              not [i for i in api.get("/api/list?force=1")["items"] if i["root"] == 1])
        # 异常路径：绝不能因为参数脏就误删别的东西
        st, r = api.post("/api/delete", {"keys": ["1/../../../../../../Windows/win.ini"]})
        check("越界 key 只记为 illegal，不误删任何文件",
              r.get("deleted") == 0 and r.get("illegal") == 1, str(r))
        check("空 keys → 400", api.post("/api/delete", {"keys": []})[0] == 400)
        st, r = api.post("/api/delete", {"keys": [f"1/x{i}.png" for i in range(201)]})
        check("超过单次上限 → 拒绝", r.get("ok") is False, str(r.get("msg")))
        check("沙箱目录里的其它文件未被波及", len(list(sand.iterdir())) == 0,
              f"剩余 {[p.name for p in sand.iterdir()]}")
    finally:
        shutil.rmtree(sand, ignore_errors=True)

    # ---------- 还原 ----------
    print("\n[8] 还原初始扫描目录")
    st, r = api.post("/api/roots", {"roots": roots0})
    check("已还原", api.get("/api/roots")["roots"] == roots0, str(roots0))
    check("还原后列表正常", api.get("/api/list?force=1")["total"] > 0)

    print("\n" + "=" * 64)
    print(f"通过 {len(PASS)} · 失败 {len(FAIL)}")
    for n, d in FAIL:
        print(f"  ✗ {n}  {d}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
