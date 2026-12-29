# -*- coding: utf-8 -*-
"""
B站灵冻不冻同人四视图 · 本地离线查看器（只读，不写你的出图目录）

用途
    在浏览器里随时查看 ComfyUI 生成的图片：按时间倒序、自动刷新（默认 30 秒）、
    点开大图还能直接看到这张图所带的**完整提示词**（从 PNG 内嵌元数据里读）。

为什么不用现成的看图工具
    现成的 ComfyUIGallery 只看图不看提示词；而用户的工作流是「先生成提示词再出图」，
    提示词就嵌在 PNG 的 tEXt 块里（K2V12PromptExport / K2V3 节点的 widgets_values_named["提示词"]），
    所以这里顺手把它一起读出来 —— 看图时能直接对照/复制提示词。

设计要点（都是踩过坑之后的决定）
    1. **只绑定 127.0.0.1**，不监听 0.0.0.0：这是本地工具，不对外暴露。
    2. **路径穿越防护**：所有 p/k 参数解出来的路径必须 realpath 落在允许的根目录内，否则 403。
       因为服务端会按参数读磁盘，不做校验等于把整台机器的文件读权限开到浏览器上。
    3. **缩略图必须缓存**：原图 2~3MB、共 400+ 张，网格里直接加载原图要 1GB 流量。
       缓存键 = 路径 + mtime + size，文件一变就自动失效，不需要手动清缓存。
    4. **尺寸只在需要时读**：477 次 PIL 头部解析约 1 秒，首次扫描做一次并落盘缓存
       （`_gallery/.cache/dims.json`），之后靠 mtime+size 命中，启动就是瞬时。
    5. **元数据解析只读到 IDAT 为止**：tEXt 块总长约 250KB 且排在 IDAT 之前，
       读完就可以 break，不用把 3MB 图读完。所以「看图」快、「看提示词」也不慢。
    6. **列表带 1.5 秒 TTL 缓存**：前端每 30 秒轮询一次，加 TTL 防止同一秒内的
       并发请求把磁盘扫多遍。
    7. **提示词按四层顺序取**（严格优先级，不看长度，理由见 PROMPT_KEY_RANK 注释）：
       ① workflow 的 widgets_values_named → ② API 图的节点 inputs
       → ③ **直接读 tEXt 块**（没有 workflow 块的图只能靠这层）→ ④ 拼合采样器 positive 链。
       ⚠️ ③ 这层是 2026-10-28 补的：Anima 目录 3012 张里 2697 张没有 workflow 块
       （SaveImage 只落了 prompt+插件键），缺了它就会掉到 ④ 抓到质量词前缀。
       ⚠️ ④ 这层是 2026-11-04 补的，修的是"提示词不完整"：工作流用 StringConcatenate
       把「风格前缀 + 随机提示词」拼起来，而插件只把随机那段写进 PNG。详见 `_sampler_positive()`
       的注释。300 张随机抽样：229 张变长、71 张不变、0 张变短。
    8. **Anima 的提示词是 JSON 包装**：`{"schema":"anima-v3/pngmeta@1", ...,"positive":"..."}`
       整段塞在一个 tEXt 值里 → 必须走 `_unwrap_prompt_meta()` 剥壳，否则显示出来是一团 JSON。
    9. **参数面板同样要有兜底层**：没有 workflow 块时 widgets_values_named 不存在，
       改从 API 图的 inputs 键名重建（键名基本就是控件名）。
   10. **K2 长文出题插件（2026-11-09 补）**：`Comfyui-K2-Editorial` 把成品正文写进
       `extra_pnginfo["k2ed_prompt"]`，SaveImage 存图时又对它 json.dumps 一遍 →
       PNG 里是带引号和 Unicode 转义序列的 **JSON 字符串**，得剥第二层壳；同时正文还被
       冗余写进 API 图节点的 `inputs["k2ed_提示词"]`。两条路都登记在 PROMPT_KEY_RANK。
       ⚠️ 含中文的提示词会被 Pillow 写成 **iTXt** 而非 tEXt，所以 `read_png_text()`
       三种文本块都要认 —— 只认 tEXt 会静默丢掉整段提示词。

启动
    pythonw gallery_server.py            # 无窗口
    python  gallery_server.py --port 8777
    直接双击同目录 start_gallery.bat 也行。

⚠️ 对出图目录的写操作只有三种，且都不可逆之外没有更危险的动作：
   ① 删除 → **只进回收站**（FOF_ALLOWUNDO），不做永久删除；
   ② 移动 → 只搬文件，**绝不覆盖**同名文件（自动改成 `名字(2).png`）；
   ③ 自己的缩略图缓存（.thumbs / .cache），删掉只是下次重新生成。

另外会在脚本同目录维护两个**状态文件**（都不动图片本身）：
   · hidden.json —— 哪些图被标记为"隐藏"（网格里模糊展示），由界面上的 🙈 按钮维护；
   · config.json —— 扫描根目录 + 常用移动目标目录。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import zipfile
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse


def _safe_console():
    """控制台编码不一定是 UTF-8（中文 Windows 是 GBK），一个 emoji 就能让 print
    抛 UnicodeEncodeError 把整个进程干掉 —— 打包成 exe 双击时最容易踩到。
    统一改成「编不了就替换」，日志永远不能把服务弄死。
    ⚠️ 必须在任何 print 之前调用（下面缺 Pillow 那条也会打印）。"""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass


_safe_console()

try:
    from PIL import Image, ImageOps
except Exception:  # pragma: no cover - 只有环境缺 Pillow 才会走到
    print("[致命] 缺少 Pillow —— 缩略图要用它，装一下就行：")
    print("    pip install pillow")
    print("  装了多个 Python 的话，用同一个解释器装：python -m pip install pillow")
    raise SystemExit(2)

# --------------------------------------------------------------------------- #
# 目录：打包成 exe 后，「只读资源」和「可写状态」必须分开放
#
# ⚠️ PyInstaller 的 onefile 会把 index.html 解到临时目录（sys._MEIPASS），
#    那个目录**每次运行都是新的、退出即删**。所以：
#      · index.html 这种只读资源 → 从 _MEIPASS 读；
#      · config.json / hidden.json / .thumbs / .cache 这些要留存的状态 → 放 exe 旁边。
#    两类混在一起的话，用户配好的扫描目录一关程序就没了。
#    直接跑 .py 时两者都是脚本所在目录，行为和以前完全一致。
# --------------------------------------------------------------------------- #
def _writable(d: Path) -> bool:
    try:
        t = d / "._wtest"
        t.write_bytes(b"")
        t.unlink()
        return True
    except Exception:
        return False


APP_DIRNAME = "B站灵冻不冻四视图作品集"


def _localappdata_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_DIRNAME


def data_dir_pointer() -> Path:
    """存放位置指针。**固定在 %LOCALAPPDATA%**，不跟着数据目录跑。

    否则一旦把数据目录移到 D 盘，下次启动就找不到"当初选的是 D 盘"这件事了。
    """
    return _localappdata_root() / ".datadir"


def first_run_marker() -> Path:
    """用户已经处理过"首次选择存放位置"这件事的标记。

    与 .datadir 指针放在同一处（%LOCALAPPDATA% 根），不随数据目录迁移。
    """
    return _localappdata_root() / ".datadir_asked"


def is_first_run() -> bool:
    """还没设过位置、也没点过"就用默认" → 视为首次。"""
    try:
        if configured_data_dir() is not None:
            return False
        return not first_run_marker().exists()
    except Exception:
        return False


def mark_asked():
    try:
        p = first_run_marker()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("1", encoding="utf-8")
    except Exception:
        pass


def configured_data_dir():
    """用户指定过的存放位置；没指定 / 无效时返回 None。"""
    try:
        f = data_dir_pointer()
        if f.exists():
            t = Path(f.read_text(encoding="utf-8").strip())
            if t.is_dir() and _writable(t):
                return t
    except Exception:
        pass
    return None


def _app_dirs():
    if getattr(sys, "frozen", False):
        res = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        # 便携版原则：**exe 旁边不留任何文件**。
        # 存放位置优先级：用户指定 > %LOCALAPPDATA% > exe 旁边（兜底）。
        want = configured_data_dir()
        if want is not None:
            return res, want
        alt = _localappdata_root()
        try:
            alt.mkdir(parents=True, exist_ok=True)
            if _writable(alt):
                return res, alt
        except Exception:
            pass
        return res, Path(sys.executable).resolve().parent
    here = Path(__file__).resolve().parent
    # 直接跑 .py 时也支持 --data-dir（在 main 里覆盖），这里保持旧行为
    return here, here


RES_DIR, DATA_DIR = _app_dirs()        # RES_DIR=只读资源，DATA_DIR=可写状态
THUMB_DIR = DATA_DIR / ".thumbs"          # 缩略图缓存（可随时删）
CACHE_DIR = DATA_DIR / ".cache"           # 尺寸等小索引缓存（可随时删）
INDEX_HTML = RES_DIR / "index.html"

IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

# --------------------------------------------------------------------------- #
# 品牌 + 内置作品集
#   exe 版把「作品集」目录一起打进去（--add-data 作品集），启动时解到 DATA_DIR，
#   这样 exe 旁边一个文件都不生成，用户看到的永远是**单个 exe**。
#   解压到固定位置（而非 _MEIPASS 临时目录）是为了让 .cache/.thumbs 里的
#   绝对路径缓存跨次启动依然有效——否则每次开程序都要重扫一遍。
# --------------------------------------------------------------------------- #
APP_BRAND = "B站灵冻不冻同人四视图"
BUILTIN_DIRNAME = "灵冻不冻作品集"
BUNDLED_OUT = DATA_DIR / BUILTIN_DIRNAME    # **虚拟**根：磁盘上不存在，仅作为路径前缀
BUNDLED_SRC = RES_DIR / "作品集"             # 开发模式：磁盘上的作品集目录

# --------------------------------------------------------------------------- #
# 内置作品集：直接读 exe 尾部追加的 zip，**完全不落地**
#
# 为什么能这么干：PyInstaller 6.x 的 onefile 引导在启动时从文件末尾向前搜
# magic，容忍尾部追加数据。所以在 exe 末尾追加一个 zip，exe 照样能启动，
# 而 zipfile 也能顺着末尾的 EOCD 找到它（← 必须用 ZIP_STORED，见 make_exe.py）。
#   ⚠️ 追加体积上限实测：1.2 GB 追加后仍能正常启动（2026-12-08 探针）。
#
# 好处：升级/换机器都不会在磁盘上留一份图片副本，"禁止解包"从口头变成结构事实。
#
# v3.3 起内置作品集变成**可增可删**（exe 里的图本身改不了，所以走覆盖层）：
#   ① 移除 → 记进 bundle_removed.json（墓碑）。图还在 exe 里，但不再出现在列表，
#              「作品集管理」里能一键恢复。绝不写回 exe。
#   ② 添加 → 复制进 DATA_DIR/作品集增量，和内置图挂在同一个虚拟根下混排。
#   ③ 元数据旁注 → 图已转成 WebP（PNG 的 tEXt 块丢了），提示词/LoRA 溯源靠
#              zip 里 作品集/_meta/<rel>.json 还原，read_png_text() 自动走这条路。
# --------------------------------------------------------------------------- #
BUNDLE_ZIP = None          # zipfile.ZipFile（只读，指向 exe 自身）
BUNDLE_INDEX = {}          # rel_posix -> ZipInfo   图片（.webp）
BUNDLE_META = {}           # rel_posix -> ZipInfo   元数据旁注（<rel>.json / dims.json）
BUNDLE_DIMS = {}           # rel_posix -> [w, h]    打包时算好的尺寸，省一次全量读图
BUNDLE_PREFIX = "作品集/"
BUNDLE_META_DIR = "_meta/"

BUNDLE_ADD_DIR = DATA_DIR / "作品集增量"        # 用户后加的图（物理目录）
BUNDLE_REMOVED_FILE = DATA_DIR / "bundle_removed.json"
ADD_INDEX = {}             # rel_posix -> Path（物理文件，同名时优先于内置）
REMOVED = set()            # 被移除的内置条目（rel_posix）
_add_lock = threading.RLock()
_removed_lock = threading.RLock()
MAX_IMPORT_PER_REQUEST = 3000      # 一次导入的图片张数上限（防手滑选到整块硬盘）


def _open_bundle():
    """打开作品集 zip。

    优先级：环境变量 GALLERY_BUNDLE_ZIP（开发模式自测用，指到任意 zip 即可）
            > exe 自身（frozen）。
    开发模式下没有内置包时返回 None，行为和以前完全一致。
    """
    target = None
    cand = os.environ.get("GALLERY_BUNDLE_ZIP") or ""
    if cand:
        try:
            p = Path(cand)
            if p.is_file():
                target = p
        except Exception:
            target = None
    if target is None:
        if not getattr(sys, "frozen", False):
            return None
        target = Path(sys.executable)
    try:
        z = zipfile.ZipFile(target, "r")
    except Exception:
        return None
    try:
        if not any(n.startswith(BUNDLE_PREFIX) for n in z.namelist()):
            z.close()
            return None
    except Exception:
        z.close()
        return None
    return z


def _build_bundle_index(z):
    """拆成两份索引：图片 + 元数据旁注（_meta/ 下，扩展名 .json 不算图）。"""
    idx, meta = {}, {}
    for zi in z.infolist():
        n = zi.filename.replace("\\", "/")
        if not n.startswith(BUNDLE_PREFIX):
            continue
        rel = n[len(BUNDLE_PREFIX):]
        if not rel or rel.endswith("/"):
            continue
        if rel.startswith(BUNDLE_META_DIR):
            meta[rel[len(BUNDLE_META_DIR):]] = zi
        else:
            idx[rel] = zi
    return idx, meta


def _load_bundle_dims(z):
    """读打包时写好的 _meta/dims.json（{rel: [w, h]}）。

    有了它，首次启动不用把 1 GB 图全读一遍就能出网格——否则 2800 张要读一两分钟。
    """
    zi = BUNDLE_META.get("dims.json")
    if zi is None:
        return {}
    try:
        raw = json.loads(z.read(zi).decode("utf-8"))
        return {k: [int(v[0]), int(v[1])] for k, v in raw.items()
                if isinstance(v, (list, tuple)) and len(v) >= 2}
    except Exception:
        return {}


def _scan_add_dir():
    idx = {}
    try:
        if BUNDLE_ADD_DIR.is_dir():
            for f in BUNDLE_ADD_DIR.rglob("*"):
                if f.is_file() and f.suffix.lower() in IMG_EXT:
                    idx[f.relative_to(BUNDLE_ADD_DIR).as_posix()] = f
    except Exception:
        pass
    return idx


def refresh_add_index():
    """重新扫一遍增量目录（导入/删除后调用）。"""
    global ADD_INDEX
    idx = _scan_add_dir()
    with _add_lock:
        ADD_INDEX = idx
    return idx


def _load_removed():
    global REMOVED
    try:
        raw = json.loads(BUNDLE_REMOVED_FILE.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else (raw or {}).get("removed") or []
        REMOVED = {str(x) for x in items if str(x).strip()}
    except Exception:
        REMOVED = set()


def _save_removed_locked():
    """调用方必须已经持有 _removed_lock。"""
    try:
        BUNDLE_REMOVED_FILE.parent.mkdir(parents=True, exist_ok=True)
        BUNDLE_REMOVED_FILE.write_text(
            json.dumps({"removed": sorted(REMOVED)}, ensure_ascii=False, indent=1),
            encoding="utf-8")
    except Exception as e:
        print(f"[警告] 写 bundle_removed.json 失败（不影响本次使用）：{e}")


def is_removed(rel: str) -> bool:
    with _removed_lock:
        return rel in REMOVED


def mark_removed(rels, yes: bool = True):
    """标记 / 取消标记「已从作品集移除」。返回 (本次生效数, 当前总数)。"""
    n = 0
    with _removed_lock:
        for r in rels:
            if not r:
                continue
            if yes:
                if r not in REMOVED:
                    REMOVED.add(r)
                    n += 1
            else:
                if r in REMOVED:
                    REMOVED.discard(r)
                    n += 1
        _save_removed_locked()
        total = len(REMOVED)
    if n:
        _invalidate_list()
    return n, total


BUNDLE_ZIP = _open_bundle()
if BUNDLE_ZIP is not None:
    BUNDLE_INDEX, BUNDLE_META = _build_bundle_index(BUNDLE_ZIP)
    BUNDLE_DIMS = _load_bundle_dims(BUNDLE_ZIP)
    print(f"[作品集] 内置 zip：{len(BUNDLE_INDEX)} 张（从 exe 直接读取，不落地）"
          f"｜元数据旁注 {len(BUNDLE_META)} 份｜尺寸预置 {len(BUNDLE_DIMS)} 条")

refresh_add_index()
_load_removed()
if ADD_INDEX:
    print(f"[作品集] 增量目录：{len(ADD_INDEX)} 张 → {BUNDLE_ADD_DIR}")
if REMOVED:
    print(f"[作品集] 已移除的内置条目：{len(REMOVED)} 张（可在「作品集管理」里恢复）")


def bundle_roots():
    """内置作品集根（虚拟路径）；既没有内置 zip 也没有增量图时为空。"""
    return [BUNDLED_OUT] if (BUNDLE_INDEX or ADD_INDEX) else []


def is_bundle_root(p) -> bool:
    try:
        return Path(p) == BUNDLED_OUT or str(p).rstrip("\\/") == str(BUNDLED_OUT)
    except Exception:
        return False


def is_bundle_path(p) -> bool:
    """p 是不是内置虚拟根本身，或它下面的条目。"""
    if not (BUNDLE_INDEX or ADD_INDEX):
        return False
    try:
        q = Path(p)
        b = BUNDLED_OUT
        return q == b or b in q.parents
    except Exception:
        return False


def bundle_rel(p) -> str:
    return str(Path(p).relative_to(BUNDLED_OUT)).replace("\\", "/")


def bundle_kind(p):
    """这个虚拟路径的图来自哪：'add'（增量目录） / 'zip'（exe 内置） / None。

    ⚠️ 同名时 add 优先：用户自己后加的图应当压过内置的同名文件，
       否则「加了一张同名的想替换掉」会变成两张都看不见。
    """
    if not is_bundle_path(p):
        return None
    try:
        rel = bundle_rel(p)
    except Exception:
        return None
    if rel in ADD_INDEX:
        return "add"
    return "zip" if rel in BUNDLE_INDEX else None


def _sidecar(p):
    """取 zip 里的元数据旁注（WebP 图没有 tEXt 块，提示词全靠它）。"""
    if not BUNDLE_META or not BUNDLE_INDEX:
        return None
    try:
        if not is_bundle_path(p):
            return None
        rel = bundle_rel(p)
        if rel in ADD_INDEX:            # 增量图是原文件，自带元数据，不用旁注
            return None
        zi = BUNDLE_META.get(rel + ".json")
        if zi is None:
            return None
        obj = json.loads(BUNDLE_ZIP.read(zi).decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def fread(p) -> bytes:
    """统一读取入口：内置图从 exe 的 zip 取，增量图 / 普通文件走磁盘。"""
    if is_bundle_path(p):
        rel = bundle_rel(p)
        if rel in ADD_INDEX:
            return ADD_INDEX[rel].read_bytes()
        zi = BUNDLE_INDEX.get(rel)
        if zi is None:
            raise FileNotFoundError(f"内置条目不存在：{rel}")
        return BUNDLE_ZIP.read(zi)
    return Path(p).read_bytes()


def fopen(p):
    """给 Image.open / png 解析用的二进制流。"""
    if is_bundle_path(p):
        return io.BytesIO(fread(p))
    return open(p, "rb")


def fstat(p):
    """统一 stat：内置条目用 zip 里的时间与大小。返回 (mtime, size)。"""
    if is_bundle_path(p):
        rel = bundle_rel(p)
        if rel in ADD_INDEX:
            st = os.stat(ADD_INDEX[rel])
            return int(st.st_mtime), st.st_size
        zi = BUNDLE_INDEX.get(rel)
        if zi is None:
            raise FileNotFoundError(rel)
        try:
            mt = int(time.mktime(zi.date_time + (0, 0, -1)))
        except Exception:
            mt = 0
        return mt, zi.file_size
    st = os.stat(p)
    return int(st.st_mtime), st.st_size


def ensure_bundled():
    """兼容旧调用：现在不再解压，只返回虚拟根。"""
    if BUNDLE_INDEX or ADD_INDEX:
        return BUNDLED_OUT
    if BUNDLED_SRC.exists():
        return BUNDLED_SRC
    return None


BUNDLED_ROOT = ensure_bundled()


def cleanup_legacy_extract():
    """老版本会把图片解压到 DATA_DIR/灵冻不冻作品集（几十 MB）。
    现在图片只从 exe 里读，那份副本已经没有用了，删掉腾空间。"""
    if not BUNDLE_INDEX:
        return
    old = DATA_DIR / BUILTIN_DIRNAME
    try:
        # 唯一判据就是"磁盘上真有这个目录"。虚拟根本身 is_dir() 恒为 False。
        if old.is_dir():
            import shutil as _sh
            size = sum(f.stat().st_size for f in old.rglob("*") if f.is_file())
            _sh.rmtree(old, ignore_errors=True)
            if not old.exists():
                print(f"[作品集] 已清理旧版解压副本：{size / 1048576:.1f} MB → {old}")
    except Exception as e:
        print(f"[作品集] 清理旧副本跳过：{e}")


cleanup_legacy_extract()


# --------------------------------------------------------------------------- #
# 作品集增删（v3.3）
#   添加 = 复制进 DATA_DIR/作品集增量，目录结构原样保留（作品名/角色名/文件）
#   删除 = 内置图标记移除（可恢复）；增量图真删（进回收站，源文件另存所以不心疼）
# --------------------------------------------------------------------------- #
def _safe_subdir(name: str) -> str:
    """清洗导入目标子目录：只留最后一级 + 去掉 . / ..（防穿越）。"""
    s = str(name or "").replace("\\", "/").strip().strip("/")
    parts = [p for p in s.split("/") if p not in ("", ".", "..")]
    return parts[-1] if parts else ""


def bundle_import(src, subdir: str = "") -> dict:
    """把 src 文件夹里的图片（递归）复制进增量目录。返回统计。"""
    src_p = Path(str(src or "").strip().strip('"').strip())
    if not src_p.is_dir():
        return {"ok": False, "msg": f"不是文件夹：{src_p}"}
    try:
        if os.path.normcase(str(src_p.resolve())) == os.path.normcase(str(BUNDLE_ADD_DIR.resolve())):
            return {"ok": False, "msg": "源目录就是增量目录本身"}
    except Exception:
        pass
    base_name = _safe_subdir(subdir) or _safe_subdir(src_p.name) or "导入"
    base = BUNDLE_ADD_DIR / base_name
    ok = skip = fail = 0
    errs, added_rels = [], []
    for dirpath, dirnames, filenames in os.walk(src_p):
        dirnames.sort()
        rel_dir = Path(dirpath).relative_to(src_p)
        for fn in sorted(filenames):
            if os.path.splitext(fn)[1].lower() not in IMG_EXT:
                continue
            if ok + skip >= MAX_IMPORT_PER_REQUEST:
                if added_rels:
                    mark_removed(added_rels, False)
                    refresh_add_index()
                    _invalidate_list()
                return {"ok": True, "added": ok, "skipped": skip, "failed": fail,
                        "dir": str(base), "truncated": True,
                        "msg": f"单次最多导入 {MAX_IMPORT_PER_REQUEST} 张，已停下"}
            dst = base / rel_dir / fn
            try:
                if dst.exists():
                    skip += 1
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src_p / rel_dir / fn), str(dst))
                ok += 1
                added_rels.append(dst.relative_to(BUNDLE_ADD_DIR).as_posix())
            except Exception as e:
                fail += 1
                if len(errs) < 20:
                    errs.append(f"{fn}: {type(e).__name__}")
    if added_rels:
        mark_removed(added_rels, False)     # 同名文件以前被移除过，这次加进来就该显示
        refresh_add_index()
        _invalidate_list()
    print(f"[作品集] 导入 {ok} 张（跳过 {skip}，失败 {fail}）→ {base}")
    return {"ok": True, "added": ok, "skipped": skip, "failed": fail,
            "dir": str(base), "errors": errs}


def _unique_name(p: Path) -> Path:
    if not p.exists():
        return p
    stem, ext = os.path.splitext(p.name)
    for n in range(2, 10000):
        cand = p.with_name(f"{stem}({n}){ext}")
        if not cand.exists():
            return cand
    return p.with_name(f"{stem}_{int(time.time())}{ext}")


def bundle_upload(name: str, data: bytes, subdir: str = "") -> dict:
    """浏览器拖进来的文件：直接落进增量目录（同名不覆盖，自动加 (2)）。"""
    safe = Path(str(name or "").replace("\\", "/")).name
    if not safe or os.path.splitext(safe)[1].lower() not in IMG_EXT:
        return {"ok": False, "msg": "只收图片文件（png / jpg / webp / gif / bmp）"}
    if not data:
        return {"ok": False, "msg": "空文件"}
    base = BUNDLE_ADD_DIR
    sub = _safe_subdir(subdir)
    if sub:
        base = base / sub
    try:
        base.mkdir(parents=True, exist_ok=True)
        dst = _unique_name(base / safe)
        dst.write_bytes(data)
    except Exception as e:
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"}
    rel = dst.relative_to(BUNDLE_ADD_DIR).as_posix()
    mark_removed([rel], False)
    refresh_add_index()
    _invalidate_list()
    return {"ok": True, "saved": rel, "size": len(data)}


def bundle_removed_list() -> list:
    """已移除的内置条目（带目录、名字），供「作品集管理」列出来恢复。"""
    with _removed_lock:
        rels = sorted(REMOVED)
    out = []
    for rel in rels:
        zi = BUNDLE_INDEX.get(rel)
        d = rel.rsplit("/", 1)[0] if "/" in rel else ""
        it = {"rel": rel, "dir": d, "name": rel.rsplit("/", 1)[-1],
              "size": (zi.file_size if zi else 0), "mtime": 0}
        if zi is not None:
            try:
                it["mtime"] = int(time.mktime(zi.date_time + (0, 0, -1)))
            except Exception:
                it["mtime"] = 0
        out.append(it)
    return out


# 默认扫描目录：内置作品集优先；没有内嵌资源时保持原行为（用户自己选）。
DEFAULT_ROOTS = [BUNDLED_ROOT] if BUNDLED_ROOT else []

# 提示词字段的**严格优先级**（数字越小越优先，收窄到"确定是提示词"的键名）。
#   ⚠️ 刻意不把 "text" / "文本" / "positive" 收进来：LoRA Loader、普通文本框都叫 text，
#      一旦入选就会把 `<lora:xxx:0.8> <lora:yyy:0.6>` 这种标签串当成提示词抓出来。
#      （实测：Krea2-文生图_00015_ 的 LoRA 串 891 字 vs 真提示词 832 字，
#       按"取最长"的旧逻辑会抓错。所以这里改成按优先级取，不看长度。）
PROMPT_KEY_RANK = [
    ("提示词", 0), ("正向提示词", 1), ("prompt", 2), ("positive prompt", 3),
    ("k2v12_prompt", 4), ("k2v3_prompt", 4), ("anima_v3_prompt", 4), ("anima_v4_prompt", 4),
    # K2 长文出题插件（Comfyui-K2-Editorial）把成品正文写进 extra_pnginfo：
    #   PNG tEXt 键 `k2ed_prompt`，并往 API 图 K2EditorialBuilder 节点的
    #   inputs 里塞一份 `k2ed_提示词` 作冗余。两者内容相同，都是最终喂给模型的全文。
    #   rank 0 = 明确是成品正文，优先于任何中间片段；万一某条路缺了还有另一条兜底。
    ("k2ed_prompt", 0), ("k2ed_提示词", 0),
]
# 将来再出 anima_v5_prompt / v6、k2ed_v2_prompt 也不用改表
# （V4 改名就是漏登记这一条，才让 V4 图去抓质量词前缀）
PROMPT_KEY_RE = re.compile(r"^(?:anima_v\d+|k2ed(?:_v\d+)?)[_-]prompt$", re.I)
# ⚠️ tEXt 里的这两个键是 **ComfyUI 自己的图**（`prompt`=API 图 JSON 17KB、`workflow`=UI 图 JSON），
#    不是提示词。只在"直接读 tEXt 块"这条路里排除：另一条路是节点 inputs，键名同名的东西才是正文。
TEX_RESERVED = {"prompt", "workflow"}
# 纯 LoRA 标签串 → 不是提示词（兜底防串味）
LORA_ONLY_RE = re.compile(r"^\s*(<lora:[^>]+>\s*)+$")
# 剥掉质量词/画质词用的（判断"是不是只剩模板了"）
_QUALITY_TOKEN_RE = re.compile(
    r"^\s*(masterpiece|best quality|high quality|worst quality|normal quality|"
    r"highres|absurdres|score_\d+|anime screenshot|official art|very aesthetic|"
    r"newest|sensitive|nsfw|sfw)\s*,?\s*", re.I)


def _is_only_quality(text: str) -> bool:
    """去掉开头那串质量词模板后还剩多少。

    ⚠️ 不能只看「开头是不是质量词」 —— 绝大多数正常提示词就是
    `masterpiece, best quality, score_9, 1girl, ...` 开头，光看前缀会把
    完整提示词误标成"仅质量词"（实测 20 多张全中招）。
    """
    t = text or ""
    while True:
        m = _QUALITY_TOKEN_RE.match(t)
        if not m:
            break
        t = t[m.end():]
    return len(t.strip(" ,\n")) < 30
# 提示词"最可能的出处"节点：导出节点优先于生成器节点
EXPORT_NODE_RE = re.compile(r"(PromptExport|Generator|Export)", re.I)
# 参数面板只收跟"提示词生成"有关的节点，KSampler / SaveImage 这类一律不进
PARAM_NODE_RE = re.compile(r"(K2|Krea|Anima|Prompt|Wardrobe)", re.I)
# 参数面板里不想展示的键（中间产物 / 面板回显占位）
PARAM_SKIP_RE = re.compile(r"(_out$|_JSON$|_json$|JSON$|报告$|候选列表$|槽位|^k2v\d*_|^anima_|^提示词$)")
PARAM_MAX_LEN = 400        # 超过这个长度的值一律跳过（如 2600 字的「权重细则」JSON）

_LIST_TTL = 1.5                        # 列表缓存秒数
_cfg_lock = threading.RLock()           # config.json 读改写（可重入：set_* 内部还会再读一次）
_dims_lock = threading.Lock()
_dims_cache: dict[str, list] = {}      # abs_path -> [mtime, size, w, h]
_list_lock = threading.Lock()
_list_cache = {"t": 0.0, "data": None}


# --------------------------------------------------------------------------- #
# 隐藏（模糊展示）—— 状态存 hidden.json，按**绝对路径**记
#
# 为什么不用前端 key（"根序号/相对路径"）：key 依赖 roots 的顺序，用户一改扫描目录
# 就全对不上了。绝对路径虽然啰嗦，但改 roots、换顺序、重启都不会丢。
# ⚠️ 移动文件时必须把隐藏状态跟着搬到新路径，否则 hidden.json 会攒一堆死路径。
# --------------------------------------------------------------------------- #
HIDDEN_FILE = DATA_DIR / "hidden.json"
_hidden_lock = threading.RLock()
_hidden_raw: list = []          # 原始路径字符串，落盘用
_hidden_idx: set = set()        # normcase 后的小写集合，查得快（Windows 大小写不敏感）


def _load_hidden():
    raw = []
    if HIDDEN_FILE.exists():
        try:
            d = json.loads(HIDDEN_FILE.read_text(encoding="utf-8"))
            raw = d.get("paths") if isinstance(d, dict) else d
        except Exception:
            raw = []
    if not isinstance(raw, list):
        raw = []
    raw = [str(x) for x in raw if str(x).strip()]
    with _hidden_lock:
        _hidden_raw[:] = raw
        _hidden_idx.clear()
        _hidden_idx.update(os.path.normcase(p) for p in raw)
    return raw


def _save_hidden():
    try:
        with _hidden_lock:
            snap = list(_hidden_raw)
        HIDDEN_FILE.write_text(
            json.dumps({"_说明": "被标记为「隐藏」的图片绝对路径：网格里模糊展示、"
                                 "大图要按住才看得清。由界面上的 🙈 按钮维护，手改也可以。",
                        "paths": snap}, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[警告] 写 hidden.json 失败：{e}")


def is_hidden(abs_path) -> bool:
    return os.path.normcase(str(abs_path)) in _hidden_idx


def get_hidden_paths():
    with _hidden_lock:
        return list(_hidden_raw)


def set_hidden(paths, hidden: bool):
    """批量标记 / 取消隐藏。返回变更后的隐藏总数。"""
    with _hidden_lock:
        cur = {os.path.normcase(p): p for p in _hidden_raw}
        for p in paths:
            p = str(p)
            k = os.path.normcase(p)
            if hidden:
                cur[k] = p
            else:
                cur.pop(k, None)
        _hidden_raw[:] = list(cur.values())
        _hidden_idx.clear()
        _hidden_idx.update(cur.keys())
    _save_hidden()
    _invalidate_list()
    return len(_hidden_raw)


def _repath_hidden(moved):
    """文件被移动后，把隐藏状态从旧路径迁到新路径（否则标记就丢了）。"""
    if not moved:
        return
    with _hidden_lock:
        hot = [(s, t) for s, t in moved if is_hidden(s)]
    if not hot:
        return
    set_hidden([s for s, _t in hot], False)
    set_hidden([t for _s, t in hot], True)


# --------------------------------------------------------------------------- #
# 扫描根目录 —— 可运行时改（前端「扫描目录」面板），改动即时落盘 config.json
# --------------------------------------------------------------------------- #
_roots_lock = threading.RLock()
_roots: list = []


def get_roots():
    with _roots_lock:
        return list(_roots)


def _norm_roots(paths):
    """去重 + 校验。返回 (有效的 Path 列表, 无效的原字符串列表)。"""
    good, bad, seen = [], [], set()
    for p in paths:
        s = str(p or "").strip().strip('"').strip()
        if not s:
            continue
        try:
            q = Path(s).expanduser()
        except Exception:
            bad.append(s)
            continue
        # 内置作品集（虚拟根，磁盘上不存在）——直接认，不查存在性
        if is_bundle_root(q):
            if str(q).lower() not in seen:
                seen.add(str(q).lower())
                good.append(q)
            continue
        # 旧版本把图片解压到 DATA_DIR/灵冻不冻作品集，config 里会留着那条实盘路径。
        # 升级后统一换成虚拟根，否则又变成"扫磁盘"。
        try:
            if q.name == BUILTIN_DIRNAME and q.parent.resolve() == DATA_DIR.resolve() and (BUNDLE_INDEX or ADD_INDEX):
                if str(BUNDLED_OUT).lower() not in seen:
                    seen.add(str(BUNDLED_OUT).lower())
                    good.append(BUNDLED_OUT)
                continue
        except Exception:
            pass
        if q.exists() and q.is_dir():
            r = q.resolve()
            if str(r).lower() not in seen:     # Windows 路径大小写不敏感，按小写去重
                seen.add(str(r).lower())
                good.append(r)
        else:
            bad.append(s)
    # 去掉「父目录已经在列表里」的子目录：否则同一张图会以两个不同的 key 出现两次
    # （前端按 key 去不了重）。只影响扫描范围，不动用户的 config.json。
    if len(good) > 1:
        good = [q for q in good
                if not any(q != o and _is_within(q, o) for o in good)]
    return good, bad


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _invalidate_list():
    with _list_lock:
        _list_cache["t"] = 0.0
        _list_cache["data"] = None


def _read_cfg() -> dict:
    cfg = DATA_DIR / "config.json"
    if not cfg.exists():
        return {}
    try:
        d = json.loads(cfg.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_cfg(patch: dict):
    """只覆盖给定的键，其余（含 `_说明` 那类注释键）原样保留。"""
    with _cfg_lock:
        d = _read_cfg()
        d.update(patch)
        try:
            (DATA_DIR / "config.json").write_text(
                json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"[警告] 写 config.json 失败（不影响本次使用）：{e}")


def save_config(roots):
    _write_cfg({"roots": [str(r) for r in roots]})


def set_roots(paths):
    """设置扫描根并落盘。**全部非法时保持原样** —— 免得手滑把图库变成空壳。"""
    global _roots
    good, bad = _norm_roots(paths)
    if not good:
        return [], bad
    with _roots_lock:
        _roots = good
    save_config(good)
    _invalidate_list()
    return [str(r) for r in good], bad


def pick_folder_native(initial: str = "", title: str = "选择文件夹"):
    """弹 Windows 原生「选择文件夹」对话框，返回路径；取消则 None。

    为什么绕 PowerShell 而不直接用 tkinter：
      tkinter 的 Tk 实例必须在主线程建，而 HTTP 请求跑在工作线程里，
      多线程下弹对话框容易直接崩；Shell.Application 是独立的 COM 组件，不受此限。
    为什么把结果写文件而不读 stdout：
      中文路径经控制台代码页来回转码必乱码，写成 UTF-8 文件再读最稳。
    """
    if os.name != "nt":
        return None
    out = CACHE_DIR / "_picked_folder.txt"
    try:
        out.unlink()
    except OSError:
        pass
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    init = str(initial or "").replace("'", "''")
    # ⚠️ 必须显式用「不带 BOM 的 UTF8Encoding」：Windows PowerShell 5.1 里
    #    [Text.Encoding]::UTF8 默认会写 BOM，读回来的路径就会以 \ufeff 开头，
    #    后面 Path(...).exists() 直接判 False —— 表现为"选了文件夹却没反应"，且不报错。
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$sh=New-Object -ComObject Shell.Application;"
        f"$b=$sh.BrowseForFolder(0,'{title}',0x0041,'{init}');"
        f"if($b){{[IO.File]::WriteAllText('{out}',$b.Self.Path,"
        "(New-Object System.Text.UTF8Encoding($false)))}}"
    )
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-Command", ps],
                       timeout=600, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        print(f"[警告] 调起文件夹对话框失败：{e}")
        return None
    try:
        # utf-8-sig 双保险：万一将来换了写法又带上 BOM，这里也能吃掉
        got = out.read_text(encoding="utf-8-sig").lstrip("\ufeff").strip()
        out.unlink()
    except Exception:
        return None
    return got or None


def list_drives():
    """列出可用盘符与剩余空间，供"改存放位置"时直接点选。"""
    import string
    out = []
    for ch in string.ascii_uppercase:
        root = f"{ch}:\\"
        try:
            if not os.path.exists(root):
                continue
        except Exception:
            continue
        total = free = 0
        try:
            u = shutil.disk_usage(root)
            total, free = u.total, u.free
        except Exception:
            pass
        out.append({"root": root.rstrip("\\"), "total": total, "free": free})
    return out


# --------------------------------------------------------------------------- #
# 常用「移动目标」目录 —— 存 config.json 的 move_targets
# --------------------------------------------------------------------------- #
_move_targets: list = []      # 只存字符串：目录可能被临时删掉，展示时再判存在性


def _load_move_targets():
    global _move_targets
    raw = _read_cfg().get("move_targets")
    _move_targets = ([str(x).strip() for x in raw if str(x).strip()]
                     if isinstance(raw, list) else [])


def get_move_targets():
    with _cfg_lock:
        items = list(_move_targets)
    # ok=False 的照样返回：目录被删了要让用户看见并自己删掉，不能悄悄消失
    return [{"path": p, "ok": Path(p).is_dir()} for p in items]


def set_move_targets(paths):
    """保存常用移动目录。**允许不存在**（目标目录可能是网络盘 / 还没建），只清洗和去重。"""
    global _move_targets
    clean, seen = [], set()
    for p in (paths or []):
        s = str(p or "").strip().strip('"').strip()
        if not s or s.lower() in seen:
            continue
        seen.add(s.lower())
        clean.append(s)
    with _cfg_lock:
        _move_targets = clean
    _write_cfg({"move_targets": clean})
    return clean


# --------------------------------------------------------------------------- #
# 移动文件 —— **绝不覆盖**，同名自动加 (2)
# --------------------------------------------------------------------------- #
MAX_MOVE_PER_REQUEST = 200


def _unique_dest(dest_dir: Path, name: str) -> Path:
    cand = dest_dir / name
    if not cand.exists():
        return cand
    stem, ext = os.path.splitext(name)
    for n in range(2, 10000):
        cand = dest_dir / f"{stem}({n}){ext}"
        if not cand.exists():
            return cand
    raise RuntimeError("同名文件过多，换个目标目录吧")


def move_files(paths, dest: str, mkdir: bool = False):
    """把文件搬进 dest 目录。返回 (moved[(src,dst)], failed[(src,err)], same[src])。

    ⚠️ 为什么不用 shutil.move 一把梭就完事：
        同盘 rename 是瞬时的，跨盘才会真的复制；shutil.move 两种情况都处理了。
        但**同名覆盖**是它不拦的（Windows 上 rename 会直接失败、copy 会覆盖），
        所以这里先算好唯一目标名再搬 —— 用户的图绝不能因为重名被吃掉。
    """
    dest_dir = Path(str(dest or "").strip().strip('"').strip())
    if mkdir and not dest_dir.exists():
        dest_dir.mkdir(parents=True, exist_ok=True)
    if not dest_dir.is_dir():
        raise FileNotFoundError(f"目标目录不存在：{dest_dir}")
    dest_real = dest_dir.resolve()
    moved, failed, same = [], [], []
    for p in paths:
        src = Path(p)
        try:
            # 已经在这个目录里了：不算失败，单独计数（否则会自己跟自己重名，变成 xxx(2).png）
            if os.path.normcase(str(src.parent.resolve())) == os.path.normcase(str(dest_real)):
                same.append(str(src))
                continue
            tgt = _unique_dest(dest_real, src.name)
            shutil.move(str(src), str(tgt))
            moved.append((str(src), str(tgt)))
        except Exception as e:
            failed.append((str(src), f"{type(e).__name__}: {e}"))
    return moved, failed, same


class GalleryServer(ThreadingHTTPServer):
    """⚠️ handle_error 是**服务端**的方法，不是请求处理器（Handler）的 ——
    放在 Handler 上完全不生效。浏览器关页面/切图/取消加载时会主动掐连接
    （WinError 10053/10054），这是正常现象，不该往控制台刷一坨栈。"""
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        et = sys.exc_info()[0]
        if et and issubclass(et, ConnectionError):   # Aborted / Reset / BrokenPipe 全涵盖
            return
        super().handle_error(request, client_address)


# --------------------------------------------------------------------------- #
# 删除 → **只进回收站**（绝不永久删除）
# --------------------------------------------------------------------------- #
MAX_DELETE_PER_REQUEST = 200     # 单次上限：一次点掉几百张多半是误操作，宁可让用户分几批


def recycle_files(paths):
    """把文件移入 Windows 回收站。返回 (成功移走的, 仍存在的)。

    ⚠️ 为什么不看 SHFileOperationW 的返回码：
        实测它在「文件根本不存在」时也回同一个值（2），**完全没有判别力**
        （探针见 `_delprobe.py` / `_delprobe2.py` 的结论）。所以成败一律以
        「文件是否真的从原位置消失」为准 —— 客观事实比返回值可靠。
    ⚠️ 为什么加 FOF_WANTNUKEWARNING：
        FOF_ALLOWUNDO 只在能进回收站时才「软删」；万一回收站放不下（文件过大、
        回收站被关）Windows 会退化成**永久删除**。带上这个标志，那种情况会弹
        系统警告拦住，不会悄无声息地把用户的图永久删掉。
    ⚠️ ctypes 延迟导入：只有 Windows 才有 shell32，放模块顶层会让本文件在别的
        平台上连 import 都过不去。
    """
    if os.name != "nt":
        return [], list(paths)
    import ctypes
    from ctypes import wintypes

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_ALLOWUNDO = 0x0040          # 允许撤销 = 进回收站（核心）
    FOF_NOERRORUI = 0x0400
    FOF_WANTNUKEWARNING = 0x4000    # 会被永久删除时先警告（安全网）

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p), ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    shell32 = ctypes.windll.shell32
    shell32.SHFileOperationW.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
    shell32.SHFileOperationW.restype = ctypes.c_int

    # pFrom 必须是「双 NUL 结尾」的宽字符串：a\0b\0\0
    buf = ctypes.create_unicode_buffer("\0".join(paths) + "\0")
    op = SHFILEOPSTRUCTW(
        None, FO_DELETE, ctypes.cast(buf, ctypes.c_wchar_p), None,
        FOF_ALLOWUNDO | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING,
        False, None, None)
    shell32.SHFileOperationW(ctypes.byref(op))

    # 文件系统可能有极短滞后，轮询确认，别拿到返回值就宣布成功
    deadline = time.time() + 3.0
    left = list(paths)
    while time.time() < deadline:
        left = [p for p in paths if os.path.exists(p)]
        if not left:
            break
        time.sleep(0.15)
    gone = [p for p in paths if p not in left]
    return gone, left


# --------------------------------------------------------------------------- #
# 根目录配置：命令行 --root 优先，其次 config.json，最后默认值
# --------------------------------------------------------------------------- #
def _load_roots(cli_roots):
    global _roots
    cand = list(cli_roots)
    if not cand:
        cfg = DATA_DIR / "config.json"
        if cfg.exists():
            try:
                cand = json.loads(cfg.read_text(encoding="utf-8")).get("roots") or []
            except Exception:
                cand = []
        if not cand:
            cand = DEFAULT_ROOTS
    good, bad = _norm_roots(cand)
    for b in bad:
        print(f"[警告] 目录不存在，已跳过：{b}")
    with _roots_lock:
        _roots = good
    return good


# --------------------------------------------------------------------------- #
# 尺寸缓存：把 w/h 落盘，避免每次启动都重读 400+ 个 PNG 头
# --------------------------------------------------------------------------- #
def _load_dims_cache():
    f = CACHE_DIR / "dims.json"
    if not f.exists():
        return
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
        with _dims_lock:
            _dims_cache.update({k: v for k, v in raw.items() if isinstance(v, list) and len(v) == 4})
    except Exception:
        pass


def _save_dims_cache():
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with _dims_lock:
            snap = dict(_dims_cache)
        (CACHE_DIR / "dims.json").write_text(
            json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def image_size(abs_path: str, mtime: float, size: int):
    """返回 (w, h)；命中缓存则零 IO。失败返回 (0, 0)，不抛异常。"""
    with _dims_lock:
        hit = _dims_cache.get(abs_path)
        if hit and hit[0] == mtime and hit[1] == size:
            return hit[2], hit[3]
    # 内置包自带尺寸预置（_meta/dims.json）：2800 张图全读一遍要一两分钟，
    # 用它就能让首次启动直接出网格。缓存命中后走不到这里。
    if BUNDLE_DIMS:
        try:
            if is_bundle_path(abs_path):
                h = BUNDLE_DIMS.get(bundle_rel(abs_path))
                if h:
                    with _dims_lock:
                        _dims_cache[abs_path] = [mtime, size, h[0], h[1]]
                    return h[0], h[1]
        except Exception:
            pass
    try:
        with Image.open(fopen(abs_path)) as im:
            w, h = im.size
    except Exception:
        w = h = 0
    with _dims_lock:
        _dims_cache[abs_path] = [mtime, size, w, h]
    return w, h


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #
def _key(idx: int, rel_posix: str) -> str:
    """把 (根序号, 相对路径) 编码成前端用的 key。可读优先，中文由 urlencode 处理。"""
    return quote(f"{idx}/" + rel_posix.replace("\\", "/"), safe="/")


def _decode_key(key: str, roots):
    """解 key → 绝对路径；任何越界/非法一律返回 None（防路径穿越）。"""
    try:
        raw = unquote(key)
    except Exception:
        return None
    if "/" not in raw:
        return None
    head, rel = raw.split("/", 1)
    if not head.isdigit():
        return None
    idx = int(head)
    if not (0 <= idx < len(roots)):
        return None
    root = roots[idx]
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return None
    cand = root.joinpath(*parts)
    if is_bundle_path(cand):
        return cand          # 内置条目：虚拟路径，zip 里有就认
    try:
        real = cand.resolve()
        # 二次确认：解析后仍必须在根目录内（符号链接也要挡住）
        real.relative_to(root)
    except Exception:
        return None
    return real if real.is_file() else None


def scan_bundle(idx: int, root, with_dims=True):
    """内置作品集：条目来自 exe 内的 zip + 本机增量目录，不碰磁盘扫描。"""
    items, total = [], 0
    with _add_lock:
        add_snapshot = dict(ADD_INDEX)
    rels = set(add_snapshot) | set(BUNDLE_INDEX)
    # 同名去重：升级 exe 后，之前手动加进来的同名图会和内置图撞成两张。
    # 判据用「去扩展名后的相对路径」——同一个角色同一套衣服，png 与 webp 是同一张。
    zip_stem = {r.rsplit(".", 1)[0]: r for r in BUNDLE_INDEX}
    for rel in sorted(rels):
        if os.path.splitext(rel)[1].lower() not in IMG_EXT:
            continue
        if is_removed(rel):
            continue
        if rel in add_snapshot:
            twin = zip_stem.get(rel.rsplit(".", 1)[0])
            if twin and twin != rel and not is_removed(twin):
                continue          # 内置里已有这张（且没被移除）→ 增量那份是重复的
        fp = root / rel
        try:
            mt, sz = fstat(fp)
        except Exception:
            continue
        d = rel.rsplit("/", 1)[0] if "/" in rel else ""
        it = {
            "k": _key(idx, rel),
            "dir": d,
            "name": rel.rsplit("/", 1)[-1],
            "mtime": mt,
            "size": sz,
            "root": idx,
            "rel": rel,
            # src: zip = 随程序分发（只能标记移除）/ add = 本机增量（可真删）
            "src": "add" if rel in add_snapshot else "zip",
        }
        if with_dims:
            w, h = image_size(str(fp), mt, sz)
            it["w"], it["h"] = w, h
        if is_hidden(fp):
            it["hid"] = 1
        total += sz
        items.append(it)
    return items, total


def scan(roots, with_dims=True):
    items = []
    total_bytes = 0
    dup_hidden = 0
    dup_by_root = {}
    # 内置作品集里**没被移除**的条目按「相对目录 + 去扩展名」建索引。
    # 用途：用户扫描目录里往往还留着作品集的原始输出目录（同一批 2859 张 PNG），
    # 不去重就会每张图出现两次（一次内置 webp、一次外部 png）。
    # 只比对路径主干、不动磁盘文件；内置那张被移除后会自然解除屏蔽。
    zip_stem = {}
    for _rel in BUNDLE_INDEX:
        if not is_removed(_rel):
            zip_stem[_rel.rsplit(".", 1)[0]] = _rel
    for idx, root in enumerate(roots):
        if is_bundle_root(root):
            bi, bt = scan_bundle(idx, root, with_dims)
            items.extend(bi)
            total_bytes += bt
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for fn in filenames:
                if os.path.splitext(fn)[1].lower() not in IMG_EXT:
                    continue
                fp = os.path.join(dirpath, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                rel_dir = os.path.relpath(dirpath, root)
                rel_dir = "" if rel_dir == "." else rel_dir.replace("\\", "/")
                rel = (rel_dir + "/" + fn) if rel_dir else fn
                if zip_stem:
                    twin = (rel_dir + "/" if rel_dir else "") + os.path.splitext(fn)[0]
                    if twin in zip_stem:
                        dup_hidden += 1        # 和内置作品集是同一张，别再显示一遍
                        dup_by_root[idx] = dup_by_root.get(idx, 0) + 1
                        continue
                it = {
                    "k": _key(idx, rel),
                    "dir": rel_dir,
                    "name": fn,
                    "mtime": int(st.st_mtime),
                    "size": st.st_size,
                    "root": idx,
                    "rel": rel,
                }
                if with_dims:
                    w, h = image_size(fp, st.st_mtime, st.st_size)
                    it["w"], it["h"] = w, h
                if is_hidden(fp):
                    it["hid"] = 1          # 只在隐藏时才带这个字段，省点体积
                total_bytes += st.st_size
                items.append(it)
    items.sort(key=lambda x: (x["mtime"], x["name"]), reverse=True)
    return items, total_bytes, dup_hidden, dup_by_root


def builtin_roots():
    """内置作品集目录（前端不该把它当成可增删的扫描目录来显示）。"""
    return bundle_roots()


def is_builtin(p) -> bool:
    """p 是不是内置作品集本身，或它下面的文件。

    ⚠️ 必须同时判断"等于目录"和"在目录之下"：
       前端传的是扫描根（目录），而 /img、/api/reveal 传的是**图片文件**。
       只比相等的话，文件永远不等于目录 → 拦截全部失效。
    """
    try:
        q = Path(p).resolve()
        b = BUNDLED_OUT.resolve()
        return q == b or b in q.parents
    except Exception:
        return False


def _dir_size(p) -> int:
    n = 0
    try:
        for f in Path(p).rglob("*"):
            if f.is_file():
                try:
                    n += f.stat().st_size
                except Exception:
                    pass
    except Exception:
        pass
    return n


def set_data_dir(target) -> dict:
    """把数据目录迁到 target，并写入指针；下次启动生效。"""
    target = Path(target).resolve()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"ok": False, "msg": f"无法创建目录：{e}"}
    if not _writable(target):
        return {"ok": False, "msg": "目标目录不可写（可能在只读盘或系统目录）"}

    cur = DATA_DIR.resolve()
    if target == cur:
        return {"ok": True, "restart": False, "path": str(cur), "msg": "位置没有变化"}

    print(f"[迁移] 从 {cur} 到 {target}")
    print(f"[迁移] 源目录存在={cur.exists()} 内容={[x.name for x in cur.iterdir()] if cur.exists() else '无'}")
    moved, failed = [], []
    if cur.exists():
        for item in list(cur.iterdir()):
            if item.name == ".datadir":
                continue
            dst = target / item.name
            try:
                if dst.exists():
                    if dst.is_dir():
                        import shutil as _sh
                        _sh.rmtree(dst, ignore_errors=True)
                    else:
                        dst.unlink()
                import shutil as _sh
                _sh.move(str(item), str(dst))
                moved.append(item.name)
            except Exception as e:
                failed.append(f"{item.name}: {e}")

    try:
        p = data_dir_pointer()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(target), encoding="utf-8")
    except Exception as e:
        return {"ok": False, "msg": f"写入配置失败：{e}"}

    print(f"[迁移] 结果 moved={moved} failed={failed}")
    mark_asked()
    return {"ok": True, "restart": True, "path": str(target),
            "moved": moved, "failed": failed}


def get_list(roots, force=False):
    with _list_lock:
        if (not force and _list_cache["data"] is not None
                and time.time() - _list_cache["t"] < _LIST_TTL):
            return _list_cache["data"]
    items, total_bytes, dup_hidden, dup_by_root = scan(roots)
    data = {
        "items": items,
        "total": len(items),
        "bytes": total_bytes,
        "dup_hidden": dup_hidden,      # 与内置作品集同名的外部图（已隐藏，不重复显示）
        "dup_roots": {str(k): v for k, v in dup_by_root.items()},
        "newest": items[0]["mtime"] if items else 0,
        "server_time": int(time.time()),
        "roots": [str(r) for r in roots],
        "builtin": [str(r) for r in builtin_roots()],
    }
    with _list_lock:
        _list_cache["t"] = time.time()
        _list_cache["data"] = data
    return data


# --------------------------------------------------------------------------- #
# 缩略图
# --------------------------------------------------------------------------- #
def thumb_path(abs_path: str, mtime: float, size: int, edge: int):
    """缓存文件路径：键含 mtime+size，所以图一改就自动换新文件，天然免失效。"""
    tag = hashlib.sha1(f"{abs_path}|{int(mtime)}|{size}|{edge}".encode("utf-8")).hexdigest()[:20]
    return THUMB_DIR / f"{tag}.webp"


def make_thumb(abs_path: str, mtime: float, size: int, edge: int) -> Path:
    tp = thumb_path(abs_path, mtime, size, edge)
    if tp.exists() and tp.stat().st_size > 0:
        return tp
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    with Image.open(fopen(abs_path)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            # 带 alpha 的图：先垫一层中性底，避免转 RGB 时透明区变纯黑糊成一片
            bg = Image.new("RGB", im.size, (24, 24, 28))
            bg.paste(im, mask=im.split()[-1] if im.mode in ("RGBA", "LA") else None)
            im = bg
        im.thumbnail((edge, edge), Image.LANCZOS)
        tmp = tp.with_suffix(".tmp")
        im.save(tmp, "WEBP", quality=80, method=4)
    try:
        tmp.replace(tp)
    except OSError:
        pass
    return tp


# --------------------------------------------------------------------------- #
# PNG 元数据
# --------------------------------------------------------------------------- #
def read_png_text(abs_path: str) -> dict:
    """读到 IDAT 就停 —— 三种文本块都排在它前面，不必把整张图读完。

    tEXt / zTXt / iTXt 都要认：Pillow 的 PngInfo 遇到**非 Latin-1 文本会自动改写成
    iTXt**（含中文的提示词就走这条路），只认 tEXt 会静默丢掉整段提示词。

    ⚠️ v3.3 起内置图是 **WebP**（体积从 6.5 GB 降到 1.1 GB），PNG 的文本块根本
       存不下 —— 打包时把原始 tEXt 块原样抽成了 zip 里的 `_meta/<rel>.json`，
       这里先走旁注，拿到的字典和真读 PNG 完全同构，下游 extract_meta 一行不用改。
    """
    import zlib

    side = _sidecar(abs_path)
    if side is not None:
        return side

    out = {}
    try:
        with fopen(abs_path) as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return out
            while True:
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                ln, typ = struct.unpack(">I4s", hdr)
                data = f.read(ln)
                f.read(4)  # CRC
                if typ == b"tEXt":
                    k, _, v = data.partition(b"\x00")
                    out[k.decode("latin-1")] = v.decode("utf-8", "replace")
                elif typ == b"zTXt":
                    k, _, v = data.partition(b"\x00")
                    try:
                        out[k.decode("latin-1")] = zlib.decompress(v[1:]).decode("utf-8", "replace")
                    except Exception:
                        pass
                elif typ == b"iTXt":
                    # 格式：keyword \0 flag(1) method(1) lang \0 translated_keyword \0 text
                    # flag=1 时 text 是 zlib 压缩过的；iTXt 规范里键名/正文都是 UTF-8。
                    try:
                        k, rest = data.split(b"\x00", 1)
                        flag = rest[0]
                        body = rest[2:]
                        _, body = body.split(b"\x00", 1)      # language tag
                        _, txt = body.split(b"\x00", 1)       # translated keyword
                        raw = zlib.decompress(txt) if flag else txt
                        out[k.decode("utf-8", "replace")] = raw.decode("utf-8", "replace")
                    except Exception:
                        pass
                elif typ == b"IDAT":
                    break
    except Exception:
        pass
    return out


def _pick_prompt(*cands):
    for c in cands:
        if isinstance(c, str) and c.strip():
            return c
    return ""


def _prompt_rank(key):
    """键名 → 优先级数字；不是提示词键返回 None。"""
    k = str(key or "").strip().lower()
    if not k:
        return None
    for name, rank in PROMPT_KEY_RANK:
        if k == name.lower():
            return rank
    return 4 if PROMPT_KEY_RE.match(k) else None


def _unwrap_prompt_meta(v: str) -> str:
    """把插件写进 PNG 的 JSON 包装剥开，只留正向提示词正文。

    两种包装要剥（2026-11-09 补第二种）：
    ① Anima-Wardrobe（V3 起、V4 照旧）写的是 JSON 对象：
        {"schema":"anima-v3/pngmeta@1","plugin":"...","positive":"1girl, solo, ...",
         "positive_full":"","negative":"","written":0,"workflow_ok":false}
       原样显示就是一团 JSON（2596 张 v3 图都是这样），这里取出 positive。
    ② ComfyUI 的 SaveImage 会对 extra_pnginfo 的每个值**再 json.dumps 一遍**：
       K2 长文插件写的纯文本 `Create a wide 16:9 ...` 落到 PNG 里变成
       `"Create a wide 16:9 ..."`（首尾引号 + Unicode 转义序列）。不剥就显示成带引号的乱码串。
       这一层是字符串壳，json.loads 后直接返回即可。
    不是合法 JSON 的一律原样返回（普通纯文本提示词走这条）。
    ⚠️ 取 positive 而不是 positive_full：positive_full 前面挂着
       `masterpiece, best quality, score_9...` 那串质量词，属固定模板，不是这张图的描述。
    """
    s = (v or "").strip()
    if not s.startswith(("{", '"')):
        return v
    try:
        obj = json.loads(s)
    except Exception:
        return v
    if isinstance(obj, str):
        return obj                      # ② extra_pnginfo 的字符串壳
    if not isinstance(obj, dict):
        return v
    for key in ("positive", "positive_full", "prompt", "提示词"):
        t = obj.get(key)
        if isinstance(t, str) and t.strip():
            return t
    return v


# --------------------------------------------------------------------------- #
# 顺着采样器的 positive 连线，把真正喂给模型的文本拼出来
#
# 为什么需要这层（2026-11-04 补）：
#   Krea2/Anima 的工作流把提示词拆成几段再用 StringConcatenate 串起来：
#       KSampler.positive → CLIPTextEncode.text ← StringConcatenate
#                                                   ├ string_a ← LoRA 触发词
#                                                   └ string_b ← StringConcatenate
#                                                                 ├ string_a ← 风格前缀（字面量）
#                                                                 └ string_b ← AnimaV5RandomPrompt
#   插件写进 PNG 的 `positive` **只有最后那段随机提示词**，风格前缀是另一个分支上的字面量，
#   所以直接读插件字段会少一截（用户反馈的"提示词不完整"就是这个）。
#
#   ⚠️ 但随机提示词节点的正文**只存在于插件字段里**，图上根本没有 —— 它运行时才生成。
#      所以不能纯靠连线：拼到这种节点时留一个占位符，最后用插件字段填回去。
# --------------------------------------------------------------------------- #
_PLACEHOLDER = "\x00@PROMPT@\x00"
# 认得出"这是提示词生成器"的节点名。太宽的（比如单个 Prompt）会把 AuraFlowModelPrompt
# 之类也算进来，所以只认这几种明确会吐提示词正文的。
_PROMPT_NODE_RE = re.compile(r"(RandomPrompt|PromptGen|PromptExport|PromptGenerator)", re.I)
# 文本类节点里，按这个顺序找"哪个输入才是正文"
_TEXT_KEYS = ("text", "string", "text_g", "prompt", "value")


def _graph_text(pr, nid, seen=None):
    """解析某个节点的文本输出。认不出的节点返回 ""（绝不猜输入里的其它字符串）。"""
    seen = set() if seen is None else seen
    key = str(nid)
    if key in seen:
        return ""
    seen.add(key)
    node = pr.get(key)
    if not isinstance(node, dict):
        return ""
    ct = node.get("class_type") or ""
    inp = node.get("inputs") or {}

    if "StringConcatenate" in ct or "StringJoin" in ct:
        parts = []
        for k in ("string_a", "string_b"):
            v = inp.get(k)
            if isinstance(v, str):
                parts.append(v)
            elif isinstance(v, list) and v:
                parts.append(_graph_text(pr, v[0], seen))
        d = inp.get("delimiter")
        d = d if isinstance(d, str) else ""
        return d.join([x for x in parts if x and x.strip()])

    for k in _TEXT_KEYS:
        if k in inp:
            v = inp[k]
            if isinstance(v, str):
                if v.strip():
                    return v
            elif isinstance(v, list) and v:
                got = _graph_text(pr, v[0], seen)
                if got.strip():
                    return got

    # 走到这里说明正文不在图上（运行时才生成）→ 留占位符，等插件字段回填
    if _PROMPT_NODE_RE.search(ct):
        return _PLACEHOLDER
    return ""


def _sampler_positive(pr, fallback: str = "") -> str:
    """把采样器 positive 那条链上的文本拼起来；占位符用 fallback（插件字段）补上。"""
    if not pr:
        return ""
    best = ""
    for node in pr.values():
        if not isinstance(node, dict):
            continue
        if "sampler" not in (node.get("class_type") or "").lower():
            continue
        pos = (node.get("inputs") or {}).get("positive")
        if isinstance(pos, list) and pos:
            t = _graph_text(pr, pos[0])
            if len(t) > len(best):
                best = t
    if _PLACEHOLDER not in best:
        return best
    best = best.replace(_PLACEHOLDER, fallback or "")
    # 补完之后可能出现 "a, , b" 这种空档，收拾一下
    best = re.sub(r"(\s*,\s*){2,}", ", ", best)
    return best.strip(" ,\n\t")


# --------------------------------------------------------------------------- #
# 导出标识：GB 45438-2025 §5.2（图片）
#   位于图片的边或角 / 字型清晰可辨 / 文字高度 ≥ 画面最短边 5%
#   文案需同时含「人工智能或 AI」与「生成和/或合成」两要素 → 用「AI生成」
# --------------------------------------------------------------------------- #
AI_LABEL_TEXT = "AI生成"
AI_FONT_CANDIDATES = [
    r"C://Windows//Fonts//msyh.ttc",
    r"C://Windows//Fonts//msyhbd.ttc",
    r"C://Windows//Fonts//simhei.ttf",
    r"C://Windows//Fonts//Deng.ttf",
    r"C://Windows//Fonts//simsun.ttc",
]


def _ai_font(px: int):
    from PIL import ImageFont
    for p in AI_FONT_CANDIDATES:
        try:
            if os.path.exists(p):
                return ImageFont.truetype(p, px)
        except Exception:
            continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def ai_label_px(shorter: int) -> int:
    # ⚠️ 必须向上取整：round(1088*0.05)=54，54/1088=4.96% < 5%，会不达标。
    import math
    return max(12, int(math.ceil(shorter * 0.05)))


_LABEL_CACHE = {}
_LABEL_CACHE_MAX = 40


def build_labeled_png(src: str) -> bytes:
    """读原图 → 右下角叠标识 → 返回 PNG 字节。原图不动。

    带小缓存：大图和"复制图片"都走这里，同一张会被反复请求，
    每次都重新合成+编码 PNG 太浪费（1088x1936 一次约 0.3-0.8s）。
    """
    try:
        mt, sz = fstat(src)
        ck = (str(src), mt, sz)
        hit = _LABEL_CACHE.get(ck)
        if hit is not None:
            return hit
    except Exception:
        ck = None
    import io as _io
    from PIL import Image, ImageDraw
    with Image.open(fopen(src)) as im:
        base = im.convert("RGBA")
    w, h = base.size
    px = ai_label_px(min(w, h))
    font = _ai_font(px)
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    stroke = max(1, px // 12)
    bbox = d.textbbox((0, 0), AI_LABEL_TEXT, font=font, stroke_width=stroke)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    margin = max(6, int(min(w, h) * 0.02))
    d.text((w - margin - tw, h - margin - th), AI_LABEL_TEXT, font=font,
           fill=(255, 255, 255, 235), stroke_width=stroke, stroke_fill=(0, 0, 0, 200))
    out = Image.alpha_composite(base, layer).convert("RGB")

    # 保留原元数据，另写 AIGC 标记
    info = None
    try:
        from PIL import PngImagePlugin
        info = PngImagePlugin.PngInfo()
        with Image.open(fopen(src)) as im2:
            for k, v in (getattr(im2, "text", None) or {}).items():
                try:
                    info.add_text(k, str(v))
                except Exception:
                    pass
        info.add_text("AIGC", "1")
        info.add_text("AIGC-Label", AI_LABEL_TEXT)
        info.add_text("AIGC-Notice", "同人二创·非官方·禁止商用·禁止再分发")
    except Exception:
        info = None

    buf = _io.BytesIO()
    if info is not None:
        out.save(buf, "PNG", pnginfo=info)
    else:
        out.save(buf, "PNG")
    data = buf.getvalue()
    if ck is not None:
        if len(_LABEL_CACHE) >= _LABEL_CACHE_MAX:
            try:
                _LABEL_CACHE.pop(next(iter(_LABEL_CACHE)))
            except Exception:
                pass
        _LABEL_CACHE[ck] = data
    return data


# --------------------------------------------------------------------------- #
# LoRA 溯源（名字 + 作者）
#
# 名字在 PNG 里，作者不在 —— 作者只存在于本机模型文件旁，所以由
# make_lora_authors.py 扫成 lora_authors.json 一起打进 exe，运行时查表。
#
# 三种 LoRA 节点的写法都要认（同一张图里常常混着出现）：
#   ① LoraLoader             → inputs.lora_name = "Krea2\角色lora\绝区零\林德薇恩.safetensors"
#   ② Lora Loader (LoraManager) → inputs.loras = [{name, active, strength, clipStrength}, …]
#      ⚠️ 这个数组会把**工作流里挂过的所有** LoRA 都列出来，含 active=False 的备选
#         （实测莉莉的图里躺着没启用的心月狐 / 知更鸟），只收 active 不是 False 的。
#   ③ 提示词里的 <lora:name:0.8> 标签 → 前两种都抓不到时的兜底
# --------------------------------------------------------------------------- #
LORA_INDEX_PATH = RES_DIR / "lora_authors.json"
LORA_INDEX = {}      # stem_lower -> {"n","a","m","u","src","p"}
LORA_ALIAS = {}      # relpath_lower -> stem_lower
LORA_CHAR_LIB = []   # 角色 LoRA 模型库：[{"n","a","m","u","src","p","series"}]（不一定用在本图集里）

LORA_EXT_RE = re.compile(r"\.(?:safetensors|pt|ckpt)$", re.I)
LORA_TAG_RE = re.compile(r"<lora:([^:>]+):([0-9.]+)", re.I)

CHAR_LIB_MARK = "角色lora"      # 模型库里的角色 LoRA 目录名（相对路径里出现即可）


def _lib_series(rel: str) -> str:
    """Krea2/角色lora/原神/哥伦比娅.safetensors → 原神（作品系列，用于致谢页分组）。"""
    s = str(rel or "").replace("\\", "/")
    i = s.lower().find(CHAR_LIB_MARK + "/")
    if i < 0:
        return ""
    rest = s[i + len(CHAR_LIB_MARK) + 1:]
    return rest.split("/")[0] if "/" in rest else ""


def _load_lora_index():
    global LORA_INDEX, LORA_ALIAS, LORA_CHAR_LIB
    try:
        doc = json.loads(LORA_INDEX_PATH.read_text(encoding="utf-8"))
    except Exception:
        return
    idx, alias = {}, {}
    for k, v in (doc.get("loras") or {}).items():
        if isinstance(v, dict):
            idx[str(k).lower()] = v
    for k, v in (doc.get("aliases") or {}).items():
        alias[str(k).lower()] = str(v).lower()
    LORA_INDEX, LORA_ALIAS = idx, alias

    # 角色 LoRA 库：致谢页要把"模型库里有的角色"一起谢上 —— 作品集只装了 16 张图，
    # 但作者用过的角色远不止图集里那几个。清单来自模型路径，exe 里靠 lora_authors.json 带过去。
    lib, seen = [], set()
    for e in idx.values():
        p = str(e.get("p") or "")
        if CHAR_LIB_MARK not in p.replace("\\", "/").lower():
            continue
        nm = str(e.get("n") or "")
        if not nm or nm.lower() in seen:
            continue
        seen.add(nm.lower())
        lib.append({
            "n": nm, "a": str(e.get("a") or ""), "src": str(e.get("src") or ""),
            "u": str(e.get("u") or ""), "m": str(e.get("m") or ""),
            "p": p, "series": _lib_series(p),
        })
    lib.sort(key=lambda x: (x["series"].lower(), x["n"].lower()))
    LORA_CHAR_LIB = lib
    print(f"[LoRA] 作者索引：{len(idx)} 条 · 角色库 {len(lib)} 条")


_load_lora_index()


def lora_lookup(raw: str) -> dict:
    """文件名 / 相对路径 → 索引条目（查不到返回空 dict）。"""
    key = LORA_EXT_RE.sub("", str(raw or "").replace("\\", "/").strip()).lower()
    if not key:
        return {}
    stem = key.rsplit("/", 1)[-1]
    alias = LORA_ALIAS.get(key) or LORA_ALIAS.get(key.rsplit("/", 1)[0] + "/" + stem)
    return LORA_INDEX.get(alias or "") or LORA_INDEX.get(stem) or {}


def _num(v):
    """强度统一成 float。API 图里有时是字符串（'0.55' / '1.00'），有时是数字。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except Exception:
            return None
    return None


