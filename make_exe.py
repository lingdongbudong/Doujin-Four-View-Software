# -*- coding: utf-8 -*-
"""
打一个「自带运行环境」的 exe 分享包（对方不用装 Python）。

为什么要单独一个脚本：
    exe 版和脚本版的区别不只是"多打了个包" —— 路径规则完全不同。
    PyInstaller 的 onefile 会把 index.html 解到临时目录（sys._MEIPASS），
    那个目录每次运行都是新的、退出即删；而 config.json / hidden.json / .thumbs
    必须留在 exe 旁边，否则用户配好的目录一关程序就没了。
    这部分逻辑在 gallery_server.py 的 _app_dirs() 里，这里只负责打包和自检。

v3.3 的变化（2026-12-08）
    ① 作品集来源换成 ComfyUI 的四视图输出目录，2859 张、原始 PNG 共 6.5 GB。
       原样内置等于打一个 6.5 GB 的 exe，不成立 —— 所以转 **WebP q95**，
       全量 1.08 GB，PSNR 41.4 dB（100% 放大看不出差别），不转就发不出去。
    ② WebP 存不下 PNG 的 tEXt 块，而「看提示词 / LoRA 溯源 / 致谢名单」全靠它，
       于是打包时把每张图的文本块原样抽成 `作品集/_meta/<rel>.json`，
       再把尺寸表写成 `作品集/_meta/dims.json`（省掉首次启动读一遍 1 GB）。
    ③ 转换结果缓存在 `_bundle_cache/`：改了几张图重打包只重转那几张，
       全量重转约 5~8 分钟（8 线程）。

产出（都在 _share/ 下）：
    _share/<作品集名>_便携版_v3.3/<作品集名>.exe
    _share/<作品集名>_便携版_v3.3/使用说明.txt
    _share/<作品集名>_便携版_v3.3.zip

⚠️ 打完会**自动启动一次 exe 做自检**（起服务 → /api/roots → /api/list → /api/bundle/info）。
   这一步能抓到"双击闪一下就没了"这类问题，别跳过。

用法：
    python make_exe.py                 # 全量打包 + 自检
    python make_exe.py --keep          # 保留 PyInstaller 中间文件（排查用）
    python make_exe.py --quality 92    # 换 WebP 质量（默认 95）
    python make_exe.py --rebuild-webp  # 忽略缓存，全部重转
    python make_exe.py --no-zip        # 不打分享 zip（只想快速验 exe）
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILD = HERE / "build"
OUT = HERE / "_share"
CACHE = HERE / "_bundle_cache"          # WebP + 元数据旁注的转换缓存（跨次打包复用）
NAME = "B站灵冻不冻同人四视图"
VER = "3.4"
# 要打进 exe 的作品集来源目录（想换图就改这里，或命令行 --collection）
# 仓库不含作品集源图；默认指向本目录下的 collection/，把它换成你自己的图片根目录即可。
COLLECTION_SRC = HERE / "collection"
DIST_NAME = f"{NAME}_便携版_v{VER}"
WEBP_Q = 95

README = """B站灵冻不冻同人四视图 · 使用说明
======================================================================

双击「B站灵冻不冻同人四视图.exe」就能用 —— 作品集图片、Python 和依赖全部
已经打进这一个 exe 里，不需要装任何东西，也不用另外放图片文件夹。

【它不联网】服务只绑定 127.0.0.1（只有这台电脑能访问），不上传、不收集任何数据。


一、第一次打开
----------------------------------------------------------------------
1. 双击 B站灵冻不冻同人四视图.exe
   会弹出一个黑色命令行窗口，同时浏览器自动打开 http://127.0.0.1:8777/
   ⚠️ 这个黑窗口就是程序本体，别关它；关掉 = 停止服务。
   ⚠️ 体积约 1.1 GB，第一次双击到界面出来要等几秒（自解压 + 建索引），正常。

2. 打开就是作品集，不需要选目录 —— 2859 张图已经打在 exe 里了，
   按「作品名 / 角色名」两级文件夹分类（原神 / 刻晴、星穹铁道 / 花火 …）。

