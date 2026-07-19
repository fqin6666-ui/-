#!/usr/bin/env python3
import atexit
import hashlib
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
import zipfile
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from urllib import error as urlerror
from urllib import request as urlrequest

IS_FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
if IS_FROZEN:
    WORKSPACE = APP_DIR
    WORK_DIR = RESOURCE_DIR
else:
    PROJECT_ROOT = APP_DIR.parent
    LEGACY_WORKSPACE = APP_DIR.parents[1]
    if (PROJECT_ROOT / "batch_order_cards.py").exists():
        WORKSPACE = PROJECT_ROOT
        WORK_DIR = PROJECT_ROOT
    else:
        WORKSPACE = LEGACY_WORKSPACE
        WORK_DIR = WORKSPACE / "work"
OUTPUTS_DIR = (APP_DIR / "outputs") if IS_FROZEN else (WORKSPACE / "outputs")
CACHE_ROOT = Path.home() / ".codex" / "cache" / "order-card-template-match"
CACHE_MAX_AGE_DAYS = 30
CACHE_MAX_FILES = 20
BATCH_SCRIPT = WORK_DIR / "batch_order_cards.py"
CLEAR_SCRIPT = WORK_DIR / "clear_generated_ps_layers.vbs"
STATIC_DIR = RESOURCE_DIR / "static"
HISTORY_PATH = APP_DIR / "ui-history.json"
HISTORY_DELETED_PATH = APP_DIR / "ui-history-deleted.json"

sys.path.insert(0, str(WORK_DIR))
sys.path.insert(0, str(Path.home() / ".codex" / "skills" / "order-card-template-match" / "scripts"))

import batch_order_cards as batch  # noqa: E402
import match_order_card_template as matcher  # noqa: E402

JOBS = {}
JOBS_LOCK = threading.Lock()
HISTORY_LOCK = threading.Lock()
PHOTOSHOP_FOCUS_LOCK = threading.Lock()
PHOTOSHOP_FOCUS_PROC = None
PHOTOSHOP_LAST_TARGET_NAMES = []
UXP_BRIDGE_PROC = None
UXP_BRIDGE_URL = os.environ.get("CARD_MAKER_UXP_BRIDGE_URL", "http://127.0.0.1:8795").rstrip("/")
APP_EDITION = "high-accuracy-1"


def json_response(handler, payload, status=200):
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def read_body(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if length <= 0:
        return {}
    raw = handler.rfile.read(length).decode("utf-8")
    return json.loads(raw) if raw else {}


def job_update(job_id, **fields):
    with JOBS_LOCK:
        job = JOBS[job_id]
        job.update(fields)
        job["updatedAt"] = time.time()
        return job


def create_job(kind, title):
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "kind": kind,
            "title": title,
            "status": "running",
            "message": "已开始",
            "log": [],
            "createdAt": time.time(),
            "updatedAt": time.time(),
            "result": None,
            "error": None,
        }
    return job_id


def append_log(job_id, line):
    if not line:
        return
    with JOBS_LOCK:
        job = JOBS[job_id]
        job["log"].append(line)
        job["log"] = job["log"][-300:]
        job["updatedAt"] = time.time()


def batch_message_from_log(line):
    text = (line or "").strip()
    if not text:
        return ""
    live_prefixes = (
        "匹配线程：",
        "强制刷新缓存已启用",
        "开始匹配第 ",
        "已匹配第 ",
        "正在生成 Photoshop 脚本",
        "正在交给 Photoshop 执行",
    )
    if text.startswith(live_prefixes):
        return text
    if text.startswith("failed row "):
        return "有订单行匹配失败，继续处理剩余行"
    if text.startswith("photoshop script failed"):
        return "Photoshop 脚本执行失败"
    if text.startswith("batch complete"):
        return "正在整理作图结果"
    return ""


def get_rows_arg(rows):
    if isinstance(rows, list):
        return ",".join(str(int(row)) for row in rows)
    return str(rows or "").strip()


def parse_rows_from_workbook(workbook_path, start_row=2, end_row=0):
    workbook = Path(workbook_path)
    rows = []
    with zipfile.ZipFile(workbook) as zf:
        sheet_path = matcher.first_sheet_path(zf)
        header_cols = batch.header_map(zf, sheet_path)
        headers_by_col = {col: name for name, col in header_cols.items()}
        for row_number in batch.iter_sheet_rows(zf, sheet_path):
            if row_number < int(start_row or 2):
                continue
            if int(end_row or 0) and row_number > int(end_row):
                continue
            values = batch.row_values(zf, sheet_path, row_number)
            blocks = batch.apply_text_style_inheritance(
                [batch.block_from_headers(values, header_cols, i) for i in (1, 2, 3, 4)]
            )
            front = [blocks[0], blocks[1]]
            back = [blocks[2], blocks[3]]
            meta = batch.row_meta_from_headers(values, header_cols)
            color = meta["color"]
            preview = values.get(meta["previewCol"], "")
            source_preview = extract_source_preview_from_workbook(zf, sheet_path, headers_by_col, values, meta, row_number, workbook)
            has_content = batch.has_text(blocks)
            if color or has_content:
                rows.append({
                    "row": row_number,
                    "color": color,
                    "orderNo": meta["orderNo"],
                    "orderId": meta["orderId"],
                    "quantity": meta["quantity"],
                    "attrs": row_attributes_from_values(values, header_cols),
                    "previewCell": preview,
                    "sourcePreview": file_url(source_preview),
                    "active": bool(color),
                    "front": [b for b in front if str(b["content"]).strip()],
                    "back": [b for b in back if str(b["content"]).strip()],
                })
    return rows


def row_attributes_from_values(values, header_cols):
    labels = {
        1: "业务员",
        2: "品名",
        3: "规格",
        4: "颜色",
        5: "尺寸",
        6: "款式",
        7: "订单序号",
        8: "订单编号",
        9: "数量",
        10: "备注",
        11: "作图备注",
    }
    attrs = {
        label: batch.value_for_header(values, header_cols, label, col)
        for col, label in labels.items()
    }
    text_blocks = batch.apply_text_style_inheritance(
        [batch.block_from_headers(values, header_cols, slot) for slot in (1, 2, 3, 4)]
    )
    for slot, text_block in enumerate(text_blocks, start=1):
        side = "正面" if slot in (1, 2) else "背面"
        prefix = f"{side}{slot}"
        attrs[f"{prefix}内容"] = text_block.get("content", "")
        attrs[f"{prefix}字体"] = text_block.get("font", "")
        attrs[f"{prefix}颜色"] = text_block.get("color", "")
        attrs[f"{prefix}图标"] = text_block.get("icon", "")
        attrs[f"{prefix}备注"] = text_block.get("remark", "")
    return attrs