def _lora_add(bag: dict, raw: str, strength=None):
    """往结果袋里塞一条。同 key 出现两次时，保留先出现的强度（先到的是真节点）。"""
    raw = str(raw or "").strip()
    if not raw:
        return
    key = LORA_EXT_RE.sub("", raw.replace("\\", "/")).lower()
    if key in bag:
        return
    bag[key] = {"raw": raw, "s": _num(strength)}


def _lora_from_graph(pr: dict) -> dict:
    bag: dict = {}
    for node in (pr or {}).values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        if "lora" not in ct.lower():
            continue
        inp = node.get("inputs") or {}
        lst = inp.get("loras")
        if isinstance(lst, list):
            for it in lst:
                if not isinstance(it, dict) or it.get("active") is False:
                    continue
                s = it.get("clipStrength")
                if _num(s) is None:
                    s = it.get("strength")
                _lora_add(bag, it.get("name"), s)
        nm = inp.get("lora_name")
        if isinstance(nm, str):
            _lora_add(bag, nm, inp.get("strength_model"))
    return bag


def _lora_from_wf(wf: dict) -> dict:
    """UI 图兜底：认 widgets_values_named / widgets_values(dict) 里的同名键。"""
    bag: dict = {}
    for n in (wf.get("nodes") or []):
        if not isinstance(n, dict):
            continue
        if "lora" not in str(n.get("type") or "").lower():
            continue
        for box in (n.get("widgets_values_named"), n.get("widgets_values")):
            if not isinstance(box, dict):
                continue
            lst = box.get("loras")
            if isinstance(lst, list):
                for it in lst:
                    if isinstance(it, dict) and it.get("active") is not False:
                        _lora_add(bag, it.get("name"), it.get("clipStrength") or it.get("strength"))
            nm = box.get("lora_name")
            if isinstance(nm, str):
                _lora_add(bag, nm, box.get("strength_model"))
    return bag