3. 还想看别处的图，可以点页面上方的「📁 扫描目录…」临时加目录，会记住。


二、作品集管理（加图 / 移除图）
----------------------------------------------------------------------
点顶部「＋ 作品集管理」：

· 加图：点「📂 选文件夹导入…」选一个文件夹（子目录会原样保留），
        或者直接把图片 / 文件夹拖到那个虚线框里、用「选择图片文件…」多选。
        加进来的图会**复制**到本机（原文件不动），和内置图混排显示。
· 移除：在大图右侧点「🗑 从作品集移除」。内置图随程序分发、删不掉实体，
        所以这里做的是标记移除 —— 在「作品集管理 → 已移除的内置图」里能一键恢复。
· 删除：对**你自己加进来**的图，删除会真的移进 Windows 回收站（源文件在你原来的
        文件夹里，删了不心疼）。
· 加进来的图和内置图放在同一棵树里，改动即时生效，不用重启。

加进来的图存在：%LOCALAPPDATA%\\B站灵冻不冻四视图作品集\\作品集增量


一·补、导出带 AI 标识的图
----------------------------------------------------------------------
· 点开大图 → 右侧「导出（带AI标识）」→ 浏览器直接下载。
· 卡片右下角「复制图片」、大图「复制图片」、Ctrl+C —— 复制出去的一律带标识（只复制，不下载）。
· 大图本身显示的就是带标识的版本（右键另存也跑不掉）。
· 导出的图会在右下角自动加「AI生成」四个字，
  字高 = 画面最短边的 5%（国标 GB 45438-2025 的要求）。
· 原图不会被改动，改动只发生在导出的那一份上。


二·补、图片到底在哪
----------------------------------------------------------------------
· 图片**没有"解压到 C 盘"这一步** —— 它们始终在 exe 文件内部（WebP，1.1 GB）。
· 程序读图是直接从 exe 里取，不落地；所以状态目录里只有 .cache（尺寸索引）、
  .thumbs（缩略图）、bundle_removed.json（被移除的标记），删了会自动重建。
· 也就是说"去磁盘上把原图拖出来"这件事不成立 —— 想要图请用
  「导出（带AI标识）」或「复制图片」，两者都会自动打上 AI 标识。
· 请不要用解包工具拆 exe 取图：免责声明里已写明"禁止将内置图片解包使用"。


三、Windows 提示"已保护你的电脑"
----------------------------------------------------------------------
没买代码签名证书的程序都会有这个提示（自己打包的小工具很常见），不是病毒。
点「更多信息」→「仍要运行」即可。
如果杀毒软件报毒，把这个 exe 加进信任 / 白名单（PyInstaller 打包的程序
偶尔会被误报）。


四、常用操作
----------------------------------------------------------------------
· 顶部红条      免责声明（AI 生成 / 禁止商业使用），常驻不可关；
               点「使用须知」看完整条款（可复制全文存档）
· 首次启动      会先问一次"图片与缓存放哪"：可直接输路径 / 点盘符 / 点「浏览…」选文件夹
· ⚙ 存放位置    随时可改：把缓存从 C 盘改到别的盘（改完需重启程序；旧文件会自动搬过去）
· 红条右侧      「灵冻不冻教学视频」→ 打开 B 站空间 https://space.bilibili.com/516891894
· 搜索框        按文件名 / 目录名过滤
· 左侧目录树    按文件夹筛选，点三角展开 / 收起（作品名 → 角色名 两级）
· 顶部「目录」  和左边树是同一件事，习惯哪个用哪个
· 点图          打开大图；← → 翻页；Esc 关闭
· Ctrl+点击     多选；Shift+点击 范围选
· 多选后        批量 复制图片 / 复制提示词 / 删除
· 卡片右上角 👁  隐藏这张：网格里变模糊，大图要"按住查看"才看清
· 大图右侧      复制提示词、存 txt、复制图片、导出、移除
· 大图右下角    LoRA 溯源：这张图用到的 LoRA 名称、权重、作者（点标题可收起）
                作者取自 LoRA 模型文件内嵌信息或 civitai 记录，查不到就只显示名称
