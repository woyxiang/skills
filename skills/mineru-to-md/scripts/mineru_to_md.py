#!/usr/bin/env python3
"""用 MinerU 精准解析 API 把一批文档（PDF / DOCX / epub）转成同名 Markdown。

- 输出：与源文件同目录、同名的 .md（如 refs/Baker_1992.md）
- PDF 超过 200 页时按 190 页分片提交，解析完按序合并成同一个 .md
- epub 不走 API：用 pandoc 本地提取正文
- 已存在且非空的 .md 默认跳过（--force 覆盖）
- 断点续跑：中间产物与任务状态放在系统临时目录（Linux /tmp，Windows %TEMP%）下的 mineru-to-md/
- 结果 zip 只 Range 取 full.md（整包回退），多线程并发下载
- 结果 zip 只 Range 取 full.md 与图片条目（整包回退），图片存到 .md 同目录的 images/
用法：
  python mineru_to_md.py                       # 处理 <input> 下所有支持格式
  python mineru_to_md.py --input refs          # 指定输入目录（默认当前目录）
  python mineru_to_md.py --match Baker         # 只处理相对路径含该子串的文件
  python mineru_to_md.py --epub                 # 只处理 epub（本地 pandoc）
  python mineru_to_md.py --force               # 覆盖已存在的 .md
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = "https://mineru.net/api/v4"
TOKEN = (os.environ.get("MINERU_TOKEN") or os.environ.get("MINERU_API_KEY")
         or os.environ.get("MINERU_API_kEY") or "")
MODEL = "vlm"
PAGE_LIMIT = 200          # API 单文件页数上限
CHUNK = 190               # 分片大小（留余量）
BATCH_MAX = 40            # 每次批量申请链接的文件数上限（API 限制 50）
POLL_INTERVAL = 20
WORKERS = 6               # 分片并发下载数

API_EXTS = {".pdf", ".docx", ".doc"}
LOCAL_EXTS = {".epub"}

IMG_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".svg", ".avif"}
try:  # Windows 控制台默认 gbk，统一按 utf-8 输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- HTTP 工具
def http_json(url: str, payload: dict | None = None, method: str = "GET",
              timeout: int = 120, retries: int = 4):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {TOKEN}", "Accept": "*/*"}
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}"
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(10 * (attempt + 1))
                continue
            raise RuntimeError(last) from None
        except Exception as e:
            last = repr(e)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"请求失败：{url} → {last}")


def upload(url: str, path: Path, timeout: int = 900):
    """PUT 直传 OSS 签名链接。用 curl：urllib 会自动加 Content-Type，导致签名校验 403。"""
    for attempt in range(4):
        r = subprocess.run(["curl", "-sS", "-o", os.devnull, "-w", "%{http_code}",
                            "--max-time", str(timeout), "-X", "PUT",
                            "--upload-file", str(path), url],
                           capture_output=True, text=True)
        code = (r.stdout or "").strip()
        if code in ("200", "201", "204"):
            return
        if attempt == 3:
            raise RuntimeError(f"上传失败 {path.name}: HTTP {code} {r.stderr.strip()[:200]}")
        log(f"    上传重试（HTTP {code}）")
        time.sleep(5 * (attempt + 1))


def data_id(rel: str, part: int | None) -> str:
    return "md_" + hashlib.sha1(f"{rel}#{part}".encode()).hexdigest()[:24]


# ------------------------------------------------------- Range 读取 zip 内的单个文件
def _range(url: str, start: int, end: int, retries: int = 4) -> bytes:
    """闭区间 [start, end]。返回 206 的字节；若服务端不会 Range 则抛错。"""
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
            with urllib.request.urlopen(req, timeout=180) as r:
                if r.status != 206:
                    raise RuntimeError(f"服务端不支持 Range（HTTP {r.status}）")
                return r.read()
        except Exception as e:
            last = repr(e)
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Range 读取失败 [{start}-{end}]：{last}")


def _tail(url: str) -> tuple[int, bytes]:
    """取 zip 尾部 ≤64KB，并解析出总长度。"""
    req = urllib.request.Request(url, headers={"Range": "bytes=-65536"})
    with urllib.request.urlopen(req, timeout=180) as r:
        cr = r.headers.get("Content-Range", "")
        data = r.read()
        if r.status != 206 or "/" not in cr:
            raise RuntimeError(f"读取 zip 尾部失败：HTTP {r.status} {cr}")
    total = int(cr.rsplit("/", 1)[1])
    return total, data


def _cd_entries(url: str) -> tuple[int, list[tuple[str, int, int, int]]]:
    """解析 zip 中央目录，返回 (整包大小, [(name, method, csize, lho), ...])。"""
    total, tail = _tail(url)
    tail_off = total - len(tail)
    i = tail.rfind(b"PK\x05\x06")
    if i < 0:
        raise RuntimeError("找不到 EOCD")
    cd_size, cd_off = struct.unpack("<II", tail[i + 12:i + 20])
    cd = tail[cd_off - tail_off:cd_off - tail_off + cd_size] if \
        cd_off >= tail_off else _range(url, cd_off, cd_off + cd_size - 1)
    if len(cd) != cd_size:
        raise RuntimeError("中央目录长度不符")
    entries = []
    p = 0
    while p + 46 <= len(cd) and cd[p:p + 4] == b"PK\x01\x02":
        (method,) = struct.unpack("<H", cd[p + 10:p + 12])
        (csize,) = struct.unpack("<I", cd[p + 20:p + 24])
        fnlen, extralen, cmtlen = struct.unpack("<HHH", cd[p + 28:p + 34])
        (lho,) = struct.unpack("<I", cd[p + 42:p + 46])
        name = cd[p + 46:p + 46 + fnlen].decode("utf-8", "replace")
        entries.append((name, method, csize, lho))
        p += 46 + fnlen + extralen + cmtlen
    return total, entries


def _fetch_entry(url: str, method: int, csize: int, lho: int) -> bytes:
    """按 Range 读取 zip 内单个条目的原始数据并解压。"""
    head = _range(url, lho, lho + 29)
    fnlen, extralen = struct.unpack("<HH", head[26:30])
    start = lho + 30 + fnlen + extralen
    raw = _range(url, start, start + csize - 1)
    return zlib.decompress(raw, -15) if method == 8 else raw


def _is_image(name: str) -> bool:
    return Path(name).suffix.lower() in IMG_EXTS


def _save_image(img_dir: Path, name: str, data: bytes):
    """按 zip 内相对路径落盘；已存在且非空的跳过（分片间重名的图片内容相同）。"""
    dest = img_dir.joinpath(*name.split("/"))
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists() or dest.stat().st_size == 0:
        dest.write_bytes(data)


def fetch_full_md(url: str, key: str, img_dir: Path | None = None) -> str:
    """只下载 zip 里的 full.md；img_dir 给定时把图片条目也按 zip 内相对路径并发
    下载到该目录下（条目 images/xxx.jpg → img_dir/images/xxx.jpg，与 md 引用
    一致，无需改写）。失败时回退整包下载。"""
    ZIPS.mkdir(parents=True, exist_ok=True)
    try:
        total, entries = _cd_entries(url)
        best = min((e for e in entries if e[0].endswith("full.md")),
                   key=lambda e: len(e[0]), default=None)
        if best is None:
            raise RuntimeError("中央目录里没有 full.md")
        name, method, csize, lho = best
        if csize == 0xFFFFFFFF or lho == 0xFFFFFFFF:
            raise RuntimeError("zip64 条目，走整包回退")
        md = _fetch_entry(url, method, csize, lho).decode("utf-8", "replace")
        log(f"    ↳ {name} 只取 {csize // 1024} KB（整包 {total // 1024 // 1024} MB）")

        if img_dir is not None:
            imgs = [e for e in entries
                    if _is_image(e[0]) and not e[0].endswith("/")
                    and 0 < e[2] != 0xFFFFFFFF and e[3] != 0xFFFFFFFF]
            if imgs:
                img_dir.mkdir(parents=True, exist_ok=True)
                log(f"    ↳ 下载图片 {len(imgs)} 张 → {img_dir}")

                def grab(e):
                    try:
                        _save_image(img_dir, e[0], _fetch_entry(url, e[1], e[2], e[3]))
                    except Exception as ex:
                        log(f"    ! 图片 {e[0]} 下载失败：{ex}")

                with ThreadPoolExecutor(max_workers=WORKERS) as ex:
                    list(ex.map(grab, imgs))
        return md
    except Exception as e:
        log(f"    ! Range 取 md 失败（{e}），回退整包下载")
        dest = ZIPS / f"{key}.zip"
        if not dest.exists() or dest.stat().st_size == 0:
            urllib.request.urlretrieve(url, dest)
        with zipfile.ZipFile(dest) as z:
            if img_dir is not None:
                n_img = 0
                for n in z.namelist():
                    if _is_image(n) and not n.endswith("/"):
                        _save_image(img_dir, n, z.read(n))
                        n_img += 1
                if n_img:
                    log(f"    ↳ 从整包解出图片 {n_img} 张 → {img_dir}")
            cands = [n for n in z.namelist() if n.endswith("full.md")]
            if not cands:
                raise RuntimeError(f"zip 中没有 full.md：{z.namelist()[:8]}")
            return z.read(min(cands, key=len)).decode("utf-8", "replace")

# ---------------------------------------------------------------- main 流程
def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text("utf-8"))
    return {}


def save_state(st: dict):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), "utf-8")


def pdf_pages(path: Path) -> int | None:
    for cmd in (["pdfinfo", str(path)], ["mutool", "info", str(path)]):
        if not shutil.which(cmd[0]):
            continue
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
        m = re.search(r"^Pages:\s+(\d+)", p.stdout, re.M)
        if m and int(m.group(1)) > 0:
            return int(m.group(1))
    return None


def repair_pdf(path: Path, rel: str) -> Path:
    """xref 损坏的 PDF 用 mutool clean 重建一份，放在 .tmp 里供上传。"""
    out = WORK / "repaired" / (Path(rel).stem + ".pdf")
    out.parent.mkdir(parents=True, exist_ok=True)
    log(f"  ! {rel} 结构损坏，尝试修复 → {out}")
    subprocess.run(["mutool", "clean", "-gggg", str(path), str(out)], check=True,
                   capture_output=True)
    return out


def plan_tasks(paths: list[Path], force: bool) -> list[dict]:
    """返回 [{rel, src(上传文件), name, page_ranges, part, target}]"""
    tasks = []
    for p in paths:
        rel = p.as_posix()
        target = p.with_suffix(".md")
        if target.exists() and target.stat().st_size > 0 and not force:
            log(f"跳过（已存在）{rel}")
            continue
        src, ranges = p, [None]
        if p.suffix.lower() == ".pdf":
            pages = pdf_pages(p)
            if pages is None:
                try:
                    cand = repair_pdf(p, rel)
                    pages = pdf_pages(cand)
                    if pages:
                        src = cand
                    else:
                        log(f"    ! 修复后仍不可读，按原文件整本上传：{rel}")
                except Exception as e:
                    log(f"    ! 修复失败（{e}），按原文件整本上传：{rel}")
            if pages is None:
                tasks.append({"rel": rel, "src": src, "name": src.name,
                              "page_ranges": None, "part": None, "target": target})
                continue
            if pages > PAGE_LIMIT:
                ranges = [f"{s}-{min(s + CHUNK - 1, pages)}"
                          for s in range(1, pages + 1, CHUNK)]
                log(f"  · {rel} 共 {pages} 页 → 分 {len(ranges)} 片")
            else:
                log(f"  · {rel} 共 {pages} 页")
        for i, rng in enumerate(ranges):
            tasks.append({"rel": rel, "src": src, "name": src.name,
                          "page_ranges": rng, "part": i if len(ranges) > 1 else None,
                          "target": target})
    return tasks


def submit_batch(tasks: list[dict]) -> tuple[str, list[dict]]:
    files = []
    for t in tasks:
        item = {"name": t["name"], "data_id": data_id(t["rel"], t["part"])}
        if t["page_ranges"]:
            item["page_ranges"] = t["page_ranges"]
        files.append(item)
    r = http_json(f"{BASE}/file-urls/batch", {
        "files": files, "model_version": MODEL, "enable_table": True,
        "enable_formula": True, "language": "ch"}, method="POST")
    if r.get("code") != 0:
        raise RuntimeError(f"申请上传链接失败：{r}")
    batch_id = r["data"]["batch_id"]
    urls = r["data"]["file_urls"]
    log(f"batch {batch_id}：{len(tasks)} 个文件，开始上传")
    for t, u in zip(tasks, urls):
        log(f"  ↑ 上传 {t['rel']}" + (f" [{t['page_ranges']}]" if t["page_ranges"] else ""))
        upload(u, t["src"])
    return batch_id, tasks


def poll_batch(batch_id: str, tasks: list[dict]) -> list[dict]:
    pending = {data_id(t["rel"], t["part"]): t for t in tasks}
    results = []
    t0 = time.time()
    while pending:
        time.sleep(POLL_INTERVAL)
        r = http_json(f"{BASE}/extract-results/batch/{batch_id}")
        if r.get("code") != 0:
            log(f"  ? 查询异常：{r.get('msg')}")
            continue
        for item in r["data"].get("extract_result", []):
            did = item.get("data_id")
            state = item.get("state")
            if did not in pending:
                continue
            t = pending[did]
            if state == "done":
                results.append({**t, "zip": item["full_zip_url"]})
                pending.pop(did)
                log(f"  ✓ 完成 {t['rel']}" + (f" [{t['page_ranges']}]" if t["page_ranges"] else ""))
            elif state == "failed":
                results.append({**t, "error": item.get("err_msg", "failed")})
                pending.pop(did)
                log(f"  ✗ 失败 {t['rel']}" + (f" [{t['page_ranges']}]" if t["page_ranges"] else "")
                    + f"：{item.get('err_msg')}")
            else:
                prog = item.get("extract_progress") or {}
                log(f"    {t['rel']} {state} "
                    f"{prog.get('extracted_pages', '?')}/{prog.get('total_pages', '?')} "
                    f"({int(time.time() - t0)}s)")
    return results


def write_merged(results: list[dict]) -> dict:
    """按 rel 聚合分片，并发下载各 full.md 与图片，按 part 顺序合并，写入目标 .md"""
    by_rel: dict[str, list[dict]] = {}
    for r in results:
        if "error" in r:
            continue
        by_rel.setdefault(r["rel"], []).append(r)

    def one(r):
        try:
            img_dir = r["target"].parent  # 图片按 zip 内路径（images/xxx.jpg）落到 md 旁
            return r, fetch_full_md(r["zip"], data_id(r["rel"], r["part"]),
                                    img_dir).strip() + "\n"
        except Exception as e:
            log(f"  ✗ {r['rel']} part={r['part']} 取 md 失败：{e}")
            return r, None

    dl: dict[str, list] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for r, md in ex.map(one, [r for parts in by_rel.values() for r in parts]):
            dl.setdefault(r["rel"], []).append((r, md))

    stats = {"ok": [], "failed": []}
    for rel, got in dl.items():
        got = [x for x in got if x[1] is not None]
        if len(got) != len(dl[rel]):
            stats["failed"].append(rel)
            continue
        got.sort(key=lambda x: (x[0]["part"] is None, x[0]["part"] or 0))
        text = "\n\n".join(md for _, md in got) + "\n"
        target: Path = got[0][0]["target"]
        target.write_text(text, "utf-8")
        stats["ok"].append(rel)
        log(f"  → 写入 {target}（{len(got)} 片，{len(text)} 字符）"
            if len(got) > 1 else f"  → 写入 {target}")
    return stats


def epub_to_md(paths: list[Path], force: bool):
    for p in paths:
        rel = p.as_posix()
        target = p.with_suffix(".md")
        if target.exists() and target.stat().st_size > 0 and not force:
            log(f"跳过（已存在）{rel}")
            continue
        log(f"  · {rel} 用 pandoc 本地提取正文")
        r = subprocess.run(["pandoc", "-f", "epub", "-t", "gfm-raw_html", "--wrap=none",
                            "--markdown-headings=atx", str(p)],
                           capture_output=True)
        if r.returncode != 0:
            log(f"  ✗ pandoc 失败：{r.stderr.decode('utf-8', 'replace').strip()[:300]}")
            continue
        text = r.stdout.decode("utf-8", "replace")
        # 去掉孤立的图片引用行（未解出图片资源）与 calibre 生成的 “\” 空行
        text = re.sub(r"^\s*!\[[^\]]*\]\([^)]*\)\s*$", "", text, flags=re.M)
        text = re.sub(r"^\s*\\\s*$", "", text, flags=re.M)
        text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
        target.write_text(text, "utf-8")
        log(f"  → 写入 {target}（{len(text)} 字符）")


# ---------------------------------------------------------------- main
def main():
    global INPUT, WORK, ZIPS, STATE
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=".", help="输入目录（默认当前目录）")
    ap.add_argument("--match", default=None, help="只处理相对路径包含该子串的文件")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的 .md")
    ap.add_argument("--epub", action="store_true", help="只处理 epub（本地 pandoc）")
    ap.add_argument("--no-epub", action="store_true", help="跳过 epub")
    args = ap.parse_args()

    INPUT = Path(args.input).resolve()
    if not INPUT.is_dir():
        sys.exit(f"找不到输入目录：{args.input}")
    WORK.mkdir(parents=True, exist_ok=True)

    files = sorted(p.relative_to(INPUT)
                   for p in INPUT.rglob("*")
                   if p.is_file() and p.suffix.lower() in (API_EXTS | LOCAL_EXTS))
    if args.match:
        files = [p for p in files if args.match in p.as_posix()]
    api_files = [INPUT / p for p in files if (INPUT / p).suffix.lower() in API_EXTS]
    local_files = [INPUT / p for p in files if (INPUT / p).suffix.lower() in LOCAL_EXTS]
    if args.epub:
        api_files = []
    if args.no_epub:
        local_files = []

    if not TOKEN:
        sys.exit("环境变量 MINERU_TOKEN 未设置")
    if not api_files and not local_files:
        sys.exit("输入目录里没有可处理的文件（支持 .pdf/.docx/.doc/.epub）")

    if local_files:
        log(f"== 本地转换 epub（{len(local_files)} 个）")
        epub_to_md(local_files, args.force)

    if not api_files:
        return
    tasks = plan_tasks(api_files, args.force)
    if not tasks:
        log("没有需要上传解析的文件。")
        return
    log(f"== MinerU（{MODEL}）共 {len(tasks)} 个任务，分 "
        f"{(len(tasks) + BATCH_MAX - 1) // BATCH_MAX} 批")

    st = load_state()
    failures = []
    total_ok = 0
    for i in range(0, len(tasks), BATCH_MAX):
        chunk = tasks[i:i + BATCH_MAX]
        log(f"-- 第 {i // BATCH_MAX + 1} 批（{len(chunk)} 个）")
        try:
            batch_id, submitted = submit_batch(chunk)
        except Exception as e:
            log(f"  ✗ 提交失败：{e}")
            failures += [f"{t['rel']}（提交失败）" for t in chunk]
            continue
        st.setdefault("batches", {})[batch_id] = {
            "items": [{"rel": t["rel"], "part": t["part"], "target": str(t["target"])}
                      for t in submitted]}
        save_state(st)
        results = poll_batch(batch_id, submitted)
        stats = write_merged(results)
        total_ok += len(stats["ok"])
        failures += [f"{r['rel']}：{r['error']}" for r in results if "error" in r]
        save_state(st)

    log(f"\n== 完成：{total_ok} 个文件写入成功")
    if failures:
        log("以下未成功：")
        for f in failures:
            log(f"  - {f}")


if __name__ == "__main__":
    INPUT = Path(".")
    WORK = Path(tempfile.gettempdir()) / "mineru-to-md"
    ZIPS = WORK / "zips"
    STATE = WORK / "state.json"
    main()