def extract_loras(pr: dict, wf: dict, prompt_text: str, hint: str) -> list:
    """返回 [{n,a,s,k,m,u,src}…]：n=名字 a=作者 s=强度 k=角色/风格。

    hint = 这张图的目录名+文件名，用来判"哪个 LoRA 是角色 LoRA"。
    """
    bag = _lora_from_graph(pr) or _lora_from_wf(wf)
    if not bag and prompt_text:
        for m in LORA_TAG_RE.finditer(prompt_text):
            try:
                s = float(m.group(2))
            except Exception:
                s = None
            _lora_add(bag, m.group(1), s)

    out, seen = [], set()
    low_hint = str(hint or "").lower()
    for key, it in bag.items():
        raw = it["raw"]
        info = lora_lookup(raw)
        name = str(info.get("n") or raw.replace("\\", "/").rsplit("/", 1)[-1])
        name = LORA_EXT_RE.sub("", name)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        low = raw.replace("\\", "/").lower()
        kind = "风格"
        if ("角色" in low) or ("character" in low) or (name.lower() and name.lower() in low_hint):
            kind = "角色"
        # 角色模型只下发名称：作者 / 权重 / 模型页 / 来源一律不出服务端，
        # 前端即使被 F12 检查也拿不到 —— 这是"只留名称"的硬保证。
        if kind == "角色":
            out.append({"n": name, "k": kind})
            continue
        out.append({
            "n": name,
            "a": str(info.get("a") or ""),
            "s": it["s"] if isinstance(it["s"], (int, float)) else None,
            "k": kind,
            "m": str(info.get("m") or ""),
            "u": str(info.get("u") or ""),
            "src": str(info.get("src") or ""),
        })
    # 角色在前，风格按强度从高到低
    out.sort(key=lambda x: (0 if x["k"] == "角色" else 1, -(x.get("s") or 0)))
    return out