· 顶部「💛 致谢」 整个作品集用过哪些风格 / 角色 LoRA、各自作者是谁，一处看全
                点一下才统计（逐张读记录），可「复制名单」贴到简介或专栏

【移除只影响显示】内置图永远在 exe 里，移除是标记，随时可恢复，不会真的丢。
【删除只进回收站】你自己加的图不会永久删除，误删能从回收站还原。


五、快捷键
----------------------------------------------------------------------
Esc        关闭大图 / 关闭弹窗
← →        上一张 / 下一张
+ - 0      放大 / 缩小 / 适应窗口
Delete     删除当前这张（内置图 = 移除，可恢复）
H          隐藏 / 取消隐藏当前这张
Ctrl+C     复制当前这张图到剪贴板
R          重新扫描


六、出问题了
----------------------------------------------------------------------
· 双击没反应 / 黑窗口一闪就没
  → 在 exe 所在目录按住 Shift + 右键 →「在此处打开 PowerShell 窗口」，输入：
        .\\B站灵冻不冻同人四视图.exe
    看它报什么错（这样窗口不会关）。

· 浏览器没自动打开
  → 手动访问 http://127.0.0.1:8777/

· 端口被占用
  → 会自动顺延到 8778、8779…，看黑窗口里打印的实际地址。

· 图很多、第一次打开慢
  → 尺寸表已经打包在 exe 里，首次不读图；缩略图是边看边生成的，之后就快了
    （缓存在 .thumbs）。