def row_attributes_from_workbook(workbook_path, row_number):
    try:
        with zipfile.ZipFile(workbook_path) as zf:
            sheet_path = matcher.first_sheet_path(zf)
            values = batch.row_values(zf, sheet_path, int(row_number))
            header_cols = batch.header_map(zf, sheet_path)
        return row_attributes_from_values(values, header_cols)
    except Exception:
        return {}


def row_attributes_for_rows(workbook_path, rows):
    result = {}
    for row in rows:
        result[str(row)] = row_attributes_from_workbook(workbook_path, row)
    return result


def load_results(output_dir):
    output = Path(output_dir)
    summary_path = output / "batch-summary.json"
    manifest_path = output / "batch-manifest.json"
    summary = {}
    manifest = []
    if summary_path.exists():
        summary = json.loads(summary_path.read_text("utf-8"))
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text("utf-8"))
    workbook = summary.get("workbook", "")
    items = []
    skipped_pending = 0
    for item in manifest:
        fallback = item.get("globalFallback") or {}
        row_dir = Path(item.get("outputDir", ""))
        front_preview_path = Path(item.get("frontPreview", ""))
        back_preview_path = Path(item.get("backPreview", ""))
        if not front_preview_path.exists() or not back_preview_path.exists():
            skipped_pending += 1
            continue
        attrs = row_attributes_from_workbook(workbook, item.get("row")) if workbook else {}
        front_distance = item.get("bestFront", {}).get("frontScore")
        back_distance = item.get("bestBack", {}).get("backScore")
        order_front = item.get("orderFront") or {}
        order_back = item.get("orderBack") or {}
        items.append({
            "row": item.get("row"),
            "color": item.get("color"),
            "orderNo": item.get("orderNo"),
            "orderId": item.get("orderId"),
            "attrs": attrs,
            "sourcePreview": file_url(source_preview_path(row_dir, item, workbook)),
            "sourceFront": file_url(row_dir / "preview-front-crop.png"),
            "sourceBack": file_url(row_dir / "preview-back-crop.png"),
            "frontPreview": file_url(front_preview_path),
            "backPreview": file_url(back_preview_path),
            "orderFront": file_url(order_front.get("copyPath") or item.get("orderFrontImage")),
            "orderBack": file_url(order_back.get("copyPath") or item.get("orderBackImage")),
            "orderFrontImage": Path(order_front.get("path", "")).name,
            "orderBackImage": Path(order_back.get("path", "")).name,
            "frontImage": Path(item.get("bestFront", {}).get("path", "")).name,
            "backImage": Path(item.get("bestBack", {}).get("path", "")).name,
            "frontFolder": item.get("bestFront", {}).get("folder") or item.get("matchedFolder", {}).get("name", ""),
            "backFolder": item.get("bestBack", {}).get("folder") or item.get("matchedFolder", {}).get("name", ""),
            "frontUsed": (fallback.get("used") or {}).get("front", "local"),
            "backUsed": (fallback.get("used") or {}).get("back", "local"),
            "frontScore": batch.similarity_score(front_distance),
            "backScore": batch.similarity_score(back_distance),
            "frontDistance": front_distance,
            "backDistance": back_distance,
            "rowDir": item.get("outputDir"),
        })
    return {
        "summary": summary,
        "items": items,
        "manifestCount": len(manifest),
        "pendingCount": skipped_pending,
    }


def source_preview_path(row_dir, item, workbook=""):
    direct = Path(item.get("sourcePreview", ""))
    if direct.exists():
        return direct
    row = item.get("row")
    patterns = [
        f"row{row}_col*.*",
        f"row{row}_image*.*",
        "row*_col*.*",
        "row*_image*.*",
    ]
    ignored_prefixes = ("preview-", "ps-preview-", "best-match-", "order-match-", "candidate-", "global-")
    for pattern in patterns:
        for path in sorted(row_dir.glob(pattern)):
            if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                continue
            if path.name.startswith(ignored_prefixes):
                continue
            return path
    if workbook and item.get("row"):
        try:
            with zipfile.ZipFile(workbook) as zf:
                sheet_path = matcher.first_sheet_path(zf)
                header_cols = batch.header_map(zf, sheet_path)
                headers_by_col = {col: name for name, col in header_cols.items()}
                values = batch.row_values(zf, sheet_path, int(item.get("row")))
                meta = batch.row_meta_from_headers(values, header_cols)
                extracted = extract_source_preview_from_workbook(zf, sheet_path, headers_by_col, values, meta, int(item.get("row")), workbook)
                if extracted:
                    return Path(extracted)
        except Exception:
            return Path("")
    return Path("")


def walk_directory_usage(path):
    root = Path(path)
    if not root.exists():
        return {"exists": False, "bytes": 0, "files": 0, "dirs": 0}
    if not root.is_dir():
        return {"exists": True, "bytes": root.stat().st_size, "files": 1, "dirs": 0}
    total = 0
    files = 0
    dirs = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        dirs += 1
                        stack.append(Path(entry.path))
                    else:
                        files += 1
                        total += stat.st_size
        except OSError:
            continue
    return {"exists": True, "bytes": total, "files": files, "dirs": dirs}


def output_dir_status(output_dir):
    path = Path(output_dir).expanduser()
    usage = walk_directory_usage(path)
    usage["path"] = str(path)
    usage["root"] = str(OUTPUTS_DIR)
    return usage


def ensure_clearable_output_dir(output_dir):
    path = Path(output_dir).expanduser().resolve()
    outputs_root = OUTPUTS_DIR.resolve()
    path_text = os.path.normcase(os.path.abspath(str(path)))
    root_text = os.path.normcase(os.path.abspath(str(outputs_root)))
    if path_text == root_text or os.path.commonpath([path_text, root_text]) != root_text:
        raise ValueError(f"只能清空本工具 outputs 下的具体输出目录：{outputs_root}")
    if not path.exists():
        return path
    if not path.is_dir():
        raise ValueError("输出目录不是文件夹")
    return path