def extract_meta(abs_path: str):
    chunks = read_png_text(abs_path)
    wf, pr = {}, {}
    for key, dst in (("workflow", "wf"), ("prompt", "pr")):
        raw = chunks.get(key)
        if raw:
            try:
                obj = json.loads(raw)
                if dst == "wf":
                    wf = obj
                else:
                    pr = obj
            except Exception:
                pass

    prompt_text, prompt_src = "", ""
    params, seeds = [], []

    # ① 首选：UI 工作流里节点的 widgets_values_named（V12 / V3 都是走这条路，最准）。
    #    分两轮：先只认"导出/生成器"节点，找不到才放宽到任意节点 —— 精度优先。
    best = None
    for only_export in (True, False):
        for n in (wf.get("nodes") or []):
            ntype = n.get("type", "")
            if only_export and not EXPORT_NODE_RE.search(ntype):
                continue
            named = n.get("widgets_values_named")
            if not isinstance(named, dict):
                continue
            for k, v in named.items():
                if not isinstance(v, str) or not v.strip():
                    continue
                rank = _prompt_rank(k)
                if rank is None:
                    continue
                v = _unwrap_prompt_meta(v)          # 剥 JSON 包装后再算长度/判 LoRA
                if not v.strip() or LORA_ONLY_RE.match(v):
                    continue
                item = (rank, -len(v), f"{ntype}.{k}", v)
                if best is None or item[:2] < best[:2]:
                    best = item
        if best:
            break
    if best:
        prompt_text, prompt_src = best[3], best[2]

    # 参数：只收跟提示词生成有关的节点，并同名键去重（同型节点可能有多个）
    groups: dict = {}
    for n in (wf.get("nodes") or []):
        ntype = n.get("type", "")
        if not PARAM_NODE_RE.search(ntype):
            continue
        named = n.get("widgets_values_named")
        if not isinstance(named, dict):
            continue
        bucket = groups.setdefault(ntype, [])
        have = {k for k, _ in bucket}
        for k, v in named.items():
            if k in have or PARAM_SKIP_RE.search(k):
                continue
            if not isinstance(v, (str, int, float, bool)):
                continue
            sv = str(v)
            if not sv.strip() or len(sv) > PARAM_MAX_LEN:
                continue
            bucket.append([k, v])
            if "种子" in k or k.lower() == "seed":
                seeds.append(v)

    # ② 回退：API prompt 图里的惰性键（V3/V4 的 anima_v3_prompt / anima_v4_prompt）
    if not prompt_text:
        best = None
        for node in pr.values():
            if not isinstance(node, dict):
                continue
            inp = node.get("inputs") or {}
            for k, v in inp.items():
                if not isinstance(v, str) or not v.strip():
                    continue
                rank = _prompt_rank(k)
                if rank is None:
                    continue
                v = _unwrap_prompt_meta(v)
                if not v.strip() or LORA_ONLY_RE.match(v):
                    continue
                item = (rank, -len(v), f"{node.get('class_type')}.{k}", v)
                if best is None or item[:2] < best[:2]:
                    best = item
        if best:
            prompt_text, prompt_src = best[3], best[2]

    # ③ 再回退：直接读 tEXt 块。**没有 workflow 块的图只能靠这一层**
    #    （Anima 目录 3012 张里 2697 张如此：SaveImage 只落了 prompt+插件键，UI 图没存）。
    if not prompt_text:
        best = None
        for k, v in chunks.items():
            if k.lower() in TEX_RESERVED:
                continue
            rank = _prompt_rank(k)
            if rank is None:
                continue
            v = _unwrap_prompt_meta(v)
            if not v.strip() or LORA_ONLY_RE.match(v):
                continue
            item = (rank, -len(v), f"PNG tEXt.{k}", v)
            if best is None or item[:2] < best[:2]:
                best = item
        if best:
            prompt_text, prompt_src = best[3], best[2]

    # ④ 拼合：把采样器 positive 链上的每一段（风格前缀 / 随机提示词 / …）连起来。
    #    这一步解决的是"插件只落了一段"的问题：插件字段本身没问题，问题是它只覆盖了
    #    StringConcatenate 的其中一个分支。拼出来比原来长就换掉，短了就保留原样。
    if pr:
        chain = _sampler_positive(pr, prompt_text)
        if chain.strip() and not LORA_ONLY_RE.match(chain):
            if not prompt_text or len(chain) > len(prompt_text):
                longer = bool(prompt_text)
                prompt_text = chain
                if _is_only_quality(chain):
                    prompt_src = "CLIPTextEncode(连线·仅质量词)"
                elif longer:
                    prompt_src = "CLIPTextEncode(连线·已拼合)"
                else:
                    prompt_src = "CLIPTextEncode(连线)"

    # ⑤ 参数面板兜底：同样因为"没有 workflow 块"，上面那轮 groups 会是空的。
    #    API 图的 inputs 键名基本就是控件名，照着重建 —— 只收 PARAM_NODE_RE 命中的节点，
    #    连线（list）和嵌套结构（dict）一律跳过，只留标量。
    if not groups and pr:
        for node in pr.values():
            if not isinstance(node, dict):
                continue
            ntype = node.get("class_type") or ""
            if not PARAM_NODE_RE.search(ntype):
                continue
            inp = node.get("inputs") or {}
            bucket = groups.setdefault(ntype, [])
            have = {k for k, _ in bucket}
            for k, v in inp.items():
                if k in have or PARAM_SKIP_RE.search(k):
                    continue
                if isinstance(v, (list, dict)):        # 连线 / 嵌套 JSON
                    continue
                if not isinstance(v, (str, int, float, bool)):
                    continue
                sv = str(v)
                if not sv.strip() or len(sv) > PARAM_MAX_LEN:
                    continue
                bucket.append([k, v])
                if "种子" in k or k.lower() == "seed":
                    seeds.append(v)

    for t, items in groups.items():
        if items:
            params.append({"group": t, "items": items})
    # 生成器 / 导出 / 提示词生成节点排前面：它才是"这版图究竟干了什么"的全貌
    params.sort(key=lambda g: (
        0 if re.search(r"Generator|Export|Prompt", g["group"]) else 1, g["group"]))

    _mt, _sz = fstat(abs_path)
    # LoRA 溯源：hint 用「目录名 + 文件名」，用来判哪个是角色 LoRA
    try:
        _p = Path(abs_path)
        _hint = f"{_p.parent.name}/{_p.stem}"
    except Exception:
        _hint = ""
    loras = extract_loras(pr, wf, prompt_text, _hint)
    return {
        "prompt": prompt_text,
        "prompt_src": prompt_src,
        "prompt_len": len(prompt_text),
        "params": params,
        "seeds": seeds,
        "loras": loras,
        "lora_n": len(loras),
        "size": _sz,
        "mtime": _mt,
        "has_workflow": bool(wf),
        "has_prompt_graph": bool(pr),
        "node_count": len(wf.get("nodes") or []) if wf else 0,
        "text_chunks": sorted(chunks.keys()),
    }


