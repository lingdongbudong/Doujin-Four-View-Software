# -*- coding: utf-8 -*-
"""
扫本机 LoRA 库，生成「LoRA 名 → 作者」索引（lora_authors.json）。

为什么要这个文件：
    图库详情页要在右下角标注「这张图用了哪个 LoRA、作者是谁」。LoRA 名本来就在
    PNG 内嵌的 API 图里（LoraLoader.lora_name / LoraManager.loras[]），但**作者名
    不在图里** —— 它只存在于本机的模型文件旁。
    便携版 exe 是发给别人看的，对方机器上没有 models/loras，所以作者名必须在
    打包前扫成一份 json 一起塞进 exe。

作者名的三个来源：
    ① safetensors 文件头 __metadata__.author / repoId
       —— 文件自身写的，是最可靠的一手信息。魔搭（ModelScope X MuseAI）训练出来的
          LoRA 都有，例：wlop_c1-st4000 → author=violetzzzz, repoId=violetzzzz/k2-wlop
    ② 同目录 *.metadata.json 里 civitai.creator.username
       —— LoraManager 从 civitai 拉的。⚠️ 同一个 LoRA 可能在 Krea/ 和 Krea2/ 各存一份
          （一份 from_civitai=true 有作者、一份 civitai_deleted=true 没有），
          所以要**扫全部副本再合并**，不能只看第一次遇到的那份。
          例：si_(wooupp)_000001000 只有 Krea/ 那份带 creator=DOngPotato。
    ③ 下面的 OVERRIDE 手填表（前两条都查不到时才用）

两条同时存在时怎么取值（这是唯一容易搞错的地方）：
    · 两边**同一个人**（忽略大小写相等）→ 用 civitai 的拼写。文件头那个是魔搭小写
      账号名（bakaff / storyaura），civitai 才是作者自己的写法（BakaFF / storyAura）。
    · 两边**不是同一个人** → 用文件头的。文件头写的是"谁训的这个文件"，
      civitai 那位很可能只是转存/搬运（例：Krea2Rella 文件头 shijingyuan0186，
      civitai 上挂的是 12snow，同一个文件两个人）。

用法：
    python make_lora_authors.py              # 扫默认目录，写 lora_authors.json
    python make_lora_authors.py --root D:/x  # 额外再扫一个 loras 根
    python make_lora_authors.py --check      # 只报告，不写文件
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import struct
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "lora_authors.json"

# 本机 LoRA 库根目录（可以加多个，也可以命令行 --root 追加）
# 仓库版不写死任何本机路径：请用 --root 指定，例如 --root "D:/ComfyUI/models/loras"
LORA_ROOTS = []

# --------------------------------------------------------------------------- #
# ③ 手填兜底：文件名 stem（小写）→ 作者
#
# 两种用法：
#   · 填名字 = 已确认的作者（联网核过 civitai / 魔搭页面，或你自己知道）
#   · 填 ""  = 文件已不在库里，允许脚本按「同系列」自动补（见 SERIES 规则）
#
# ⚠️ 只有前两个来源都查不到时才需要往这里加。加完重跑脚本即可。
# --------------------------------------------------------------------------- #
OVERRIDE = {
    # "xxx_c1-st4000": "作者名",
    #
    # 2026-12-05 核实的三个角色 LoRA：本地文件头与 metadata.json 都是空的，
    # 按文件大小在 civitai.red 上逐一精确对上（不是按名字猜）：
    #   Collei-Genshin-LoRA  114651.9296875 KB ↔ model 3014291 / ver 3421382
    #   Guoba                111645.2265625 KB ↔ model 2995188 / ver 3396874
    #   Nefer                229180.4375    KB ↔ model 3065195 / ver 3489793
    "collei-genshin-lora": "meilvxj1275",
    "guoba": "Connor233",
    "nefer": "Omniher",
}

# ④ 「文件已经不在库里、但图集里还在用」的条目。
#    这些是 v3.0 扫图库时发现的——图是用它们出的，但 .safetensors 早就删了，
#    文件头/metadata 一起没了，只能靠名字反查。查到一条补一条。
EXTRA = {
    # civitai 2762845「画风 河底9 Houtei9 style【krea2】」，文件名 houtei9_style_8000 完全对上
    "krea2_houtei9_style_8000": "zsl2636880746945",
    "houtei9_style_8000": "zsl2636880746945",
    # civitai 1377820「Add Micro Details - Concept」，Krea2 版作者 UnholyDesiresStudio
    "krea2_addmicrodetails_krea2_v1": "UnholyDesiresStudio",
    "addmicrodetails_krea2_v1": "UnholyDesiresStudio",
    # 空字符串 = 交给「同系列」规则（light_c1-st7000 与库里 light_c1-st2000 同属 bakaff/light）
    "light_c1-st7000": "",
    "z3zz4-k2-4_c1-st2000": "",
}

# 训练步数后缀：light_c1-st7000 / z3zz4-k2-4_c1-st5000 / xxx-step00001000
# 同 repo 只是步数不同的两条，作者必然相同 —— 这是唯一可以"推"的情况，别扩大。
STEP_RE = re.compile(r"(?:[_-]c\d+)?[_-]st\d+$|[_-]step\d+$", re.I)

META_SUFFIX = ".metadata.json"


# --------------------------------------------------------------------------- #
# 读取器
# --------------------------------------------------------------------------- #
def read_safetensors_meta(p: Path) -> dict:
    """读 safetensors 头部的 __metadata__（只读前 8+N 字节，不碰权重）。"""
    try:
        with open(p, "rb") as f:
            n = struct.unpack("<Q", f.read(8))[0]
            if n <= 0 or n > 100 * 1024 * 1024:      # 头不可能这么大，防脏文件
                return {}
            return json.loads(f.read(n)).get("__metadata__") or {}
    except Exception:
        return {}


def civitai_author(d: dict) -> str:
    """从 metadata.json 里挖 civitai 作者名。"""
    try:
        c = d.get("civitai") or {}
        for box in (c.get("creator"), (c.get("model") or {}).get("creator")):
            if isinstance(box, dict) and box.get("username"):
                return str(box["username"])
    except Exception:
        pass
    return ""


def civitai_url(d: dict) -> str:
    try:
        c = d.get("civitai") or {}
        mid = c.get("modelId")
        if mid:
            return f"https://civitai.com/models/{mid}"
    except Exception:
        pass
    return ""


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #
def scan(roots: list[Path]) -> dict:
    """返回 {stem_lower: entry}，以及 {rel_path_lower: stem_lower} 别名表。"""
    entries: dict = {}
    aliases: dict = {}
    files = 0

    for root in roots:
        if not root or not root.is_dir():
            print(f"  [跳过] 目录不存在：{root}")
            continue
        for dirpath, _dirs, names in os.walk(root):
            for name in names:
                if not name.lower().endswith((".safetensors", ".pt", ".ckpt")):
                    continue
                fp = Path(dirpath) / name
                if name.lower().endswith(META_SUFFIX):
                    continue
                files += 1
                stem = fp.stem
                key = stem.lower()
                rel = fp.relative_to(root).as_posix().lower()
                aliases[rel] = key
                aliases[rel.rsplit(".", 1)[0]] = key

                e = entries.setdefault(key, {
                    "n": stem, "a": "", "src": "", "m": "", "u": "", "p": "",
                    "h": "", "c": "",          # h=文件头作者 c=civitai 作者（最后再裁决）
                })
                if not e["p"]:
                    e["p"] = fp.relative_to(root).as_posix()

                # ① 文件头
                if not e["h"]:
                    md = read_safetensors_meta(fp)
                    au = str(md.get("author") or "").strip()
                    if au:
                        e["h"] = au
                        repo = str(md.get("repoId") or "").strip()
                        if repo and not e["u"]:
                            e["u"] = f"https://www.modelscope.cn/models/{repo}"

                # ② 兄弟 metadata.json（同名，可能有多份，谁先给出作者用谁）
                mp = fp.parent / (fp.name.rsplit(".", 1)[0] + META_SUFFIX)
                if mp.exists():
                    try:
                        d = json.loads(mp.read_text(encoding="utf-8"))
                    except Exception:
                        d = {}
                    if not e["c"]:
                        e["c"] = civitai_author(d)
                    if not e["u"]:
                        e["u"] = civitai_url(d)
                    mn = str(d.get("model_name") or "").strip()
                    if mn and not e["m"]:
                        e["m"] = mn

    # 裁决作者：同一个人 → 用 civitai 的拼写；不同人 → 用文件头的（训练者）
    for e in entries.values():
        h, c = e.pop("h", ""), e.pop("c", "")
        if h and c and h.casefold() == c.casefold():
            e["a"], e["src"] = c, "模型内嵌·civitai"
        elif h:
            e["a"], e["src"] = h, "模型内嵌"
        elif c:
            e["a"], e["src"] = c, "civitai"

    # ③ 手填
    for key, au in OVERRIDE.items():
        e = entries.get(key.lower())
        if e is not None and not e["a"] and au:
            e["a"], e["src"] = au, "手填"

    # ④ EXTRA：文件已不在库里的条目（按名字反查到的作者 / 交给同系列规则）
    series = {}
    for e in entries.values():
        if e["a"]:
            k = STEP_RE.sub("", e["n"].lower())
            series.setdefault(k, e)
    for nm, au in EXTRA.items():
        key = nm.lower()
        if key in entries:
            continue
        e = {"n": nm, "a": au, "src": ("手填" if au else ""), "m": "", "u": "", "p": ""}
        if not au:
            s = series.get(STEP_RE.sub("", key))
            if s:
                e["a"], e["src"] = s["a"], f"同系列（{s['n']}）"
        entries[key] = e

    # 去掉完全没信息（无作者无标题）的条目？留着 —— 名字本身还要用来显示
    for e in entries.values():
        if e["m"] == e["n"]:
            e["m"] = ""            # 标题和文件名一样就没必要重复存
    return {"loras": entries, "aliases": aliases, "n_files": files}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", action="append", default=[], help="追加一个 loras 根目录")
    ap.add_argument("--check", action="store_true", help="只统计，不写文件")
    ap.add_argument("-o", "--out", default=str(OUT))
    a = ap.parse_args()

    roots = list(LORA_ROOTS) + [Path(r) for r in a.root]
    print("[1/2] 扫描 LoRA 库 …")
    for r in roots:
        print(f"      {r}")
    res = scan(roots)
    ent = res["loras"]
    have = sum(1 for e in ent.values() if e["a"])
    print(f"      模型文件 {res['n_files']} 个 / 去重 {len(ent)} 条，其中 {have} 条有作者")

    miss = sorted(e["n"] for e in ent.values() if not e["a"])
    if miss:
        print(f"      [缺作者] {len(miss)} 条：")
        for n in miss[:40]:
            print("        ·", n)
        if len(miss) > 40:
            print(f"        … 还有 {len(miss) - 40} 条")

    doc = {
        "_note": "LoRA 名 → 作者。由 make_lora_authors.py 生成，别手改；要补作者请改脚本里的 OVERRIDE。",
        "generated": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "roots": [str(r) for r in roots],
        "loras": ent,
        "aliases": res["aliases"],
    }
    if a.check:
        print("[2/2] --check：不写文件")
        return 0
    out = Path(a.out)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[2/2] 已写出 {out}  ({out.stat().st_size / 1024:.0f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