def clear_output_dir(output_dir):
    path = ensure_clearable_output_dir(output_dir)
    before = walk_directory_usage(path)
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        after = walk_directory_usage(path)
        return {"cleared": True, "before": before, "after": after, "path": str(path)}
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)
    after = walk_directory_usage(path)
    return {"cleared": True, "before": before, "after": after, "path": str(path)}


def cache_storage_files():
    root = CACHE_ROOT
    if not root.exists():
        return []
    files = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        files.append({
            "path": path,
            "bytes": stat.st_size,
            "mtime": stat.st_mtime,
        })
    files.sort(key=lambda item: item["mtime"], reverse=True)
    return files


def cache_cleanup_plan(max_age_days=CACHE_MAX_AGE_DAYS, max_files=CACHE_MAX_FILES):
    files = cache_storage_files()
    cutoff = time.time() - max(0, int(max_age_days)) * 86400
    protected = {item["path"] for item in files[:max(0, int(max_files))]}
    protected.update(item["path"] for item in files if item["mtime"] >= cutoff)
    delete_files = [item for item in files if item["path"] not in protected]
    return {
        "files": files,
        "deleteFiles": delete_files,
        "deleteBytes": sum(item["bytes"] for item in delete_files),
        "maxAgeDays": max_age_days,
        "maxFiles": max_files,
    }


def cache_storage_status():
    usage = walk_directory_usage(CACHE_ROOT)
    plan = cache_cleanup_plan()
    usage.update({
        "path": str(CACHE_ROOT),
        "policy": {
            "maxAgeDays": CACHE_MAX_AGE_DAYS,
            "maxFiles": CACHE_MAX_FILES,
        },
        "prunableFiles": len(plan["deleteFiles"]),
        "prunableBytes": plan["deleteBytes"],
    })
    files = plan["files"]
    if files:
        usage["newestAt"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(files[0]["mtime"]))
        usage["oldestAt"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(files[-1]["mtime"]))
    return usage


def remove_empty_dirs(root):
    if not root.exists():
        return
    for path in sorted([p for p in root.rglob("*") if p.is_dir()], key=lambda p: len(p.parts), reverse=True):
        try:
            path.rmdir()
        except OSError:
            pass


def prune_cache_storage():
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    before = cache_storage_status()
    plan = cache_cleanup_plan()
    deleted = 0
    for item in plan["deleteFiles"]:
        try:
            item["path"].unlink()
            deleted += 1
        except OSError:
            pass
    remove_empty_dirs(CACHE_ROOT)
    after = cache_storage_status()
    return {
        "mode": "prune",
        "deleted": deleted,
        "freedBytes": max(0, int(before.get("bytes", 0)) - int(after.get("bytes", 0))),
        "before": before,
        "after": after,
    }


def clear_cache_storage():
    before = cache_storage_status()
    if CACHE_ROOT.exists():
        for child in CACHE_ROOT.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    after = cache_storage_status()
    return {
        "mode": "all",
        "deleted": int(before.get("files", 0)),
        "freedBytes": max(0, int(before.get("bytes", 0)) - int(after.get("bytes", 0))),
        "before": before,
        "after": after,
    }


def load_history():
    with HISTORY_LOCK:
        if not HISTORY_PATH.exists():
            return []
        try:
            return json.loads(HISTORY_PATH.read_text("utf-8"))
        except Exception:
            return []


def load_deleted_history_ids():
    with HISTORY_LOCK:
        if not HISTORY_DELETED_PATH.exists():
            return set()
        try:
            return set(json.loads(HISTORY_DELETED_PATH.read_text("utf-8")))
        except Exception:
            return set()


def save_deleted_history_ids(ids):
    with HISTORY_LOCK:
        HISTORY_DELETED_PATH.write_text(json.dumps(sorted(ids), ensure_ascii=False, indent=2), "utf-8")


def mark_history_deleted(entry_id):
    if not entry_id:
        return
    ids = load_deleted_history_ids()
    ids.add(entry_id)
    save_deleted_history_ids(ids)


def save_history(entries):
    with HISTORY_LOCK:
        HISTORY_PATH.write_text(json.dumps(entries, ensure_ascii=False, indent=2), "utf-8")


def add_history_entry(entry):
    if entry.get("id") in load_deleted_history_ids():
        return
    entries = load_history()
    entries = [old for old in entries if old.get("id") != entry.get("id")]
    entries.insert(0, entry)
    save_history(entries[:200])


def update_history_entry(entry_id, **fields):
    entries = load_history()
    changed = False
    for entry in entries:
        if entry.get("id") == entry_id:
            entry.update(fields)
            changed = True
            break
    if changed:
        save_history(entries[:200])