# --------------------------------------------------------------------------- #
# 致谢名单（/api/credits）
#
# 大图右侧的「LoRA 溯源」只讲**这一张**用了什么；致谢页要讲**整个作品集**：
# 哪些风格 LoRA、哪些角色 LoRA、各自作者是谁，好统一署名致谢。
#
# 数据来源没有新东西 —— 就是逐张走 extract_meta() 拿 loras，再按
# (角色/风格, 名字) 聚合。真正要小心的是**别把界面卡死**：
#   · 每张图都要读 PNG 文本块 + 解 JSON，几百张就是好几秒；
#     所以不在请求线程里算 —— 请求只回 {ready:false, done, total}，
#     真正干活的在后台线程，前端轮询进度条。
#   · 结果按「列表签名」缓存（张数 + 总字节 + 最新时间 + 根目录）。
#     签名没变直接回缓存；换了图集才重算一次。
#   · 同一时刻只跑一个后台任务：连点两下不会算两遍。
# --------------------------------------------------------------------------- #
_credits_lock = threading.Lock()
_credits_cache = {
    "sig": None,
    "data": None,
    "busy": False,
    "done": 0,
    "total": 0,
}


def _credits_sig(doc) -> str:
    return "|".join([
        str(doc.get("total") or 0),
        str(doc.get("bytes") or 0),
        str(doc.get("newest") or 0),
        "|".join(str(r) for r in (doc.get("roots") or [])),
    ])


