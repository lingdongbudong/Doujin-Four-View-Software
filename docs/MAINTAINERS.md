# 维护者指南（MAINTAINERS）

> 改代码之前先读完「一、不变量」和「二、模块地图」。
> 本项目是单文件服务端 + 单文件前端，**没有框架、没有构建步骤**：`index.html` 直接改、`gallery_server.py` 直接跑。

## 一、不变量（踩过坑才写下来的，别破坏）

### 服务端与安全

1. **只监听 `127.0.0.1`**（`--host` 默认值），这是本地工具，不对外暴露。
2. **路径穿越防护**：所有带 `k` / `p` 参数的接口，解析出的真实路径必须落在允许的根（`roots` 或作品集虚拟根）之内，否则一律 403。`selftest_gallery.py` 第 [3] 组专门测这一条（含 `%00`、编码后的 `..`、非法 root 序号）。
3. **三种写操作不改原图的底线**：删除只走回收站（`FOF_ALLOWUNDO`）；移动用 `_unique_dest()` 生成唯一名，**绝不覆盖**同名；自己产的缓存（`.cache/`、`.thumbs/`）可以随便删。
4. **状态文件位置**：`config.json`／`hidden.json` 在 `DATA_DIR`；便携版里 `DATA_DIR` 优先取用户指定目录，其次 `%LOCALAPPDATA%\B站灵冻不冻四视图作品集`，**exe 旁边不落任何文件**。`RES_DIR` 才是只读资源（`index.html`、`lora_authors.json`、`version.txt`、尾部 zip）。直接跑 `.py` 时两者都等于脚本所在目录。
5. **HTTP 接口分 GET / POST 两张白名单**（`Handler.do_GET` / `do_POST`），新增接口要同时登记进对应白名单与路径参数校验，不能只加一个 `if`。

### 便携版打包（bundle）

6. **内置作品集是「追加在 exe 尾部的 zip」**，不是解压到临时目录：`make_exe.py` 先用 PyInstaller 打出单文件 exe，再用 `append_bundle_zip()` 把 `作品集/` 目录 zip 追加到文件末尾。PyInstaller 6.x 的 onefile 引导从文件末尾向前找自己的 magic，容忍尾部追加数据；`zipfile` 顺着 EOCD 也能找到它。
7. **zip 必须 `ZIP_STORED`**：WebP 本身已压缩，再 DEFLATE 只会拖慢随机读取、拉低效率。
8. **WebP 存不下 PNG 的 tEXt 块** —— 所以打包时把每张图的文本块原样抽成 `作品集/_meta/<rel>.json`，尺寸表写成 `作品集/_meta/dims.json`。`read_png_text()` 在 bundle 模式下改读这份旁注；`/meta`、`/api/credits` 才能正常工作。
9. **PyInstaller 资源用 `--add-data` 打进 `_MEIPASS`**：`index.html`、`version.txt`、`lora_authors.json`。别把 `lora_authors.json` 留在外面的脚本目录，否则 exe 里查不到作者。
10. **`index.html` 里的 `__APP_VER__` 由打包时替换**为 `v{VER}`；开发模式下页面显示 `dev` 或占位符是正常的。
11. **打包完必须跑一次 exe 自检**（`make_exe.py` 内置）：起服务 → `/api/roots` → `/api/list` → `/api/bundle/info`。跳过这一步就抓不到「双击闪退」这类问题。

### 元数据解析

12. **提示词四层来源有严格优先级**（`PROMPT_KEY_RANK` 的登记顺序，与长度无关）：① workflow 的 `widgets_values_named` → ② API 图节点 `inputs` → ③ PNG 文本块直读（`tEXt`/`iTXt`/`zTXt` 都要认，含中文的会被写成 iTXt）→ ④ 采样器 positive 链（`_sampler_positive()`）。
13. **插件专有包装必须剥壳**：Anima 的 `anima-v3/pngmeta@1` JSON 包装走 `_unwrap_prompt_meta()`；K2-Editorial 的 `extra_pnginfo["k2ed_prompt"]` 是「JSON 字符串套 JSON」要剥两层；MOSS 的提示词在 `mossed_prompt`（`moss_from_chunks()`）。
14. **LoRA 作者查表只查 `lora_authors.json`**（`LORA_INDEX`，键为小写 stem，另有 `LORA_ALIAS`）。查不到就只显示名称，**不要**把整个角色 LoRA 库补进致谢名单（v3.4 起明确只列作品集实际用到的）。

### 合规与展示