def history_with_live_jobs():
    entries = load_history()
    deleted_ids = load_deleted_history_ids()
    entries = [entry for entry in entries if entry.get("id") not in deleted_ids]
    with JOBS_LOCK:
        live_jobs = {job_id: dict(job) for job_id, job in JOBS.items()}
    changed = False
    known_ids = {entry.get("id") for entry in entries}
    for entry in entries:
        job = live_jobs.get(entry.get("jobId") or entry.get("id"))
        if not job:
            continue
        for key in ("status", "message", "error"):
            if entry.get(key) != job.get(key):
                entry[key] = job.get(key)
                changed = True
        if job.get("updatedAt"):
            entry["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(job["updatedAt"]))
            changed = True
    for entry in entries:
        if entry.get("status") != "running":
            continue
        if live_jobs.get(entry.get("jobId") or entry.get("id")):
            continue
        output_dir = Path(entry.get("outputDir", ""))
        summary_path = output_dir / "batch-summary.json"
        if summary_path.exists():
            try:
                summary = json.loads(summary_path.read_text("utf-8"))
                failures = summary.get("failures") or []
                entry["status"] = "error" if failures else "done"
                entry["message"] = "作图完成，有失败行" if failures else "作图完成"
                entry["count"] = int(summary.get("processed") or entry.get("count") or 0)
            except Exception:
                entry["status"] = "done"
                entry["message"] = "作图完成"
        else:
            entry["status"] = "interrupted"
            entry["message"] = "任务已中断或服务已重启"
        entry["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        changed = True
    for job_id, job in live_jobs.items():
        if job_id in deleted_ids or job_id in known_ids or job.get("kind") != "make":
            continue
        result = job.get("result") or {}
        entries.insert(0, {
            "id": job_id,
            "jobId": job_id,
            "title": job.get("title") or "批量作图",
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(job.get("createdAt", time.time()))),
            "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(job.get("updatedAt", time.time()))),
            "outputDir": str(result.get("outputDir", "")),
            "status": job.get("status"),
            "message": job.get("message"),
            "error": job.get("error"),
            "count": 0,
        })
        changed = True
    if changed:
        save_history(entries[:200])
    return entries[:200]


def delete_history_entry(entry_id, delete_files=False):
    mark_history_deleted(entry_id)
    entries = load_history()
    target = next((entry for entry in entries if entry.get("id") == entry_id), None)
    entries = [entry for entry in entries if entry.get("id") != entry_id]
    save_history(entries)
    if delete_files and target and target.get("outputDir"):
        import shutil
        path = Path(target["outputDir"])
        if path.exists() and path.is_dir() and OUTPUTS_DIR in path.parents:
            shutil.rmtree(path, ignore_errors=True)
    return target is not None


def delete_history_entries(entry_ids, delete_files=False):
    count = 0
    for entry_id in entry_ids or []:
        if delete_history_entry(str(entry_id), delete_files):
            count += 1
    return count


def file_url(path):
    if not path or not str(path):
        return ""
    from urllib.parse import quote
    return "/file?path=" + quote(str(path), safe="")


def preview_cache_dir(workbook_path):
    workbook = Path(workbook_path)
    try:
        stamp = f"{workbook.resolve()}|{workbook.stat().st_mtime_ns}"
    except OSError:
        stamp = str(workbook)
    key = hashlib.sha1(stamp.encode("utf-8", errors="ignore")).hexdigest()[:16]
    path = OUTPUTS_DIR / "_preview-cache" / key
    path.mkdir(parents=True, exist_ok=True)
    return path


def extract_source_preview_from_workbook(zf, sheet_path, headers_by_col, values, meta, row_number, workbook_path):
    out_dir = preview_cache_dir(workbook_path)
    try:
        images = matcher.extract_row_images(zf, sheet_path, headers_by_col, row_number, out_dir)
    except Exception:
        images = []
    preview = next((img for img in images if img.get("col") == meta.get("previewCol")), None) or (images[0] if images else None)
    if preview is None:
        try:
            preview = batch.extract_wps_cell_image(zf, values, meta.get("previewCol"), row_number, out_dir, headers_by_col)
        except Exception:
            preview = None
    path = Path((preview or {}).get("path", ""))
    return str(path) if path.exists() else ""


def first_existing(paths):
    for path in paths:
        if path and Path(path).exists():
            return str(path)
    return ""


def default_workbook():
    return first_existing([os.environ.get("CARD_MAKER_WORKBOOK", "")])


def default_template_root():
    candidates = [
        os.environ.get("CARD_MAKER_TEMPLATE_ROOT", ""),
    ]
    return first_existing(candidates)


def default_psd_template():
    candidates = [
        os.environ.get("CARD_MAKER_PSD_TEMPLATE", ""),
        str(WORKSPACE / "1模板cmyk.psd"),
    ]
    return first_existing(candidates)


def parse_probe_output(text):
    result = {}
    for line in (text or "").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if value.lower() in {"true", "false"}:
            result[key.strip()] = value.lower() == "true"
        else:
            result[key.strip()] = value
    return result


def probe_photoshop(psd_template="", launch=False):
    probe_path = WORK_DIR / "_photoshop_probe.vbs"
    probe_path.write_text(
        r'''
On Error Resume Next
Dim launchMode, templatePath, app, fso
launchMode = WScript.Arguments.Item(0)
templatePath = ""
If WScript.Arguments.Count > 1 Then templatePath = WScript.Arguments.Item(1)
Err.Clear
If launchMode = "1" Then
  Set app = CreateObject("Photoshop.Application")
Else
  Set app = GetObject(, "Photoshop.Application")
End If
If Err.Number <> 0 Then
  WScript.Echo "ok=false"
  WScript.Echo "running=false"
  WScript.Echo "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.Quit 0
End If
WScript.Echo "ok=true"
WScript.Echo "running=true"
WScript.Echo "documents=" & CStr(app.Documents.Count)
If app.Documents.Count > 0 Then
  WScript.Echo "activeName=" & app.ActiveDocument.Name
  Err.Clear
  WScript.Echo "activePath=" & CStr(app.ActiveDocument.FullName)
End If
If templatePath <> "" Then
  Set fso = CreateObject("Scripting.FileSystemObject")
  WScript.Echo "templateExists=" & LCase(CStr(fso.FileExists(templatePath)))
  WScript.Echo "templateOpen=false"
  If fso.FileExists(templatePath) Then
    Dim targetPath, i, docPath
    targetPath = LCase(fso.GetAbsolutePathName(templatePath))
    For i = 1 To app.Documents.Count
      Err.Clear
      docPath = LCase(CStr(app.Documents.Item(i).FullName))
      If Err.Number = 0 Then
        If docPath = targetPath Then WScript.Echo "templateOpen=true"
      End If
    Next
  End If
End If
''',
        "utf-8",
    )
    cmd = ["cscript", "//nologo", str(probe_path), "1" if launch else "0", str(psd_template or "")]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="mbcs", errors="replace")
    data = parse_probe_output((proc.stdout or "") + "\n" + (proc.stderr or ""))
    data["exitCode"] = proc.returncode
    data["psdTemplate"] = psd_template
    return data


def reset_focus_worker():
    global PHOTOSHOP_FOCUS_PROC
    proc = PHOTOSHOP_FOCUS_PROC
    PHOTOSHOP_FOCUS_PROC = None
    if proc and proc.poll() is None:
        try:
            proc.stdin.write("__QUIT__\n")
            proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass


def reset_uxp_bridge():
    global UXP_BRIDGE_PROC
    proc = UXP_BRIDGE_PROC
    UXP_BRIDGE_PROC = None
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass


atexit.register(reset_focus_worker)
atexit.register(reset_uxp_bridge)