def _credits_scan(items) -> dict:
    """逐张取 LoRA 并按 (角色/风格, 名字) 聚合。"""
    agg: dict = {}
    author_imgs: dict = {}
    n_img = 0
    total = len(items)
    for i, it in enumerate(items, 1):
        with _credits_lock:
            _credits_cache["done"] = i
        try:
            fp = _decode_key(it.get("k") or "", get_roots())
            if fp is None:
                continue
            m = extract_meta(str(fp))
        except Exception:
            continue
        loras = m.get("loras") or []
        if loras:
            n_img += 1
        for a in {str(l.get("a") or "") for l in loras if l.get("a")}:
            author_imgs[a] = author_imgs.get(a, 0) + 1
        for l in loras:
            name = str(l.get("n") or "")
            if not name:
                continue
            kind = str(l.get("k") or "风格")
            e = agg.get((kind, name.lower()))
            if e is None:
                e = agg[(kind, name.lower())] = {
                    "n": name, "k": kind, "a": "", "src": "", "u": "", "m": "", "count": 0,
                }
            e["count"] += 1
            if not e["a"] and l.get("a"):          # 后面某张补上了作者，就补进这条
                e["a"], e["src"] = str(l["a"]), str(l.get("src") or "")
            if not e["u"] and l.get("u"):
                e["u"] = str(l["u"])
            if not e["m"] and l.get("m"):
                e["m"] = str(l["m"])

    used_low = {e["n"].lower() for e in agg.values()}
    series_of = {e["n"].lower(): e["series"] for e in LORA_CHAR_LIB}
    for e in agg.values():                 # 用到的角色也标上作品系列（莉莉 → 鸣潮）
        if e["k"] == "角色" and not e.get("series"):
            e["series"] = series_of.get(e["n"].lower(), "")

    # ⚠️ v3.4：不再把「角色 LoRA 库」整库补进致谢名单。
    # 原逻辑会把 Krea2/角色lora 目录下"作者用过的所有角色模型"全列出来（图集里没用到
    # 的也列），那是最大的一处暴露面 —— 等于自报一份角色模型清单。现在只统计"本图集
    # 实际用到"的条目，且角色类只留名称。
    n_lib = 0

    n_lora_of = {}
    for e in agg.values():
        if e["a"]:
            n_lora_of[e["a"]] = n_lora_of.get(e["a"], 0) + 1

    # 作者 = 图集里用到的 ∪ 角色库里的（库里那些 n_img=0）
    for a in n_lora_of:
        author_imgs.setdefault(a, 0)
    authors = sorted(
        ({"name": a, "n_lora": n_lora_of.get(a, 0), "n_img": n}
         for a, n in author_imgs.items()),
        key=lambda x: (-x["n_img"], -x["n_lora"], x["name"].lower()))

    # 角色在前、风格在后；同类里：图集用到过的排前面（按张数），库里没用到的垫底
    rows = sorted(agg.values(), key=lambda e: (
        0 if e["k"] == "角色" else 1, 1 if e.get("lib") else 0,
        -e["count"], e["series"] if e.get("series") else "", e["n"].lower()))
    return {
        "ready": 1,
        "total": total,
        "n_img": n_img,
        "n_lora": len(agg) - n_lib,        # 图集里实际用到的
        "n_lib": n_lib,                    # 角色库里有、但本图集没用到的
        "n_author": len(authors),
        "authors": authors,
        "char": [e for e in rows if e["k"] == "角色"],
        "style": [e for e in rows if e["k"] != "角色"],
        "generated": time.strftime("%Y-%m-%d %H:%M"),
    }