15. **AI 标识像素 = `ceil(短边 × 5%)` 且至少 12 px**（`ai_label_px()`）——必须向上取整：`round(1088×0.05)=54`，`54/1088=4.96%` 不达标。
16. **`/export`、`/copy`、大图显示都走带标识的合成结果**，原图不被改写；`/img` 只给缩略图与「带标识大图」，别顺手把原图直出。
17. **界面文案里的条款／署名不要删**：红条、使用须知、版权声明、致谢入口是软件条款的一部分。

### 运行环境

18. **`_safe_console()` 必须在任何 `print` 之前调用**：Windows 控制台是 GBK，一个 emoji 就能让进程抛 `UnicodeEncodeError` 退出。
19. **不要 `raise SystemExit` 之外的硬退出**；缺 Pillow 时给可执行的修复提示（`pip install pillow`）再退出。
20. **端口复用判定**：`pick_port()` 先问 `127.0.0.1:{port}` 的 `/api/self` —— 是同一个程序就复用并开浏览器；是别的版本就顺延。每次启动 URL 带 `?_=时间戳` 强制刷新缓存。

## 二、模块地图

```text
gallery_server.py（约 2900 行，单文件服务端）
├─ _safe_console / _app_dirs / APP_DIRNAME / data_dir_pointer / configured_data_dir
│        → RES_DIR（只读资源）与 DATA_DIR（可写状态）解析；数据目录指针固定在 %LOCALAPPDATA%
├─ IMG_EXT = {.png .jpg .jpeg .webp .gif .bmp}
├─ bundle 子系统（RES_DIR 尾部 zip）
│    _open_bundle() / _build_bundle_index() / _load_bundle_dims()
│    BUNDLE_INDEX / BUNDLE_META / BUNDLE_DIMS / BUNDLE_PREFIX="作品集/", BUNDLE_META_DIR="_meta/"
│    BUNDLE_ADD_DIR = DATA_DIR/"作品集增量"（导入图）; BUNDLE_REMOVED_FILE = DATA_DIR/"bundle_removed.json"
│    bundle_removed_list() / 恢复逻辑
├─ 配置与状态
│    _read_cfg/_write_cfg/save_config/set_roots/get_roots；_load_hidden/_save_hidden/set_hidden/_repath_hidden
│    _load_move_targets/get_move_targets/set_move_targets
│    set_data_dir(target)（迁移数据目录）
├─ 列表与缓存
│    scan(roots)/get_list(roots, force)；_key(idx, rel)/_decode_key；image_size/_load_dims_cache/_save_dims_cache
│    thumb_path/make_thumb（缩略图缓存键 = 路径+mtime+size）
├─ PNG 元数据
│    read_png_text → _pick_prompt / _prompt_rank / _unwrap_prompt_meta
│    _graph_text / _sampler_positive / moss_from_chunks
│    _lora_add/_lora_from_graph/_lora_from_wf/extract_loras（权重强度）
│    extract_models / extract_engine / extract_meta（大图右侧面板全部数据）
├─ 合规导出
│    ai_label_px / AI 标识合成 → _export_labeled（/export 下载、/copy 剪贴板）
├─ 文件操作
│    recycle_files（回收站）/ move_files（不覆盖）/ _unique_dest / pick_folder_native（PowerShell COM）
├─ HTTP
│    Handler.do_GET：/、/api/list、/api/roots、/api/self、/api/drives、/api/datadir、/api/targets、
│                  /api/bundle/info、/api/bundle/removed、/api/hidden、/api/meta、/api/credits、
│                  /thumb、/img、/export、/copy、/favicon.ico
│    Handler.do_POST：/api/reveal、/api/open、/api/roots、/api/pick-folder、/api/delete、
│                   /api/move、/api/targets、/api/hidden、/api/bundle/import、/api/bundle/upload、
│                   /api/bundle/restore、/api/datadir、/api/datadir/skip
└─ main()：argparse（--root/--port/--host/--no-open）→ pick_port → 预热索引 → serve_forever

index.html（单文件前端，约 2000 行）
├─ 顶部红条 + 使用须知 / 版权声明弹窗（条款原文）
├─ 工具条、左侧目录树、卡片网格、大图弹窗（提示词 / 参数 / LoRA / 导出）
├─ 作品集管理弹窗（导入 / 已移除的内置图）
├─ 致谢弹窗（/api/credits 统计）
└─ 所有请求都是同源 fetch；无任何外链脚本 / 字体 / 图片

make_exe.py（打包管线）
├─ prepare_bundle()  源图 → WebP q95 + _meta/<rel>.json + dims.json（带 _bundle_cache 增量缓存）
├─ PyInstaller onefile --add-data index.html / version.txt / lora_authors.json
├─ append_bundle_zip()  把 作品集/ zip（ZIP_STORED）追加到 exe 末尾
├─ zip 分享包（_share/<名>_便携版_v<VER>.zip）+ 写 使用说明.txt
└─ 启动 exe 自检（/api/roots → /api/list → /api/bundle/info）

tools/make_lora_authors.py   扫本机 LoRA 库（--root 指定）→ lora_authors.json（含 OVERRIDE/EXTRA 兜底与「同系列」补全）
tools/selftest_gallery.py    服务端自检（需服务在跑）：列表/缩略图/元数据/越界防护/目录切换/删除进回收站
```