def ensure_focus_worker(worker_vbs_path):
    global PHOTOSHOP_FOCUS_PROC
    if PHOTOSHOP_FOCUS_PROC and PHOTOSHOP_FOCUS_PROC.poll() is None:
        return PHOTOSHOP_FOCUS_PROC
    PHOTOSHOP_FOCUS_PROC = subprocess.Popen(
        ["cscript", "//nologo", str(worker_vbs_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="mbcs",
        errors="replace",
        bufsize=1,
    )
    return PHOTOSHOP_FOCUS_PROC


def run_focus_jsx_once(vbs_path, jsx_path):
    proc = subprocess.run(
        ["cscript", "//nologo", str(vbs_path), str(jsx_path)],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    data = parse_probe_output((proc.stdout or "") + "\n" + (proc.stderr or ""))
    data["exitCode"] = proc.returncode
    data["worker"] = "single"
    return data


def run_focus_jsx(worker_vbs_path, vbs_path, jsx_path):
    with PHOTOSHOP_FOCUS_LOCK:
        try:
            proc = ensure_focus_worker(worker_vbs_path)
            proc.stdin.write(str(jsx_path) + "\n")
            proc.stdin.flush()
            lines = []
            while True:
                line = proc.stdout.readline()
                if line == "":
                    raise RuntimeError("Photoshop focus worker stopped")
                line = line.rstrip()
                if line == "__END__":
                    break
                lines.append(line)
            data = parse_probe_output("\n".join(lines))
            data["exitCode"] = proc.poll() if proc.poll() is not None else 0
            data["worker"] = "persistent"
            if str(data.get("ok", "")).lower() == "true":
                return data
            reset_focus_worker()
            fallback = run_focus_jsx_once(vbs_path, jsx_path)
            fallback["fallbackReason"] = data.get("error", "")
            return fallback
        except Exception as exc:
            reset_focus_worker()
            fallback = run_focus_jsx_once(vbs_path, jsx_path)
            fallback["fallbackReason"] = str(exc)
            return fallback


def bridge_json(path, payload=None, timeout=0.35):
    url = f"{UXP_BRIDGE_URL}{path}"
    data = None
    headers = {}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urlrequest.Request(url, data=data, headers=headers, method=method)
    with urlrequest.urlopen(req, timeout=timeout) as response:
        raw = response.read().decode("utf-8")
    return json.loads(raw) if raw else {}


def ensure_uxp_bridge():
    global UXP_BRIDGE_PROC
    try:
        return bridge_json("/api/status", timeout=0.2)
    except Exception:
        pass
    if UXP_BRIDGE_PROC and UXP_BRIDGE_PROC.poll() is None:
        return None
    bridge_script = WORKSPACE / "uxp-exploration" / "bridge" / "uxp_bridge.py"
    if not bridge_script.exists():
        return None
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    UXP_BRIDGE_PROC = subprocess.Popen(
        [sys.executable, str(bridge_script)],
        cwd=str(WORKSPACE),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    deadline = time.time() + 1.5
    while time.time() < deadline:
        try:
            return bridge_json("/api/status", timeout=0.2)
        except Exception:
            time.sleep(0.1)
    return None


def focus_photoshop_row_uxp(psd_template="", row=0, side="front", wait_seconds=1.8):
    row_number = int(row or 0)
    side_name = "back" if str(side).lower() == "back" else "front"
    status = ensure_uxp_bridge()
    if not status:
        return {"ok": False, "error": "UXP bridge unavailable"}
    if "connectedClients" not in status:
        return {"ok": False, "error": "UXP bridge needs restart"}
    if not status.get("connectedClients"):
        return {"ok": False, "error": "UXP plugin not connected"}
    command_id = str(uuid.uuid4())
    bridge_json("/api/commands", {
        "id": command_id,
        "type": "focusRow",
        "row": row_number,
        "side": side_name,
        "psdTemplate": psd_template or "",
    }, timeout=0.35)
    deadline = time.time() + wait_seconds
    last_result = None
    while time.time() < deadline:
        try:
            data = bridge_json(f"/api/commands/result?id={command_id}", timeout=0.25)
            last_result = data.get("result")
            if last_result:
                if last_result.get("ok"):
                    return {
                        "ok": "true",
                        "mode": "uxp",
                        "row": row_number,
                        "side": side_name,
                        "message": f"已通过 UXP 切到 Photoshop：第 {row_number} 行{'背面' if side_name == 'back' else '正面'}",
                    }
                return {"ok": False, "mode": "uxp", "error": last_result.get("error") or "UXP focus failed"}
        except Exception:
            pass
        time.sleep(0.04)
    return {"ok": False, "mode": "uxp", "error": "UXP focus timeout", "lastResult": last_result}


def focus_photoshop_row(psd_template="", row=0, side="front"):
    global PHOTOSHOP_LAST_TARGET_NAMES
    side_name = "BACK" if str(side).lower() == "back" else "FRONT"
    row_number = int(row or 0)
    jsx_path = WORK_DIR / "_photoshop_focus_row.jsx"
    vbs_path = WORK_DIR / "_photoshop_focus_row.vbs"
    worker_vbs_path = WORK_DIR / "_photoshop_focus_worker.vbs"
    side_abbr = "B" if side_name == "BACK" else "F"
    side_index = "2" if side_name == "BACK" else "1"
    target_names = [
        f"{row_number}_{side_abbr}",
        f"{row_number}_{side_index}",
        f"BATCH_ROW{row_number}_{side_name}_GROUP",
        f"BATCH_ROW{row_number}_ROW{row_number}_{side_name}_GROUP",
        f"BATCH_ROW{row_number}_{side_name}",
    ]
    if os.environ.get("CARD_MAKER_DISABLE_UXP_FOCUS", "").strip() not in {"1", "true", "TRUE"}:
        uxp_result = focus_photoshop_row_uxp(psd_template=psd_template, row=row_number, side=side)
        if str(uxp_result.get("ok", "")).lower() == "true":
            PHOTOSHOP_LAST_TARGET_NAMES = target_names
            return uxp_result
    jsx_path.write_text(
        f'''
#target photoshop
app.displayDialogs = DialogModes.NO;
var psdPath = {json.dumps(str(psd_template or ""), ensure_ascii=True)};
var rowNumber = {row_number};
var sideName = {json.dumps(side_name)};
var previousTargetNames = {json.dumps(PHOTOSHOP_LAST_TARGET_NAMES, ensure_ascii=True)};

function normPath(value) {{
  return String(value || "").replace(/\\\\/g, "/").toLowerCase();
}}

function openOrSelectDocument(path) {{
  if (path) {{
    var file = new File(path);
    if (!file.exists) throw new Error("PSD template does not exist: " + path);
    for (var i = 0; i < app.documents.length; i++) {{
      try {{
        if (normPath(app.documents[i].fullName.fsName) === normPath(file.fsName)) {{
          app.activeDocument = app.documents[i];
          return app.activeDocument;
        }}
      }} catch (err) {{}}
    }}
    return app.open(file);
  }}
  if (app.documents.length < 1) throw new Error("No Photoshop document is open.");
  return app.activeDocument;
}}

function findLayerSet(container, name) {{
  for (var i = 0; i < container.layerSets.length; i++) {{
    var group = container.layerSets[i];
    if (group.name === name) return group;
    var nested = findLayerSet(group, name);
    if (nested) return nested;
  }}
  return null;
}}

function isBatchGroup(group) {{
  var name = String(group.name || "");
  return name.indexOf("BATCH_ROW") === 0 || /^\\d+_[FB]$/.test(name) || /^\\d+_[12]$/.test(name);
}}

function groupMatchesTarget(group) {{
  var name = String(group.name || "");
  if (name === legacyTargetName || name === rowTargetName || name === compactTargetName || name === shortTargetName || name === numericTargetName) return true;
  if (name.indexOf("BATCH_ROW" + rowNumber + "_") !== 0) return false;
  if (sideName === "FRONT" && name.indexOf("FRONT") >= 0) return true;
  if (sideName === "BACK" && name.indexOf("BACK") >= 0) return true;
  if (sideName === "FRONT" && name.indexOf("_F_") >= 0) return true;
  if (sideName === "BACK" && name.indexOf("_B_") >= 0) return true;
  if (sideName === "FRONT" && name.indexOf("\\u6b63\\u9762") >= 0) return true;
  if (sideName === "BACK" && name.indexOf("\\u80cc\\u9762") >= 0) return true;
  return false;
}}

function findTargetLayerSet(container) {{
  for (var i = 0; i < container.layerSets.length; i++) {{
    var group = container.layerSets[i];
    if (groupMatchesTarget(group)) return group;
    var nested = findTargetLayerSet(group);
    if (nested) return nested;
  }}
  return null;
}}

function setBatchVisibility(container, target) {{
  for (var i = 0; i < container.layerSets.length; i++) {{
    var group = container.layerSets[i];
    if (isBatchGroup(group)) group.visible = group === target;
    setBatchVisibility(group, target);
  }}
}}

function showAllInside(container) {{
  for (var i = 0; i < container.layers.length; i++) {{
    var layer = container.layers[i];
    layer.visible = true;
    if (layer.typename === "LayerSet") showAllInside(layer);
  }}
}}

function showParents(layer) {{
  var parent = layer.parent;
  while (parent && parent.typename === "LayerSet") {{
    parent.visible = true;
    parent = parent.parent;
  }}
}}

function bringLayerToTop(layer, doc) {{
  try {{
    layer.move(doc, ElementPlacement.PLACEATBEGINNING);
  }} catch (e1) {{
    try {{
      layer.move(doc.layers[0], ElementPlacement.PLACEBEFORE);
    }} catch (e2) {{}}
  }}
}}

var doc = openOrSelectDocument(psdPath);
var sideAbbr = sideName === "BACK" ? "B" : "F";
var sideIndex = sideName === "BACK" ? "2" : "1";
var legacyTargetName = "BATCH_ROW" + rowNumber + "_" + sideName + "_GROUP";
var rowTargetName = "BATCH_ROW" + rowNumber + "_ROW" + rowNumber + "_" + sideName + "_GROUP";
var compactTargetName = "BATCH_ROW" + rowNumber + "_" + sideName;
var shortTargetName = rowNumber + "_" + sideAbbr;
var numericTargetName = rowNumber + "_" + sideIndex;
var target = findLayerSet(doc, shortTargetName) || findLayerSet(doc, numericTargetName) || findLayerSet(doc, legacyTargetName) || findLayerSet(doc, rowTargetName) || findLayerSet(doc, compactTargetName) || findTargetLayerSet(doc);
if (previousTargetNames && previousTargetNames.length) {{
  for (var p = 0; p < previousTargetNames.length; p++) {{
    var previous = findLayerSet(doc, previousTargetNames[p]);
    if (previous && previous !== target) previous.visible = false;
  }}
}} else {{
  setBatchVisibility(doc, target);
}}
if (target) {{
  showParents(target);
  target.visible = true;
  showAllInside(target);
  doc.activeLayer = target;
}}
app.bringToFront();
''',
        "utf-8",
    )
    if not vbs_path.exists():
        vbs_path.write_text(
            r'''
On Error Resume Next
Dim app, jsxPath
jsxPath = WScript.Arguments.Item(0)
Err.Clear
Set app = CreateObject("Photoshop.Application")
If Err.Number <> 0 Then
  WScript.Echo "ok=false"
  WScript.Echo "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.Quit 0
End If
app.Visible = True
Err.Clear
app.DoJavaScriptFile jsxPath
If Err.Number <> 0 Then
  WScript.Echo "ok=false"
  WScript.Echo "error=" & Replace(Err.Description, vbCrLf, " ")
Else
  WScript.Echo "ok=true"
End If
''',
            "utf-8",
        )
    worker_vbs_path.write_text(
        r'''
On Error Resume Next
Dim app, jsxPath
Err.Clear
Set app = CreateObject("Photoshop.Application")
If Err.Number <> 0 Then
  WScript.StdOut.WriteLine "ok=false"
  WScript.StdOut.WriteLine "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.StdOut.WriteLine "__END__"
  WScript.Quit 1
End If
Do Until WScript.StdIn.AtEndOfStream
  jsxPath = WScript.StdIn.ReadLine
  If jsxPath = "__QUIT__" Then Exit Do
  Err.Clear
  app.Visible = True
  app.DoJavaScriptFile jsxPath
  If Err.Number <> 0 Then
    WScript.StdOut.WriteLine "ok=false"
    WScript.StdOut.WriteLine "error=" & Replace(Err.Description, vbCrLf, " ")
  Else
    WScript.StdOut.WriteLine "ok=true"
  End If
  WScript.StdOut.WriteLine "__END__"
Loop
''',
        "utf-8",
    )
    data = run_focus_jsx(worker_vbs_path, vbs_path, jsx_path)
    if str(data.get("ok", "")).lower() == "true":
        PHOTOSHOP_LAST_TARGET_NAMES = target_names
    data["row"] = row_number
    data["side"] = side_name.lower()
    data["mode"] = "com"
    if "uxp_result" in locals() and uxp_result:
        data["uxpFallbackReason"] = uxp_result.get("error", "")
    data["message"] = f"已通过 COM 切到 Photoshop：第 {row_number} 行{'背面' if side_name == 'BACK' else '正面'}"
    return data


def batch_command(args):
    if IS_FROZEN:
        return [sys.executable, "--batch-order-cards", *args]
    return [sys.executable, str(BATCH_SCRIPT), *args]


def run_cache_job(job_id, template_root, refresh, exclude_paths=""):
    try:
        job_update(job_id, message="正在建立图片库缓存")
        entries, stats = batch.build_global_feature_cache(template_root, refresh=refresh, exclude_paths=exclude_paths)
        cleanup = prune_cache_storage()
        stats["storage"] = cleanup.get("after", {})
        stats["cleanup"] = cleanup
        if cleanup.get("deleted"):
            append_log(job_id, f"已整理旧缓存：删除 {cleanup['deleted']} 个文件")
        job_update(job_id, status="done", message=f"缓存完成，共 {len(entries)} 张图片", result=stats)
    except Exception as exc:
        job_update(job_id, status="error", message="缓存失败", error=str(exc))
        append_log(job_id, traceback.format_exc())


def cache_status(template_root, exclude_paths=""):
    if not template_root:
        return {"exists": False, "total": 0, "cacheFile": ""}
    try:
        cache_file = batch.cache_path_for_global(template_root, exclude_paths=exclude_paths)
    except Exception as exc:
        return {"exists": False, "total": 0, "cacheFile": "", "error": str(exc)}
    if not cache_file.exists():
        return {"exists": False, "total": 0, "cacheFile": str(cache_file)}
    try:
        payload = json.loads(cache_file.read_text("utf-8"))
        total = len(payload.get("entries", {}))
        roots = payload.get("roots", [])
        missing_roots = payload.get("missingRoots", [])
        exclude_paths = payload.get("excludePaths", [])
    except Exception:
        total = 0
        roots = []
        missing_roots = []
        exclude_paths = []
    return {
        "exists": True,
        "total": total,
        "cacheFile": str(cache_file),
        "roots": roots,
        "missingRoots": missing_roots,
        "excludePaths": exclude_paths,
        "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cache_file.stat().st_mtime)),
    }


def run_clear_layers_job(job_id):
    try:
        job_update(job_id, message="正在清理 Photoshop 自动图层")
        proc = subprocess.run(
            ["cscript", "//nologo", str(CLEAR_SCRIPT)],
            check=False,
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
        )
        for line in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines():
            append_log(job_id, line.rstrip())
        if proc.returncode != 0:
            job_update(job_id, status="error", message=f"清理图层失败，退出码 {proc.returncode}", error=f"exit {proc.returncode}")
            return
        job_update(job_id, status="done", message="自动图层清理完成", result={"exitCode": proc.returncode})
    except Exception as exc:
        job_update(job_id, status="error", message="清理图层失败", error=str(exc))
        append_log(job_id, traceback.format_exc())


def run_make_job(job_id, config):
    try:
        # A cached page from the original edition can still POST to this server.
        # Never let that stale client reuse its old output directory.
        if config.get("clientEdition") == APP_EDITION:
            output_dir = Path(config.get("outputDir") or (OUTPUTS_DIR / ("ui-run-" + time.strftime("%Y%m%d-%H%M%S"))))
        else:
            output_dir = OUTPUTS_DIR / ("ui-run-" + time.strftime("%Y%m%d-%H%M%S"))
        rows_arg = get_rows_arg(config.get("rows"))
        if not rows_arg:
            rows_arg = ""
        rows_label = rows_arg or f"{config.get('startRow', 2)}-{config.get('endRow', 0)}"
        if rows_arg:
            selected_rows = [int(part.strip()) for part in rows_arg.split(",") if part.strip()]
        else:
            selected_rows = batch.active_rows(
                Path(config["workbook"]),
                int(config.get("startRow", 2)),
                int(config.get("endRow", 0)),
            )
        history_entry = {
            "id": job_id,
            "jobId": job_id,
            "title": config.get("title") or f"任务 {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "outputDir": str(output_dir),
            "workbook": str(config.get("workbook", "")),
            "templateRoot": str(config.get("templateRoot", "")),
            "excludePaths": str(config.get("excludePaths", "")),
            "psdTemplate": str(config.get("psdTemplate", "")),
            "saveNameExt": str(config.get("saveNameExt", "jpg") or "jpg"),
            "rows": rows_label,
            "count": 0,
            "rowAttrs": row_attributes_for_rows(config.get("workbook", ""), selected_rows),
            "status": "running",
            "message": "正在准备作图任务",
        }
        add_history_entry(history_entry)

        batch_args = [
            "--workbook",
            str(config["workbook"]),
            "--template-root",
            str(config["templateRoot"]),
            "--output-dir",
            str(output_dir),
        ]
        if rows_arg:
            batch_args.extend(["--rows", rows_arg])
        else:
            batch_args.extend(["--start-row", str(config.get("startRow", 2)), "--end-row", str(config.get("endRow", 0))])
        if config.get("globalFallback"):
            batch_args.append("--global-fallback")
        # This project copy is specifically the high-accuracy edition. Do not
        # let stale browser state silently downgrade it to the legacy matcher.
        batch_args.append("--high-accuracy-match")
        if config.get("refreshCache"):
            batch_args.append("--refresh-cache")
        if config.get("psdTemplate"):
            batch_args.extend(["--psd-template", str(config["psdTemplate"])])
        if config.get("excludePaths"):
            batch_args.extend(["--exclude-paths", str(config["excludePaths"])])
        weights = config.get("similarityWeights") or {}
        batch_args.extend([
            "--similarity-full",
            str(weights.get("full", 45)),
            "--similarity-border",
            str(weights.get("border", 55)),
            "--similarity-center",
            str(weights.get("center", 0)),
        ])
        cmd = batch_command(batch_args)

        job_update(job_id, message="正在准备作图任务", result={"outputDir": str(output_dir)})
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["Path"] = os.environ.get("Path", "")
        proc = subprocess.Popen(
            cmd,
            cwd=str(WORKSPACE),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        for line in proc.stdout or []:
            clean_line = line.rstrip()
            append_log(job_id, clean_line)
            live_message = batch_message_from_log(clean_line)
            if live_message:
                job_update(job_id, message=live_message)
        code = proc.wait()
        if code != 0:
            job_update(job_id, status="error", message=f"作图失败，退出码 {code}", error=f"exit {code}")
            update_history_entry(
                job_id,
                status="error",
                message=f"作图失败，退出码 {code}",
                error=f"exit {code}",
                updatedAt=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            return
        result = load_results(output_dir)
        result["outputDir"] = str(output_dir)
        history_entry.update({
            "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(result.get("items", [])),
            "status": "done",
            "message": "作图完成",
            "error": None,
        })
        add_history_entry(history_entry)
        result["historyEntry"] = history_entry
        job_update(job_id, status="done", message="作图完成", result=result)
    except Exception as exc:
        job_update(job_id, status="error", message="作图失败", error=str(exc))
        update_history_entry(
            job_id,
            status="error",
            message="作图失败",
            error=str(exc),
            updatedAt=time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        append_log(job_id, traceback.format_exc())


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    def log_message(self, fmt, *args):
        return

    def end_headers(self):
        # index.html and app.js change frequently during local development.
        # Revalidation avoids an old UI talking to a newly started server.
        if not self.path.startswith("/file"):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        super().end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/defaults":
            return json_response(self, {
                "edition": APP_EDITION,
                "workbook": default_workbook(),
                "templateRoot": default_template_root(),
                "excludePaths": "",
                "psdTemplate": default_psd_template(),
                "outputDir": str(OUTPUTS_DIR / ("ui-run-" + time.strftime("%Y%m%d-%H%M%S"))),
                "saveNameExt": "jpg",
                "similarityWeights": {"full": 45, "border": 55, "center": 0},
                "highAccuracyMatch": True,
                "startRow": 2,
                "endRow": 20,
            })
        if parsed.path == "/api/about":
            return json_response(self, {
                "edition": APP_EDITION,
                "workspace": str(WORKSPACE),
                "batchScript": str(BATCH_SCRIPT),
                "highAccuracyMatch": True,
            })
        if parsed.path == "/api/photoshop/status":
            qs = parse_qs(parsed.query)
            psd_template = unquote(qs.get("psdTemplate", [""])[0])
            launch = qs.get("launch", ["0"])[0] == "1"
            return json_response(self, probe_photoshop(psd_template=psd_template, launch=launch))
        if parsed.path.startswith("/api/jobs/"):
            job_id = parsed.path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            return json_response(self, job or {"error": "job not found"}, 200 if job else 404)
        if parsed.path == "/api/results":
            path = parse_qs(parsed.query).get("outputDir", [""])[0]
            if not path:
                return json_response(self, {"error": "missing outputDir"}, 400)
            try:
                return json_response(self, load_results(unquote(path)))
            except Exception as exc:
                return json_response(self, {"error": str(exc)}, 500)
        if parsed.path == "/api/output/status":
            path = parse_qs(parsed.query).get("outputDir", [""])[0]
            if not path:
                return json_response(self, {"error": "missing outputDir"}, 400)
            try:
                return json_response(self, output_dir_status(unquote(path)))
            except Exception as exc:
                return json_response(self, {"error": str(exc)}, 500)
        if parsed.path == "/api/cache/storage":
            return json_response(self, cache_storage_status())
        if parsed.path == "/api/history":
            return json_response(self, {"items": history_with_live_jobs()})
        if parsed.path == "/file":
            path = Path(unquote(parse_qs(parsed.query).get("path", [""])[0]))
            if not path.exists() or not path.is_file():
                self.send_error(404)
                return
            content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            data = read_body(self)
            if parsed.path == "/api/parse":
                rows = parse_rows_from_workbook(data["workbook"], data.get("startRow", 2), data.get("endRow", 0))
                return json_response(self, {"rows": rows, "count": len(rows)})
            if parsed.path == "/api/cache":
                job_id = create_job("cache", "建立图片库缓存")
                thread = threading.Thread(
                    target=run_cache_job,
                    args=(job_id, data["templateRoot"], bool(data.get("refresh")), data.get("excludePaths", "")),
                    daemon=True,
                )
                thread.start()
                return json_response(self, {"jobId": job_id})
            if parsed.path == "/api/cache/status":
                return json_response(self, cache_status(data.get("templateRoot", ""), data.get("excludePaths", "")))
            if parsed.path == "/api/cache/clear":
                mode = str(data.get("mode") or "prune").lower()
                if mode == "all":
                    return json_response(self, clear_cache_storage())
                return json_response(self, prune_cache_storage())
            if parsed.path == "/api/run":
                job_id = create_job("make", "批量作图")
                thread = threading.Thread(target=run_make_job, args=(job_id, data), daemon=True)
                thread.start()
                return json_response(self, {"jobId": job_id})
            if parsed.path == "/api/history/delete":
                deleted = delete_history_entry(data.get("id", ""), bool(data.get("deleteFiles")))
                return json_response(self, {"deleted": deleted, "items": history_with_live_jobs()})
            if parsed.path == "/api/history/delete-batch":
                deleted = delete_history_entries(data.get("ids", []), bool(data.get("deleteFiles")))
                return json_response(self, {"deleted": deleted, "items": history_with_live_jobs()})
            if parsed.path == "/api/output/clear":
                return json_response(self, clear_output_dir(data.get("outputDir", "")))
            if parsed.path == "/api/photoshop/status":
                return json_response(self, probe_photoshop(
                    psd_template=data.get("psdTemplate", ""),
                    launch=bool(data.get("launch")),
                ))
            if parsed.path == "/api/photoshop/clear-layers":
                job_id = create_job("clear-layers", "清理 Photoshop 自动图层")
                thread = threading.Thread(target=run_clear_layers_job, args=(job_id,), daemon=True)
                thread.start()
                return json_response(self, {"jobId": job_id})
            if parsed.path == "/api/photoshop/focus":
                return json_response(self, focus_photoshop_row(
                    psd_template=data.get("psdTemplate", ""),
                    row=data.get("row", 0),
                    side=data.get("side", "front"),
                ))
        except Exception as exc:
            return json_response(self, {"error": str(exc), "trace": traceback.format_exc()}, 500)
        return json_response(self, {"error": "not found"}, 404)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--batch-order-cards":
        sys.argv = ["batch_order_cards.py", *sys.argv[2:]]
        batch.main()
        return
    port = int(os.environ.get("CARD_MAKER_UI_PORT", "8765"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Card Maker UI: http://127.0.0.1:{port}")
    if os.environ.get("CARD_MAKER_OPEN_BROWSER", "1") == "1":
        threading.Timer(0.7, lambda: webbrowser.open(f"http://127.0.0.1:{port}/")).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