def _credits_worker(items, sig):
    try:
        data = _credits_scan(items)
    except Exception as e:                      # 统计失败也要给前端一个说法
        data = {"ready": 1, "error": f"{type(e).__name__}: {e}", "total": len(items)}
    with _credits_lock:
        _credits_cache.update({"sig": sig, "data": data, "busy": False})


def get_credits() -> dict:
    """没算过就开一个后台任务；算过（且图集没变）直接回缓存。"""
    doc = get_list(get_roots())
    sig = _credits_sig(doc)
    with _credits_lock:
        if _credits_cache["data"] is not None and _credits_cache["sig"] == sig:
            return _credits_cache["data"]
        if _credits_cache["busy"]:
            return {"ready": 0, "done": _credits_cache["done"],
                    "total": _credits_cache["total"] or len(doc["items"])}
        _credits_cache.update({"sig": sig, "data": None, "busy": True,
                               "done": 0, "total": len(doc["items"])})
    threading.Thread(target=_credits_worker, args=(doc["items"], sig),
                     daemon=True).start()
    return {"ready": 0, "done": 0, "total": len(doc["items"])}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "Krea2Gallery/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # 静音：轮询很频繁，日志没意义
        pass

    # ---- helpers ----
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _err(self, code, msg):
        self._json({"error": msg}, code)

    def _q(self):
        return parse_qs(urlparse(self.path).query)

    def _file_from_query(self):
        k = (self._q().get("k") or [""])[0]
        fp = _decode_key(k, get_roots())
        if fp is None:
            self._err(403, "路径非法或超出允许的目录范围")
        return fp

    def _export_labeled(self, fp: Path, as_download: bool = True):
        """原图 -> 叠加 GB 45438-2025 合规 AI 标识 -> 返回 PNG。

        as_download=True  发 Content-Disposition: attachment（用于「导出」按钮）
        as_download=False 只发 image/png（用于「复制图片」与浏览大图）

        ⚠️ 复制必须用 False：
           带 attachment 的响应在部分 Chromium 版本里会被当成"下载资源"，
           fetch 拿到 blob 后写剪贴板会失败。复制链路上任何多余的头都可能
           让 ClipboardItem 拒绝这张图。
        """
        try:
            data = build_labeled_png(str(fp))
        except Exception as e:
            return self._err(500, f"导出失败：{type(e).__name__}: {e}")
        headers = {"Cache-Control": "no-store"}
        if as_download:
            name = quote(f"{fp.stem}_AI标识.png")
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{name}"
        self._send(200, data, "image/png", headers)

    # ---- routes ----
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                if not INDEX_HTML.exists():
                    return self._err(500, "缺少 index.html")
                # ⚠️ 必须禁缓存：浏览器对无缓存头的 HTML 会"启发式"缓存，
                #    更新程序后同一个 127.0.0.1:8777 仍然渲染旧界面 —— 看着像没改。
                return self._send(200, INDEX_HTML.read_bytes(),
                                  "text/html; charset=utf-8",
                                  {"Cache-Control": "no-store, no-cache, must-revalidate",
                                   "Pragma": "no-cache", "Expires": "0"})
            if path == "/favicon.ico":
                return self._send(204, b"")
            if path == "/api/list":
                force = (self._q().get("force") or ["0"])[0] == "1"
                return self._json(get_list(get_roots(), force=force))
            if path == "/api/roots":
                return self._json({"roots": [str(r) for r in get_roots()],
                                   "builtin": [str(r) for r in builtin_roots()]})
            if path == "/api/self":
                return self._json({"exe": sys.executable, "pid": os.getpid(),
                                   "ver": app_version()})
            if path == "/api/drives":
                return self._json({"drives": list_drives()})
            if path == "/api/datadir":
                cur = DATA_DIR
                return self._json({
                    "path": str(cur),
                    "size": _dir_size(cur) if cur.exists() else 0,
                    "default": str(_localappdata_root()),
                    "custom": configured_data_dir() is not None,
                    "frozen": bool(getattr(sys, "frozen", False)),
                    "first_run": is_first_run(),
                })
            if path == "/api/targets":
                return self._json({"targets": get_move_targets()})
            if path == "/api/bundle/info":
                with _removed_lock:
                    n_removed = len(REMOVED)
                return self._json({
                    "frozen": bool(getattr(sys, "frozen", False)),
                    "builtin": len(BUNDLE_INDEX),
                    "added": len(ADD_INDEX),
                    "removed": n_removed,
                    "add_dir": str(BUNDLE_ADD_DIR),
                    "meta": len(BUNDLE_META),
                    "zip": bool(BUNDLE_INDEX),
                })
            if path == "/api/bundle/removed":
                items = bundle_removed_list()
                return self._json({"items": items, "count": len(items)})
            if path == "/api/hidden":
                ps = get_hidden_paths()
                return self._json({"paths": ps, "count": len(ps)})
            if path == "/api/meta":
                fp = self._file_from_query()
                if fp is None:
                    return
                return self._json(extract_meta(str(fp)))
            if path == "/api/credits":
                return self._json(get_credits())
            if path == "/thumb":
                fp = self._file_from_query()
                if fp is None:
                    return
                try:
                    edge = int((self._q().get("s") or ["400"])[0])
                except ValueError:
                    edge = 400
                edge = max(96, min(1024, edge))
                _mt, _sz = fstat(fp)
                tp = make_thumb(str(fp), _mt, _sz, edge)
                body = tp.read_bytes()
                return self._send(200, body, "image/webp",
                                  {"Cache-Control": "public, max-age=604800, immutable"})
            if path == "/export":
                fp = self._file_from_query()
                if fp is None:
                    return
                return self._export_labeled(fp, as_download=True)
            if path == "/copy":
                # 复制图片专用：纯 image/png，不带 Content-Disposition
                fp = self._file_from_query()
                if fp is None:
                    return
                return self._export_labeled(fp, as_download=False)
            if path == "/img":
                fp = self._file_from_query()
                if fp is None:
                    return
                # 内置作品集：不允许拿到未标识的原图（防止绕过导出直接存源文件）
                if is_builtin(fp):
                    return self._export_labeled(fp, as_download=False)
                body = fread(fp)
                ext = fp.suffix.lower()
                ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                         ".webp": "image/webp", ".gif": "image/gif",
                         ".bmp": "image/bmp"}.get(ext, "application/octet-stream")
                return self._send(200, body, ctype,
                                  {"Cache-Control": "public, max-age=86400"})
            return self._err(404, "not found")
        except BrokenPipeError:
            pass
        except Exception as e:  # 单请求出错不要拖垮整个服务
            try:
                self._err(500, f"{type(e).__name__}: {e}")
            except Exception:
                pass

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/reveal", "/api/open", "/api/roots",
                        "/api/pick-folder", "/api/delete", "/api/datadir",
                        "/api/datadir/skip",
                        "/api/move", "/api/targets", "/api/hidden",
                        "/api/bundle/import", "/api/bundle/upload",
                        "/api/bundle/restore"):
            return self._err(404, "not found")
        # ⚠️ 上传走**裸字节**，不能当 JSON 解析：必须在统一 parse 之前分流
        if path == "/api/bundle/upload":
            try:
                ln = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._err(400, "Content-Length 非法")
            if ln <= 0:
                return self._err(400, "空请求体")
            if ln > 200 * 1024 * 1024:
                return self._err(413, "单张图超过 200 MB，拒绝")
            try:
                body = self.rfile.read(ln)
            except Exception as e:
                return self._err(400, f"读取失败：{e}")
            name = (self._q().get("name") or [""])[0]
            sub = (self._q().get("dir") or [""])[0]
            return self._json(bundle_upload(unquote(name), body, unquote(sub)))
        try:
            ln = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(ln) if ln else b""
            payload = json.loads(raw or b"{}")
        except Exception:
            return self._err(400, "bad body")

        # ① 改扫描目录：前端传完整的目标列表（增/删都由它表达）
        if path == "/api/roots":
            want = payload.get("roots")
            if not isinstance(want, list):
                return self._err(400, "roots 必须是数组")
            # 内置作品集不可被移除：不管前端传什么，都补回去
            keep = [str(r) for r in builtin_roots()]
            want = list(want) + [k for k in keep
                                 if k.lower() not in {str(x).lower() for x in want}]
            good, bad = set_roots(want)
            if not good:
                return self._json({"ok": False, "roots": [], "bad": bad,
                                   "msg": "没有任何有效目录，已保持原样"})
            return self._json({"ok": True, "roots": good, "bad": bad})

        # ② 弹系统文件夹对话框：会阻塞到这个请求返回为止（前端记得显示"等待选择…"）
        if path == "/api/pick-folder":
            got = pick_folder_native(payload.get("initial") or "",
                                     payload.get("title") or "选择文件夹")
            return self._json({"path": got} if got else {"path": None, "cancelled": True})

        # ③-0·补 首次引导里选择"就用默认位置"
        if path == "/api/datadir/skip":
            mark_asked()
            return self._json({"ok": True, "path": str(DATA_DIR)})

        # ③-0 改存放位置（迁移数据 + 写指针，重启生效）
        if path == "/api/datadir":
            want = (payload.get("path") or "").strip()
            if not want:
                return self._err(400, "path 不能为空")
            if not getattr(sys, "frozen", False):
                return self._json({"ok": False, "msg": "脚本模式下请用 --data-dir 参数"})
            return self._json(set_data_dir(want))

        # ③ 删除 → 只进回收站。前端必须已经做过二次确认，这里只负责执行 + 校验。
        #    ⚠️ v3.3：内置作品集里的图分两种，删法不一样：
        #      · src=zip（随 exe 分发）→ 删不掉，写墓碑标记「已移除」，可在「作品集管理」恢复；
        #      · src=add（本机增量目录）→ 真删，进回收站（源文件在用户原处，删了不心疼）。
        if path == "/api/delete":
            keys = payload.get("keys")
            if not isinstance(keys, list) or not keys:
                return self._err(400, "keys 必须是非空数组")
            if len(keys) > MAX_DELETE_PER_REQUEST:
                return self._json({"ok": False, "msg": f"单次最多 {MAX_DELETE_PER_REQUEST} 张"})
            roots = get_roots()
            paths, illegal, zip_rels = [], [], []
            for k in keys:
                fp = _decode_key(k, roots)
                if fp is None:
                    illegal.append(k)          # 越界 / 不存在 / 不是文件
                    continue
                if is_bundle_path(fp):
                    rel = bundle_rel(fp)
                    if rel in ADD_INDEX:
                        paths.append(str(ADD_INDEX[rel]))
                    else:
                        zip_rels.append(rel)
                else:
                    paths.append(str(fp))
            gone, left = recycle_files(paths) if paths else ([], [])
            marked, n_removed = mark_removed(zip_rels, True) if zip_rels else (0, 0)
            with _dims_lock:                       # 尺寸缓存里的条目也顺手清掉
                for p in gone:
                    _dims_cache.pop(p, None)
            if gone:                               # 增量目录里少文件了，索引要重建
                refresh_add_index()
            hot = [p for p in gone if is_hidden(p)]   # 删掉的图不必再占着 hidden.json
            if hot:
                set_hidden(hot, False)
            _invalidate_list()
            if gone or marked:
                print(f"[作品集] 进回收站 {len(gone)} 个，标记移除 {marked} 个，失败 {len(left)} 个")
            return self._json({"ok": True, "deleted": len(gone),
                               "removed": marked, "removed_total": n_removed,
                               "failed": len(left), "illegal": len(illegal),
                               "failed_paths": left[:50]})

        # ③·补 作品集管理：导入文件夹 / 恢复被移除的内置图
        if path == "/api/bundle/import":
            src = (payload.get("src") or "").strip()
            if not src:
                return self._err(400, "缺少 src（要导入的文件夹）")
            return self._json(bundle_import(src, payload.get("subdir") or ""))

        if path == "/api/bundle/restore":
            rels = payload.get("rels")
            if rels is True or payload.get("all"):
                with _removed_lock:
                    rels = list(REMOVED)
            if not isinstance(rels, list) or not rels:
                return self._err(400, "rels 必须是数组")
            n, total = mark_removed([str(x) for x in rels], False)
            return self._json({"ok": True, "restored": n, "left": total})

        # ④ 常用移动目录：前端传完整列表（增/删都由它表达）
        if path == "/api/targets":
            want = payload.get("targets")
            if not isinstance(want, list):
                return self._err(400, "targets 必须是数组")
            set_move_targets(want)
            return self._json({"ok": True, "targets": get_move_targets()})

        # ⑤ 隐藏 / 取消隐藏（只是标记，不动文件）
        if path == "/api/hidden":
            keys = payload.get("keys")
            if not isinstance(keys, list):
                return self._err(400, "keys 必须是数组")
            want = bool(payload.get("hidden"))
            roots = get_roots()
            paths, illegal = [], 0
            for k in keys:
                fp = _decode_key(k, roots)
                if fp is None:
                    illegal += 1
                else:
                    paths.append(str(fp))
            n = set_hidden(paths, want)
            return self._json({"ok": True, "hidden": want, "count": n,
                               "changed": len(paths), "illegal": illegal})

        # ⑥ 移动文件 → 目标目录。同名自动加 (2)，**不覆盖**。
        if path == "/api/move":
            keys = payload.get("keys")
            if not isinstance(keys, list) or not keys:
                return self._err(400, "keys 必须是非空数组")
            if len(keys) > MAX_MOVE_PER_REQUEST:
                return self._json({"ok": False, "msg": f"单次最多 {MAX_MOVE_PER_REQUEST} 张"})
            dest = payload.get("dest")
            if not isinstance(dest, str) or not dest.strip():
                return self._err(400, "缺少目标目录 dest")
            roots = get_roots()
            # 内置作品集整体拒绝移动（虚拟路径磁盘上不存在，搬不动；
            # 想拿掉请用删除：zip 图可恢复、增量图进回收站）
            for k in keys:
                _fp = _decode_key(k, roots)
                if _fp is not None and is_bundle_path(_fp):
                    return self._json({"ok": False, "msg": "内置作品集不支持移动到…；"
                                                          "要从作品集里拿掉请用「删除」"})
            paths, illegal = [], 0
            for k in keys:
                fp = _decode_key(k, roots)
                if fp is None:
                    illegal += 1               # 越界 / 不存在 / 不是文件
                else:
                    paths.append(str(fp))
            try:
                moved, failed, same = move_files(paths, dest, bool(payload.get("mkdir")))
            except Exception as e:
                return self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"})
            with _dims_lock:                   # 原位置没了，尺寸缓存条目也清掉
                for s, _t in moved:
                    _dims_cache.pop(s, None)
            _repath_hidden(moved)              # 隐藏标记跟着文件搬到新路径
            _invalidate_list()
            if moved:
                print(f"[移动] {len(moved)} 个 → {dest}")
            return self._json({
                "ok": True, "moved": len(moved), "failed": len(failed),
                "illegal": illegal, "same": len(same), "dest": str(Path(dest)),
                "failed_paths": [f"{s} → {e}" for s, e in failed[:50]],
            })

        fp = _decode_key(payload.get("k", ""), get_roots())
        if fp is None:
            return self._err(403, "路径非法或超出允许的目录范围")
        # 内置作品集：zip 里的图在 exe 内部，磁盘上没有可定位的文件；
        # 增量目录（add）里的图是真文件，定位 / 打开照常可用。
        # 移动一律不支持 —— 搬走等于移除，请用「删除」（zip 可恢复 / add 进回收站）。
        kind = bundle_kind(fp)
        if kind == "zip" and path in ("/api/reveal", "/api/open"):
            return self._json({"ok": False,
                               "msg": "这张图随程序分发、不在磁盘上，无法定位；"
                                      "想留一份请用「导出（带AI标识）」"})
        if kind and path == "/api/move":
            return self._json({"ok": False,
                               "msg": "内置作品集不支持移动到…；要从作品集里拿掉请用「删除」"
                                      "（内置图可在「作品集管理」里恢复）"})
        if kind == "add":
            fp = ADD_INDEX.get(bundle_rel(fp)) or fp
        try:
            if path == "/api/reveal":
                # ⚠️ 这里必须**自己拼命令行**，不能用列表参数 ["explorer.exe", "/select,..."]：
                #    subprocess 的 list2cmdline 遇到参数里有空格，会把整串加引号
                #    → explorer 收到的是 "/select,J:\a b\c.png"，它只认「只有路径带引号」
                #    的形式，解析失败就退回**打开「文档」文件夹** —— 表现出来就是
                #    "定位跳到了错误的目录"。所以只给路径本身加引号。
                #    （中文路径本身没问题，坑在空格：目录名像「红小礼服 · 酒红星点」、
                #      「S:\ComfyUI LX\output」这种带空格的才必翻车。）
                target = os.path.normpath(str(fp))
                subprocess.Popen(f'explorer.exe /select,"{target}"')
            else:
                os.startfile(str(fp))  # noqa: S606 - 本地工具，打开自己的图
            return self._json({"ok": True})
        except Exception as e:
            return self._err(500, f"{type(e).__name__}: {e}")