## 三、与上游发布版的差异（v3.4 源码）

仓库里的 `gallery_server.py`、`index.html`、`make_exe.py` 取自 **v3.4 打包时的源码快照**，只做了两处「去掉本机路径」的改动，行为不变：

| 文件 | 改动 |
| --- | --- |
| `make_exe.py` | `COLLECTION_SRC` 原为写死的本机绝对路径，现改为 `HERE / "collection"`（可用 `--collection` 覆盖） |
| `tools/make_lora_authors.py` | `LORA_ROOTS` 置空（用 `--root` 指定）；输出路径改为仓库根 `lora_authors.json` |

`lora_authors.json` 去掉了顶层 `roots` 字段（本机路径），其余原样。
仓库**不含** `collection/`、`_bundle_cache/`、`build/`、`_share/`、便携版 exe/zip、`config.json`、`hidden.json`、`.cache/`、`.thumbs/`（见 `.gitignore`）。

## 四、测试基线与自检

对 v3.4 源码实跑（Windows / 嵌入版 Python 3.12 + Pillow）：

```text
$ python gallery_server.py --port 8791 --no-open --root <样图目录>
[就绪] 12 张图，索引耗时 0.3s

$ python tools/selftest_gallery.py --port 8791
... 通过 35 · 失败 0
```

手工冒烟（12 张样图，来自 `J:/四视图` 的 原神/八重神子、星穹铁道/三月七）：

| 检查 | 结果 |
| --- | --- |
| `GET /api/self` | `{"exe": "...python.exe", "pid": ..., "ver": "dev"}` |
| `GET /api/list` | `total=12`，条目带 `w/h` 尺寸 |
| `GET /api/meta?k=…` | 返回 PNG 内嵌提示词正文（四层回退命中） |
| `GET /thumb?k=…&s=…` | `200 image/webp` |
| `GET /api/credits` | 异步统计任务正常返回 `{ready, done, total}` |
| 无头 Chrome 打开首页 | 12 张卡片、左侧「作品名/角色名」两级树、顶部 v3.4（占位符被替换后）均正常 |

`selftest_gallery.py` 会临时切换扫描目录并在最后还原（第 [8] 组）；删除测试用临时目录并在回收站里验证，**不要**对着正式作品集跑而中途打断。

## 五、发布流程

1. 改 `make_exe.py` 的 `VER`（当前 `3.4`）→ `python make_exe.py --collection "<作品集源目录>"`，拿到 exe 与 zip，跑完自动自检。
2. 更新 `docs/` 与 README 里的版本号、张数、大小；致谢名单有变化时重新导出 `Lora致谢名单_vX.Y.md`。
3. `git add` 前用 `git status --short` 确认没有 `collection/`、`_share/`、`*.exe`、`*.zip` 混入。
4. 提交并打 tag；便携包作为 **Release 附件**（GitHub 单文件上限 100 MB，git 里不放）。
5. 推送前若本机全局 git 配置了 GitHub 镜像 `insteadOf`，用 `GIT_CONFIG_GLOBAL=<空文件>` 绕开，别改全局配置。

## 六、已知限制 / 技术债

- **`--data-dir` 参数未实现**：`POST /api/datadir` 在源码模式返回「脚本模式下请用 --data-dir 参数」，但 `main()` 的 argparse 没有这个选项。要补就在 `main()` 里加 `--data-dir` 并在 `_app_dirs()` 之后覆盖 `DATA_DIR`（同时改 `THUMB_DIR` / `CACHE_DIR` / `BUNDLE_ADD_DIR` / `BUNDLE_REMOVED_FILE` 这几个模块级常量）。
- **bundle 路径没有自动化测试**：`selftest_gallery.py` 只测源码模式；bundle 模式靠 `make_exe.py` 的启动自检 + 手工点一点 `/api/credits`、导出。
- **Windows 专属**：回收站、系统文件夹对话框、`/api/drives` 盘符探测都依赖 Windows API；跨平台需要抽象这一层。
- **`lora_authors.json` 是快照**：187 条，其中 176 条有作者；新增 LoRA 后要重跑 `tools/make_lora_authors.py --root <loras 目录>`。
- **在全量作品集上 `prepare_bundle()` 首次要 5–8 分钟**（8 线程），后续增量；`_bundle_cache/` 别误删（删了只能重转）。