"""

IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
META_DIR = "_meta"


def _rm_tree(p: Path):
    """比 shutil.rmtree 更耐操的删除：逐文件 os.remove 再逐层 rmdir。

    某些环境里 shutil.rmtree 会被安全组件拦截（且 ignore_errors=True 会把它
    静默吞掉，于是下一步 mkdir 才报 FileExistsError），所以这里自己走一遍。
    """
    p = Path(p)
    if not p.exists():
        return
    for root, dirs, files in os.walk(p, topdown=False):
        for f in files:
            try:
                os.remove(os.path.join(root, f))
            except Exception:
                pass
        for d in dirs:
            try:
                os.rmdir(os.path.join(root, d))
            except Exception:
                pass
    try:
        os.rmdir(p)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 作品集 → WebP + 元数据旁注（缓存友好）
# --------------------------------------------------------------------------- #
def _png_text(path: Path) -> dict:
    """取 PNG 的文本块（tEXt / zTXt / iTXt）。

    Pillow 已经把三种块都解析进 im.info 了（含中文的会被它写成 iTXt），
    这里只挑字符串值 —— bytes 类的是 ICC 配置之类，不是提示词。
    """
    from PIL import Image
    out = {}
    try:
        with Image.open(path) as im:
            for k, v in im.info.items():
                if isinstance(v, str) and v.strip() and len(v) < 2_000_000:
                    out[str(k)] = v
    except Exception:
        pass
    return out


def _convert_one(job):
    """单张：PNG → WebP + 旁注 json。job = (src, dst, meta_dst, q)。"""
    from PIL import Image
    src, dst, meta_dst, q = job
    src, dst, meta_dst = Path(src), Path(dst), Path(meta_dst)
    try:
        chunks = _png_text(src)
        with Image.open(src) as im:
            w, h = im.size
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_suffix(".tmp")
            im.save(tmp, "WEBP", quality=q, method=4)
        os.replace(tmp, dst)
        meta_dst.parent.mkdir(parents=True, exist_ok=True)
        meta_dst.write_text(json.dumps(chunks, ensure_ascii=False), encoding="utf-8")
        return (True, w, h, "")
    except Exception as e:
        return (False, 0, 0, f"{src.name}: {type(e).__name__}: {e}")


def prepare_bundle(coll: Path, q: int, workers: int, rebuild: bool):
    """把 coll 下的图全部转成 _bundle_cache/ 里的 WebP + 旁注。

    缓存判据：源文件 (mtime, size) 没变、质量没变、目标文件还在 → 直接跳过。
    返回 (dims: {打包内 rel(.webp) → [w,h]}, 成功张数, 源张数)。
    ⚠️ 所有对外名字都用**输出 rel**（扩展名统一 .webp）：
       服务端是按 zip 里的 rel 去查 dims 和旁注的，用源 .png 名会对不上。
    """
    manifest_p = CACHE / "manifest.json"
    try:
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    except Exception:
        manifest = {}

    jobs, src_rels = [], []
    for f in sorted(coll.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in IMG_EXT:
            continue
        rel = f.relative_to(coll).as_posix()
        out_rel = rel.rsplit(".", 1)[0] + ".webp"
        src_rels.append(rel)
        st = f.stat()
        dst = CACHE / out_rel
        meta_dst = CACHE / META_DIR / (out_rel + ".json")
        old = manifest.get(rel)
        fresh = (isinstance(old, dict) and old.get("q") == q
                 and old.get("out") == out_rel
                 and old.get("mtime") == int(st.st_mtime) and old.get("size") == st.st_size
                 and dst.exists() and meta_dst.exists())
        if fresh and not rebuild:
            continue
        jobs.append((str(f), str(dst), str(meta_dst), q, rel, out_rel,
                     int(st.st_mtime), st.st_size))

    print(f"  [转换] 共 {len(src_rels)} 张，需要转 {len(jobs)} 张"
          f"（缓存命中 {len(src_rels) - len(jobs)}）")
    fails = []
    if jobs:
        t0 = time.time()
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [(ex.submit(_convert_one, j[:4]), j) for j in jobs]
            for fut, j in futs:
                ok, w, h, err = fut.result()
                rel, out_rel = j[4], j[5]
                if ok:
                    manifest[rel] = {"q": q, "out": out_rel, "mtime": j[6],
                                     "size": j[7], "w": w, "h": h}
                else:
                    fails.append(err)
                    manifest.pop(rel, None)
                done += 1
                if done % 100 == 0 or done == len(jobs):
                    print(f"    {done}/{len(jobs)}  用时 {time.time() - t0:.0f}s")
        manifest_p.parent.mkdir(parents=True, exist_ok=True)
        manifest_p.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    ok_set = set(src_rels)
    manifest = {k: v for k, v in manifest.items() if k in ok_set}   # 源里删掉的不再打进包
    dims = {}
    for rel in src_rels:
        e = manifest.get(rel)
        if isinstance(e, dict) and e.get("w") and e.get("out"):
            dims[e["out"]] = [int(e["w"]), int(e["h"])]
    missing = [r for r in src_rels
               if not (isinstance(manifest.get(r), dict) and manifest[r].get("w"))]
    if missing:
        print(f"  [警告] {len(missing)} 张没转成功，会缺席：{', '.join(missing[:5])}")
    if fails:
        print(f"  [警告] 失败 {len(fails)} 张：")
        for e in fails[:10]:
            print("    ", e)
    return dims, len(dims), len(src_rels)


def append_bundle_zip(exe_path: Path, dims: dict):
    """把 WebP + 元数据旁注压成 zip 追加到 exe 末尾 —— 图片始终在 exe 里，运行时不解压。

    PyInstaller 6.x 的 onefile 引导从文件末尾向前找 magic，容忍尾部追加数据
    （实测追加 1.2 GB 仍可启动）；zipfile 则顺着末尾 EOCD 找到这份 zip。
    ⚠️ 图片必须 ZIP_STORED：WebP 本身已压缩，再 DEFLATE 只会拖慢随机读取。
       元数据反正是小文本，DEFLATE 能把它从 40 MB 压到几 MB。
    """
    tmp = exe_path.parent / "_bundle_tmp.zip"
    n = 0
    total = 0
    missing = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
        for rel in sorted(dims):                 # rel 已经是 .webp
            p = CACHE / rel
            if not p.is_file():
                missing += 1
                continue
            z.write(p, "作品集/" + rel, compress_type=zipfile.ZIP_STORED)
            m = CACHE / META_DIR / (rel + ".json")
            if m.is_file():
                z.write(m, f"作品集/{META_DIR}/{rel}.json",
                        compress_type=zipfile.ZIP_DEFLATED)
            n += 1
            total += p.stat().st_size
        z.writestr(zipfile.ZipInfo(f"作品集/{META_DIR}/dims.json"),
                   json.dumps(dims, ensure_ascii=False).encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)
    if missing:
        print(f"  [警告] {missing} 张缺 WebP 文件，已跳过")
    try:
        with open(exe_path, "ab") as fp, open(tmp, "rb") as g:
            shutil.copyfileobj(g, fp, 1 << 22)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return n, total


def run(cmd, **kw):
    print("  $", " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], **kw)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留 PyInstaller 中间文件")
    ap.add_argument("--collection", default=str(COLLECTION_SRC),
                    help="要打进 exe 的作品集目录")
    ap.add_argument("--quality", type=int, default=WEBP_Q, help="WebP 质量（默认 95）")
    ap.add_argument("--workers", type=int, default=min(8, (os.cpu_count() or 4)),
                    help="转码线程数")
    ap.add_argument("--rebuild-webp", action="store_true", help="忽略缓存全部重转")
    ap.add_argument("--no-zip", action="store_true", help="不打分享 zip")
    a = ap.parse_args()

    if not (HERE / "gallery_server.py").exists():
        print("[错误] 找不到 gallery_server.py")
        return 1

    # 用**当前这个解释器**打包：它同时装着 PyInstaller 和 Pillow，
    # 换成别的 python 很容易出现"打出来的 exe 缺 Pillow"。
    py = sys.executable
    if subprocess.run([py, "-c", "import PyInstaller"], capture_output=True).returncode:
        print("[提示] 当前 Python 没装 PyInstaller，正在安装 …")
        if run([py, "-m", "pip", "install", "pyinstaller"]).returncode:
            print("[错误] PyInstaller 安装失败")
            return 1

    # ---- 作品集：PNG → WebP + 元数据旁注（带缓存） ----
    coll = Path(a.collection)
    if not coll.exists():
        print(f"[错误] 作品集目录不存在：{coll}")
        return 1
    print(f"[0/5] 准备作品集：{coll}")
    dims, n_img, n_src = prepare_bundle(coll, a.quality, a.workers, a.rebuild_webp)
    size_sum = 0
    for rel in dims:
        try:
            size_sum += (CACHE / rel).stat().st_size
        except OSError:
            pass
    print(f"  [作品集] {n_img}/{n_src} 张 WebP，合计 {size_sum / 1048576:.0f} MB"
          f"（q{a.quality}）")

    # ---- 把 index.html 里的 __APP_VER__ 换成真实版本号再打进去 ----
    stage = BUILD / "stage"
    _rm_tree(stage)
    stage.mkdir(parents=True, exist_ok=True)
    html = (HERE / "index.html").read_text(encoding="utf-8")
    html = html.replace("__APP_VER__", f"v{VER}")
    (stage / "index.html").write_text(html, encoding="utf-8")
    # 服务端也要知道版本：/api/self 用它判断"端口上是不是同一个程序"
    (stage / "version.txt").write_text(f"v{VER}", encoding="utf-8")
    print(f"  [界面] 版本标记 → v{VER}")

    # ---- LoRA 作者索引 ----
    # ⚠️ 必须**打包前重扫**：这份 json 是从本机 models/loras 里挖出来的，
    #    而收包的人机器上没有 LoRA 库，作者名只能靠它带过去。
    #    不重扫就会用上次的旧索引，新加的 LoRA 全是"作者未收录"。
    idx = HERE / "lora_authors.json"
    r = run([py, str(HERE / "make_lora_authors.py")], capture_output=True,
            text=True, encoding="utf-8", errors="replace")
    if r.returncode or not idx.exists():
        print(r.stdout[-1500:])
        print("  [警告] LoRA 作者索引没生成，打出来的包不会有作者名")
    else:
        for line in r.stdout.splitlines():
            if "有作者" in line or "缺作者" in line:
                print("  [索引]", line.strip())
        shutil.copy2(idx, stage / "lora_authors.json")
        print(f"  [LoRA] 作者索引 → {idx.stat().st_size / 1024:.0f} KB")

    print("\n[1/5] 打包 exe …")
    r = run([py, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
             "--name", "ImageGallery",
             # ⚠️ 源路径必须写**绝对路径**：PyInstaller 是相对 spec 文件所在目录解析的，
             #    写相对路径会报 "Unable to find ...\build\index.html"。
             "--add-data", f"{stage / 'index.html'};.",
             "--add-data", f"{stage / 'version.txt'};.",
             "--add-data", f"{stage / 'lora_authors.json'};.",
             "--distpath", str(BUILD / "dist"),
             "--workpath", str(BUILD / "work"),
             "--specpath", str(BUILD),
             str(HERE / "gallery_server.py")],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        print(r.stdout[-3000:])
        print(r.stderr[-3000:])
        print("[错误] 打包失败")
        return 1

    built = BUILD / "dist" / "ImageGallery.exe"
    if not built.exists():
        print("[错误] 没生成 exe")
        return 1

    # ---- 把图片追加到 exe 末尾（不解压、不落地） ----
    print("\n[2/5] 追加作品集到 exe 尾部 …")
    n_add, n_bytes = append_bundle_zip(built, dims)
    print(f"  [内置] {n_add} 张（{n_bytes / 1048576:.0f} MB），运行时不落地"
          f"（exe {built.stat().st_size / 1048576:.0f} MB）")

    print("\n[3/5] 组装分享目录 …")
    pkg = OUT / DIST_NAME
    _rm_tree(pkg)
    pkg.mkdir(parents=True, exist_ok=True)
    exe = pkg / f"{NAME}.exe"
    shutil.copy2(built, exe)
    (pkg / "使用说明.txt").write_text(README, encoding="utf-8-sig", newline="\r\n")
    print(f"  {exe.name}  {exe.stat().st_size / 1048576:.0f} MB")

    print("\n[4/5] 自检：启动一次看它到底能不能跑 …")
    ok = smoke_test(exe)
    if not ok:
        print("[错误] 自检失败 —— 这个 exe 发给别人也是打不开的，先排查再发。")
        return 1

    zpath = OUT / f"{DIST_NAME}.zip"
    if a.no_zip:
        print("\n[5/5] 跳过打包 zip（--no-zip）")
    else:
        print("\n[5/5] 压缩 …（1 GB 走 STORED，WebP 再压没有意义）")
        zpath.unlink(missing_ok=True)
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for f in sorted(pkg.iterdir()):
                zi = zipfile.ZipInfo.from_file(f, f"{DIST_NAME}/{f.name}")
                zi.compress_type = zipfile.ZIP_STORED
                zi.flag_bits |= 0x800          # UTF-8 文件名标志，Win10+ 解压不乱码
                z.writestr(zi, f.read_bytes())

    if not a.keep:
        _rm_tree(BUILD / "work")
        _rm_tree(BUILD)

    print("\n" + "=" * 60)
    print(f"  便携版已生成：{pkg}")
    print(f"  大小：{exe.stat().st_size / 1048576:.0f} MB")
    if zpath.exists():
        print(f"  分享包：{zpath}（{zpath.stat().st_size / 1048576:.0f} MB）")
    print("=" * 60)
    return 0


def smoke_test(exe: Path) -> bool:
    """在临时目录里真跑一次：起服务 → 列表 → 作品集信息 → 关掉。

    为什么要把 exe **复制到临时目录再跑**：数据目录兜底是跟着 exe 走的
    （sys.executable 的父目录），直接在 _share 里跑会在分享目录里生成
    .cache/config.json，打出来的 zip 就脏了。
    """
    port = 8931
    tmp = Path(tempfile.mkdtemp(prefix="execheck_"))
    try:
        local = tmp / exe.name
        shutil.copy2(exe, local)
        # ⚠️ 自检必须用**隔离的 LOCALAPPDATA**：否则启动时 cleanup_legacy_extract()
        #    会去删用户真实的 %LOCALAPPDATA%/.../灵冻不冻作品集 —— 打包一次毁一次数据。
        env = dict(os.environ)
        env["LOCALAPPDATA"] = str(tmp / "appdata")
        env.pop("GALLERY_BUNDLE_ZIP", None)     # 别让开发用的测试包干扰自检
        (tmp / "appdata").mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([str(local), "--port", str(port), "--no-open"],
                                cwd=str(tmp), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        end = time.time() + 90
        alive = False
        while time.time() < end:
            if proc.poll() is not None:
                break
            try:
                with op.open(f"http://127.0.0.1:{port}/api/roots", timeout=2) as r:
                    if r.status == 200:
                        alive = True
                        break
            except Exception:
                time.sleep(0.4)
        if not alive:
            out = b""
            try:
                proc.kill()
                out = proc.stdout.read() if proc.stdout else b""
            except Exception:
                pass
            print("  ✗ exe 起不来。它的输出：")
            print("    " + out.decode("utf-8", "replace").replace("\n", "\n    ")[:1500])
            return False
        # 便携版原则：exe 旁边**不许**留任何文件；状态一律在 %LOCALAPPDATA%。
        # 这两条都要验：既怕它写脏 exe 目录，也怕它根本没建状态目录。
        state_dir = Path(env["LOCALAPPDATA"]) / "B站灵冻不冻四视图作品集"
        for _ in range(20):
            if (state_dir / ".cache").exists():
                break
            time.sleep(0.3)
        state_ok = (state_dir / ".cache").exists()
        leftover = [n for n in (".cache", "config.json", "hidden.json", ".thumbs",
                                "作品集增量", "bundle_removed.json")
                    if (tmp / n).exists()]
        clean_ok = not leftover
        print(f"  ✓ 服务正常响应（端口 {port}）")
        print(f"  {'✓' if state_ok else '✗'} 状态目录在用户目录：{state_dir}")
        print(f"  {'✓' if clean_ok else '✗'} exe 旁边干净"
              f"{'（残留：' + ','.join(leftover) + '）' if leftover else ''}")

        # 内置作品集必须真的能被列出来（否则 exe 是个空壳）
        n_items = 0
        try:
            with op.open(f"http://127.0.0.1:{port}/api/list?force=1", timeout=180) as r:
                data = json.loads(r.read())
            items = data.get("items") or []
            n_items = len(items)
            bundle_ok = bool(items)
            print(f"  {'✓' if bundle_ok else '✗'} 内置作品集可列出：{n_items} 张"
                  f"（{data.get('bytes', 0) / 1048576:.0f} MB）")
        except Exception as e:
            bundle_ok = False
            print(f"  ✗ 列表失败：{e}")

        # 元数据旁注必须能读到提示词（转 WebP 后靠它，读不到等于功能没了）
        meta_ok = False
        try:
            with op.open(f"http://127.0.0.1:{port}/api/bundle/info", timeout=30) as r:
                info = json.loads(r.read())
            meta_ok = (info.get("meta") or 0) > 0
            print(f"  {'✓' if meta_ok else '✗'} 作品集信息：内置 {info.get('builtin')} 张"
                  f"｜旁注 {info.get('meta')} 份｜增量 {info.get('added')} 张"
                  f"｜已移除 {info.get('removed')} 张")
        except Exception as e:
            print(f"  ✗ /api/bundle/info 失败：{e}")

        # 随便挑一张验证：/api/meta 能给出非空提示词
        prompt_ok = False
        try:
            items = (json.loads(op.open(f"http://127.0.0.1:{port}/api/list", timeout=60).read())
                     .get("items") or [])
            for it in items[:5]:
                m = json.loads(op.open(
                    f"http://127.0.0.1:{port}/api/meta?k={urllib.parse.quote(it['k'], safe='/')}",
                    timeout=30).read())
                if (m.get("prompt") or "").strip():
                    prompt_ok = True
                    print(f"  ✓ 提示词可读（{it['name'][:32]}…，{len(m['prompt'])} 字）")
                    break
            if not prompt_ok:
                print("  ✗ 抽 5 张都读不到提示词 —— 元数据旁注链路有问题")
        except Exception as e:
            print(f"  ✗ /api/meta 失败：{e}")

        ok = state_ok and clean_ok and bundle_ok and meta_ok and prompt_ok
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        return ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