def app_version() -> str:
    try:
        return (RES_DIR / "version.txt").read_text(encoding="utf-8").strip() or "dev"
    except Exception:
        return "dev"


def _port_open(host, port) -> bool:
    try:
        with socket.create_connection((host, port), 1.0):
            return True
    except OSError:
        return False


def _probe_self(host, port):
    """问一下端口上那个服务：你是谁？返回 /api/self 的 JSON，或 None。"""
    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(f"http://{host}:{port}/api/self", timeout=1.5) as r:
            if r.status != 200:
                return None
            return json.loads(r.read())
    except Exception:
        return None


def pick_port(host, port, want_port=None):
    """决定这次用哪个端口。

    三种情况：
      1. 端口空着            → 用它
      2. 端口上是**同一个 exe** → 说明双击了两次，返回 (None, 已在跑的 url)
      3. 端口上是**别的版本**  → 顺延一个空端口，自己起一份
         ⚠️ 这一条是必须的：旧版占着 8777 时，如果不区分，
            新版本会误以为"已经在运行"，只把浏览器指到旧版就退出 ——
            表现就是"装了新版却一直是旧界面"。
    """
    if not _port_open(host, port):
        return port, None
    info = _probe_self(host, port)
    if info and os.path.normcase(str(info.get("exe", ""))) == os.path.normcase(sys.executable):
        return port, f"http://{host}:{port}/"
    start = want_port or port
    for q in range(start + 1, start + 30):
        if not _port_open(host, q):
            print(f"[提示] {port} 被另一个版本占用，本次改用 {q}")
            return q, None
    return port, None


def main():
    ap = argparse.ArgumentParser(description="B站灵冻不冻同人四视图（看图 / 导出带标识）")
    ap.add_argument("--root", action="append", default=[], help="要扫描的目录，可重复")
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-open", action="store_true", help="启动后不自动开浏览器")
    args = ap.parse_args()

    # 端口决策：空着就用；同一个 exe 已在跑就复用；被别的版本占用则顺延
    _port, running_url = pick_port(args.host, args.port)
    # ⚠️ URL 带一次性参数：浏览器会把 http://127.0.0.1:8777/ 这类地址长期缓存，
    #    换新版本后仍渲染旧界面（踩过两次）。每次启动换一个 key，缓存必然失效。
    if running_url:
        url = f"{running_url}?_={int(time.time())}"
        print(f"图库已经在运行了：{running_url}")
        if not args.no_open:
            webbrowser.open(url)
        return 0

    roots = _load_roots(args.root)
    if not roots:
        # 不再直接退出：第一次用（或分享给别人）时还没有 config.json，
        # 照常起服务，让用户在页面上点「扫描目录…」自己选，比让人手改 JSON 友好得多。
        print("[提示] 还没有要扫描的文件夹 —— 启动后在页面上点「扫描目录…」选一个即可。")

    _load_move_targets()
    _load_hidden()
    _load_dims_cache()

    port = _port
    httpd = None
    for p in range(port, port + 12):
        try:
            httpd = GalleryServer((args.host, p), Handler)
            port = p
            break
        except OSError:
            continue
    if httpd is None:
        print(f"[致命] {args.port}~{args.port + 11} 端口都被占用")
        return 1

    print("=" * 62)
    print("  B站灵冻不冻同人四视图 已启动（删除只进回收站，移动不覆盖同名文件）")
    if roots:
        for r in roots:
            print(f"    扫描目录：{r}")
    else:
        print("    扫描目录：（还没有）请在页面上点「扫描目录…」添加")
    print(f"    打开地址：http://{args.host}:{port}/")
    print("    停止服务：在此窗口按 Ctrl+C")
    print("=" * 62)

    url = f"http://{args.host}:{port}/?_={int(time.time())}"
    if not args.no_open:
        threading.Thread(target=lambda: (time.sleep(0.6), webbrowser.open(url)),
                         daemon=True).start()

    # 首位请求前先把索引和尺寸缓存热起来，这样浏览器的第一屏立刻有内容
    t0 = time.time()
    data = get_list(get_roots(), force=True)
    threading.Thread(target=_save_dims_cache, daemon=True).start()
    print(f"[就绪] {data['total']} 张图，索引耗时 {time.time() - t0:.1f}s")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        _save_dims_cache()
    return 0


if __name__ == "__main__":
    sys.exit(main())
