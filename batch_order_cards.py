#!/usr/bin/env python3
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

SKILL_SCRIPT_DIR = Path.home() / ".codex" / "skills" / "order-card-template-match" / "scripts"
sys.path.insert(0, str(SKILL_SCRIPT_DIR))
import match_order_card_template as matcher  # noqa: E402


WORKSPACE = Path(__file__).resolve().parent
DEFAULT_OUTPUT = WORKSPACE / "outputs" / "batch-order-cards"
DEFAULT_TEMPLATE_ROOT = os.environ.get("CARD_MAKER_TEMPLATE_ROOT", "")
ORDER_DIR_IMAGE_CACHE = {}
DEFAULT_MATCH_WORKERS = 3
DEFAULT_PHOTOSHOP_BATCH_SIZE = 3
DEFAULT_HIGH_ACCURACY_SHORTLIST = 24
DEFAULT_PAIR_TOLERANCE = 0.008
DEFAULT_SIMILARITY_WEIGHTS = {
    "full": 45.0,
    "border": 55.0,
    "center": 0.0,
}


def configured_order_roots():
    raw = os.environ.get("CARD_MAKER_ORDER_ROOTS") or os.environ.get("CARD_MAKER_ORDER_ROOT") or ""
    parts = re.split(r"[;\n]+", raw)
    return [Path(part.strip()) for part in parts if part.strip()]


def find_workbook(order_id):
    if not order_id:
        raise FileNotFoundError("Set --workbook or --order-id with CARD_MAKER_ORDER_ROOTS")
    roots = configured_order_roots()
    if not roots:
        raise FileNotFoundError("Set --workbook or CARD_MAKER_ORDER_ROOTS")
    matches = []
    for order_root in roots:
        if not order_root.exists():
            continue
        for root, _, files in os.walk(order_root):
            if order_id not in root:
                continue
            for filename in files:
                if filename.lower().endswith(".xlsx") and not filename.startswith("~$"):
                    matches.append(Path(root) / filename)
    if not matches:
        raise FileNotFoundError(f"No workbook found for order id {order_id}")
    return sorted(matches, key=lambda p: len(p.name))[0]


def row_values(zip_file, sheet_path, row_number):
    shared = matcher.parse_shared_strings(zip_file)
    sheet_root = matcher.xml_root(zip_file, sheet_path)
    for row in sheet_root.findall(".//{*}sheetData/{*}row"):
        if int(row.attrib.get("r", "0")) != row_number:
            continue
        values = {}
        for cell in row.findall("{*}c"):
            col = matcher.col_to_index(cell.attrib.get("r", ""))
            values[col] = matcher.cell_text(cell, shared)
        return values
    return {}


def iter_sheet_rows(zip_file, sheet_path):
    sheet_root = matcher.xml_root(zip_file, sheet_path)
    for row in sheet_root.findall(".//{*}sheetData/{*}row"):
        row_number = int(row.attrib.get("r", "0"))
        if row_number > 1:
            yield row_number


def block(values, n):
    start = 13 + (n - 1) * 6
    return {
        "slot": n,
        "content": values.get(start, ""),
        "font": values.get(start + 1, ""),
        "color": values.get(start + 2, ""),
        "icon": values.get(start + 3, ""),
        "remark": values.get(start + 4, ""),
        "rgb": parse_rgb(values.get(start + 2, "")),
    }


def apply_text_style_inheritance(blocks):
    blocks = [dict(item) for item in blocks]
    for start, end in ((0, 2), (2, 4)):
        previous = {}
        previous_sources = {}
        for item in blocks[start:end]:
            slot = item.get("slot", "")
            for field in ("font", "icon", "remark"):
                source_key = f"{field}Source"
                inherited_key = f"{field}Inherited"
                if str(item.get(field, "")).strip():
                    previous[field] = item.get(field, "")
                    previous_sources[field] = slot
                    item[source_key] = slot
                    item[inherited_key] = False
                elif str(previous.get(field, "")).strip():
                    item[field] = previous[field]
                    item[source_key] = previous_sources.get(field, "")
                    item[inherited_key] = True
                else:
                    item[source_key] = ""
                    item[inherited_key] = False

            color_text = str(item.get("color", "")).strip()
            if color_text and item.get("rgb"):
                previous["color"] = item.get("color", "")
                previous["rgb"] = list(item.get("rgb") or [])
                previous_sources["color"] = slot
                item["colorSource"] = slot
                item["colorInherited"] = False
            elif not color_text and previous.get("rgb"):
                item["color"] = previous.get("color", "")
                item["rgb"] = list(previous.get("rgb") or [])
                item["colorSource"] = previous_sources.get("color", "")
                item["colorInherited"] = True
            else:
                item["colorSource"] = slot if color_text else ""
                item["colorInherited"] = False

    for item in blocks:
        if not item.get("rgb"):
            item["rgb"] = [0, 0, 0]
            item["colorDefaulted"] = True
        else:
            item["colorDefaulted"] = False
    return blocks


def normalized_header(value):
    return re.sub(r"\s+", "", str(value or "")).strip()


def header_map(zf, sheet_path):
    headers = row_values(zf, sheet_path, 1)
    result = {}
    for col, name in headers.items():
        key = normalized_header(name)
        if key and key not in result:
            result[key] = col
    return result


def col_for(headers, name, fallback=None):
    return headers.get(normalized_header(name), fallback)


def value_for_header(values, headers, name, fallback_col=None):
    key = normalized_header(name)
    if key in headers:
        return values.get(headers[key], "")
    return values.get(fallback_col, "") if fallback_col else ""


def block_from_headers(values, headers, n):
    structured = any(
        normalized_header(f"{field}{n}") in headers
        for field in ("内容", "字体", "颜色")
    )
    fallback = (lambda col: None if structured else col)
    color_text = value_for_header(values, headers, f"颜色{n}", fallback(15 + (n - 1) * 6))
    return {
        "slot": n,
        "content": value_for_header(values, headers, f"内容{n}", fallback(13 + (n - 1) * 6)),
        "font": value_for_header(values, headers, f"字体{n}", fallback(14 + (n - 1) * 6)),
        "color": color_text,
        "icon": value_for_header(values, headers, f"图标{n}", fallback(16 + (n - 1) * 6)),
        "remark": value_for_header(values, headers, f"备注{n}", fallback(17 + (n - 1) * 6)),
        "rgb": parse_rgb(color_text),
    }


def row_meta_from_headers(values, headers):
    return {
        "salesperson": value_for_header(values, headers, "\u4e1a\u52a1\u5458", 1),
        "product": value_for_header(values, headers, "\u54c1\u540d", 2),
        "spec": value_for_header(values, headers, "\u89c4\u683c", 3),
        "color": value_for_header(values, headers, "\u989c\u8272", 4),
        "orderNo": value_for_header(values, headers, "\u8ba2\u5355\u5e8f\u53f7", 7),
        "orderId": value_for_header(values, headers, "\u8ba2\u5355\u7f16\u53f7", 8),
        "quantity": value_for_header(values, headers, "\u6570\u91cf", 9),
        "previewCol": col_for(headers, "\u9884\u89c8\u56fe\u72471", 12),
    }


def parse_rgb(value):
    match = re.search(r"#([0-9a-fA-F]{6})", str(value or ""))
    if match:
        raw = match.group(1)
        return [int(raw[i : i + 2], 16) for i in (0, 2, 4)]
    numbers = [int(part) for part in re.findall(r"(?<!\d)(?:25[0-5]|2[0-4]\d|1?\d?\d)(?!\d)", str(value or ""))]
    if len(numbers) >= 3:
        return numbers[:3]
    lowered = str(value or "").lower()
    known = {
        "white": [255, 255, 255],
        "black": [0, 0, 0],
        "schwarz": [0, 0, 0],
        "nero": [0, 0, 0],
        "red": [221, 0, 0],
        "blue": [19, 0, 225],
        "pink": [255, 102, 196],
        "green": [0, 145, 62],
        "yellow": [255, 214, 0],
        "orange": [245, 130, 32],
        "purple": [126, 87, 194],
        "gray": [128, 128, 128],
        "grey": [128, 128, 128],
        "silver": [192, 192, 192],
        "gold": [212, 175, 55],
        "\u767d": [255, 255, 255],
        "\u9ed1": [0, 0, 0],
        "\u7ea2": [221, 0, 0],
        "\u84dd": [19, 0, 225],
        "\u7c89": [255, 102, 196],
        "\u7eff": [0, 145, 62],
        "\u9ec4": [255, 214, 0],
        "\u6a59": [245, 130, 32],
        "\u7d2b": [126, 87, 194],
        "\u7070": [128, 128, 128],
        "\u94f6": [192, 192, 192],
        "\u91d1": [212, 175, 55],
    }
    for key, rgb in known.items():
        if key in lowered:
            return rgb
    return None


def has_text(blocks):
    return any(str(item.get("content", "")).strip() for item in blocks)


def is_generic_template(value):
    text = str(value or "")
    return "\u901a\u7528" in text or "\u6a21\u677f" in text


def is_order_output_path(path):
    text = str(path)
    return "1\u51fa\u5355" in text or "\u51fa\u5355" in text


def split_template_roots(value):
    if isinstance(value, (list, tuple)):
        raw_parts = [str(part) for part in value]
    else:
        raw_parts = re.split(r"[\r\n;\uff1b]+", str(value or ""))
    roots = []
    seen = set()
    for part in raw_parts:
        text = str(part or "").strip().strip('"').strip("'")
        if not text:
            continue
        key = text.rstrip("\\/").lower()
        if key in seen:
            continue
        seen.add(key)
        roots.append(Path(text))
    return roots


def resolve_template_roots(value):
    resolved = []
    for root in split_template_roots(value):
        candidates = [root]
        if root.name:
            candidates.append(root.with_name(root.name + "\u603b"))
        for candidate in candidates:
            if candidate.exists():
                resolved.append(candidate)
                break
    return resolved


def template_root_report(value):
    requested = [str(root) for root in split_template_roots(value)]
    resolved = [str(root) for root in resolve_template_roots(value)]
    resolved_keys = {str(Path(path).resolve()).lower() for path in resolved}
    missing = []
    for root in split_template_roots(value):
        candidates = [root]
        if root.name:
            candidates.append(root.with_name(root.name + "\u603b"))
        if not any(str(path.resolve()).lower() in resolved_keys for path in candidates if path.exists()):
            missing.append(str(root))
    return {"requested": requested, "resolved": resolved, "missing": missing}


def require_template_roots(value):
    roots = resolve_template_roots(value)
    if not roots:
        raise FileNotFoundError(f"Template root not found: {value}")
    return roots


def exclusion_rules(value):
    rules = []
    for raw_path in split_template_roots(value):
        raw = str(raw_path).strip()
        if not raw:
            continue
        if raw_path.exists():
            rules.append({"raw": raw, "path": str(raw_path.resolve()).lower(), "text": ""})
        else:
            rules.append({"raw": raw, "path": "", "text": raw.replace("/", "\\").lower()})
    return rules


def is_excluded_path(path, exclude_paths=""):
    rules = exclusion_rules(exclude_paths)
    if not rules:
        return False
    candidate = Path(path)
    candidate_text = str(candidate).replace("/", "\\").lower()
    try:
        resolved = str(candidate.resolve()).lower()
    except Exception:
        resolved = candidate_text
    for rule in rules:
        if rule.get("path"):
            if resolved == rule["path"] or resolved.startswith(rule["path"].rstrip("\\/") + os.sep.lower()):
                return True
        elif rule.get("text") and rule["text"] in candidate_text:
            return True
    return False


def similarity_score(distance):
    try:
        value = float(distance)
    except (TypeError, ValueError):
        return None
    return int(round(max(0.0, min(1.0, 1.0 - value)) * 1000))


def cache_path_for_global(root, exclude_paths=""):
    cache_root = Path.home() / ".codex" / "cache" / "order-card-template-match"
    cache_root.mkdir(parents=True, exist_ok=True)
    roots = require_template_roots(root)
    excludes = [rule["raw"] for rule in exclusion_rules(exclude_paths)]
    key = "\n".join(str(path.resolve()) for path in roots) + "\n--exclude--\n" + "\n".join(excludes)
    digest = hashlib.sha1(key.encode("utf-8", "ignore")).hexdigest()[:16]
    return cache_root / f"global-{digest}.json"


def build_global_feature_cache(template_root, refresh=False, exclude_paths=""):
    roots = require_template_roots(template_root)
    root_report = template_root_report(template_root)
    exclude_report = [rule["raw"] for rule in exclusion_rules(exclude_paths)]
    cache_file = cache_path_for_global(template_root, exclude_paths=exclude_paths)
    old_entries = {}
    if cache_file.exists() and not refresh:
        try:
            old_entries = json.loads(cache_file.read_text("utf-8")).get("entries", {})
        except Exception:
            old_entries = {}

    image_paths = []
    skipped_excluded = 0
    for root in roots:
        for p in root.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                continue
            if is_excluded_path(p, exclude_paths):
                skipped_excluded += 1
                continue
            image_paths.append(p)
    reused = 0
    computed = 0
    start = time.time()
    entries = {}
    for path in image_paths:
        key = str(path)
        try:
            stat = path.stat()
        except Exception:
            continue
        old = old_entries.get(key)
        if old and old.get("mtime_ns") == stat.st_mtime_ns and old.get("size") == stat.st_size:
            entries[key] = old
            reused += 1
            continue
        try:
            img = matcher.open_rgb(path)
            try:
                width, height = img.size
                if width < 500 or height < 300:
                    continue
                vector = matcher.image_vector_from_image(img)
            finally:
                img.close()
            entries[key] = {
                "path": key,
                "name": path.name,
                "folder": path.parent.name,
                "mtime_ns": stat.st_mtime_ns,
                "size": stat.st_size,
                "width": width,
                "height": height,
                "isOrderOutput": is_order_output_path(path),
                "vector": vector,
            }
            computed += 1
        except Exception:
            continue

    cache_file.write_text(json.dumps({
        "root": "\n".join(str(root) for root in roots),
        "roots": [str(root) for root in roots],
        "requestedRoots": root_report["requested"],
        "missingRoots": root_report["missing"],
        "excludePaths": exclude_report,
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "entries": entries,
    }, ensure_ascii=False), "utf-8")
    return list(entries.values()), {
        "cacheFile": str(cache_file),
        "total": len(entries),
        "reused": reused,
        "computed": computed,
        "seconds": round(time.time() - start, 3),
        "roots": [str(root) for root in roots],
        "requestedRoots": root_report["requested"],
        "missingRoots": root_report["missing"],
        "excludePaths": exclude_report,
        "scannedFiles": len(image_paths),
        "skippedExcluded": skipped_excluded,
    }


def find_best_folder_across_roots(template_roots, color_value):
    best = None
    all_candidates = []
    errors = []
    for root in require_template_roots(template_roots):
        try:
            folder, top = matcher.find_best_folder(root, color_value)
            folder["root"] = str(root)
            for item in top:
                item["root"] = str(root)
            all_candidates.extend(top)
            if best is None or folder.get("score", 0) > best.get("score", 0):
                best = folder
        except Exception as exc:
            errors.append(f"{root}: {exc}")
    all_candidates.sort(key=lambda item: item.get("score", 0), reverse=True)
    if not best:
        raise RuntimeError(f"No matching folder found for color {color_value}: {'; '.join(errors)}")
    return best, all_candidates[:12]


def image_entry_from_path(path):
    path = Path(path)
    width = height = 0
    try:
        with Image.open(path) as img:
            width, height = img.size
    except Exception:
        pass
    return {
        "path": str(path),
        "name": path.name,
        "folder": path.parent.name,
        "width": width,
        "height": height,
        "isOrderOutput": is_order_output_path(path),
    }


def exact_order_output_candidates_from_roots(template_roots, order_no, order_id, exclude_paths=""):
    needles = [str(order_no or "").strip(), str(order_id or "").strip()]
    needles = [needle for needle in needles if needle]
    if not needles:
        return []
    found = []
    for root in require_template_roots(template_roots):
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                continue
            if is_excluded_path(path, exclude_paths):
                continue
            path_text = str(path)
            if any(needle in path_text for needle in needles):
                found.append(image_entry_from_path(path))
    found.sort(key=lambda item: (not item.get("isOrderOutput"), item["path"]))
    return found


def order_dir_image_entries(directory, exclude_paths=""):
    root = Path(directory) if directory else None
    if not root or not root.exists() or not root.is_dir():
        return []
    cache_key = (str(root.resolve()).lower(), str(exclude_paths or ""))
    if cache_key in ORDER_DIR_IMAGE_CACHE:
        return ORDER_DIR_IMAGE_CACHE[cache_key]
    entries = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
            continue
        if is_excluded_path(path, exclude_paths):
            continue
        entry = image_entry_from_path(path)
        entry["source"] = "workbook-dir"
        entry["stem"] = path.stem
        entries.append(entry)
    entries.sort(key=lambda item: item["path"])
    ORDER_DIR_IMAGE_CACHE[cache_key] = entries
    return entries


def exact_order_output_candidates_from_directory(directory, order_no, order_id, exclude_paths=""):
    needles = [str(order_no or "").strip(), str(order_id or "").strip()]
    if not all(needles):
        return []
    return [
        entry
        for entry in order_dir_image_entries(directory, exclude_paths)
        if all(needle in entry.get("stem", "") for needle in needles)
    ]


def merge_exact_candidates(*groups):
    merged = []
    seen = set()
    for group in groups:
        for item in group or []:
            key = str(Path(item["path"]).resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged


def order_dir_matches_by_side(candidates):
    matches = {"front": None, "back": None}
    for candidate in sorted(candidates or [], key=lambda item: item["path"]):
        side = exact_side_hint(candidate["path"])
        if side in matches and matches[side] is None:
            matches[side] = candidate
    return matches


def assign_order_candidates_by_content(candidates, crops, side_hint_penalty=0.008):
    candidates = list(candidates or [])
    if not candidates or not crops:
        return order_dir_matches_by_side(candidates), {
            "method": "suffix-only",
            "contentOverride": False,
            "scored": [],
        }

    scored = []
    for candidate in candidates:
        front_score, back_score = scores_for_candidate(candidate["path"], crops)
        enriched = {
            **candidate,
            "frontScore": front_score,
            "backScore": back_score,
            "sideHint": exact_side_hint(candidate["path"]),
        }
        raw_side = "front" if front_score <= back_score else "back"
        if not enriched["sideHint"] or raw_side != enriched["sideHint"]:
            placements = {
                side: estimate_order_overlay(candidate["path"], crops[side]["path"])
                for side in ("front", "back")
            }
            accepted = [
                (float(value.get("score", 1.0)), side)
                for side, value in placements.items()
                if value.get("accepted")
            ]
            accepted.sort()
            if accepted:
                best_local_score, best_local_side = accepted[0]
                other_local_score = accepted[1][0] if len(accepted) > 1 else 1.0
                if best_local_score <= 0.12 and other_local_score - best_local_score >= 0.06:
                    enriched["localizedSide"] = best_local_side
            enriched["placements"] = placements
        scored.append(enriched)

    def side_cost(candidate, side):
        cost = float(candidate[f"{side}Score"])
        localized_side = candidate.get("localizedSide", "")
        if localized_side:
            local_score = float(candidate["placements"][localized_side].get("score", cost))
            return local_score if side == localized_side else local_score + 0.30
        hint = candidate.get("sideHint", "")
        if hint and hint != side:
            cost += side_hint_penalty
        return cost

    matches = {"front": None, "back": None}
    if len(scored) == 1:
        candidate = scored[0]
        side = min(("front", "back"), key=lambda value: (side_cost(candidate, value), value))
        matches[side] = candidate
    else:
        best = None
        for front_candidate in scored:
            for back_candidate in scored:
                if front_candidate["path"] == back_candidate["path"]:
                    continue
                cost = side_cost(front_candidate, "front") + side_cost(back_candidate, "back")
                option = (cost, front_candidate["path"], back_candidate["path"], front_candidate, back_candidate)
                if best is None or option[:3] < best[:3]:
                    best = option
        if best:
            matches["front"], matches["back"] = best[3], best[4]

    suffix_matches = order_dir_matches_by_side(candidates)
    content_override = any(
        matches.get(side)
        and suffix_matches.get(side)
        and matches[side]["path"] != suffix_matches[side]["path"]
        for side in ("front", "back")
    )
    return matches, {
        "method": "content-with-suffix-hint",
        "contentOverride": content_override,
        "sideHintPenalty": side_hint_penalty,
        "selected": {
            side: (matches[side]["path"] if matches.get(side) else "")
            for side in ("front", "back")
        },
        "scored": [
            {
                "path": item["path"],
                "sideHint": item["sideHint"],
                "frontScore": item["frontScore"],
                "backScore": item["backScore"],
                "localizedSide": item.get("localizedSide", ""),
                "placements": item.get("placements", {}),
            }
            for item in scored
        ],
    }


def image_has_transparency(image):
    if image.mode in ("RGBA", "LA"):
        alpha = image.getchannel("A")
        return alpha.getextrema()[0] < 255
    return "transparency" in image.info


def open_oriented(path, mode="RGB"):
    source = Image.open(path)
    oriented = None
    try:
        oriented = ImageOps.exif_transpose(source)
        return oriented.convert(mode)
    finally:
        if oriented is not None and oriented is not source:
            oriented.close()
        source.close()


def visible_image_bbox(image):
    if image_has_transparency(image):
        return image.getchannel("A").getbbox() or image.getbbox()
    return image.getbbox()


def masked_difference_score(region, candidate, mask):
    diff = ImageChops.difference(region, candidate).convert("L")
    weighted = Image.new("L", diff.size, 0)
    weighted.paste(diff, (0, 0), mask)
    hist = weighted.histogram()
    total = sum(value * count for value, count in enumerate(hist))
    mask_total = sum(value * count for value, count in enumerate(mask.histogram())) / 255
    if mask_total <= 0:
        return float("inf")
    return total / (mask_total * 255)


def estimate_order_overlay(order_image_path, preview_crop_path):
    preview = None
    source = None
    try:
        preview = matcher.open_rgb(preview_crop_path)
        source = open_oriented(order_image_path, "RGBA")
        bbox = visible_image_bbox(source)
        if not bbox:
            return {"accepted": False, "reason": "empty-source", "rect": None, "area": 0.0}
        visible = source.crop(bbox)
        alpha = visible.getchannel("A")
        rgb = Image.new("RGB", visible.size, (255, 255, 255))
        rgb.paste(visible.convert("RGB"), (0, 0), alpha)
        p_w, p_h = preview.size

        source_aspect = visible.width / max(1, visible.height)
        preview_aspect = p_w / max(1, p_h)
        aspect_ratio = source_aspect / max(0.001, preview_aspect)
        transparent = image_has_transparency(source)
        if not transparent and 0.82 <= aspect_ratio <= 1.22:
            full_rgb = rgb.resize((p_w, p_h), Image.Resampling.LANCZOS)
            full_alpha = alpha.resize((p_w, p_h), Image.Resampling.LANCZOS)
            full_score = masked_difference_score(preview, full_rgb, full_alpha)
            full_rgb.close()
            full_alpha.close()
            if full_score <= 0.20:
                return {
                    "accepted": True,
                    "reason": "full-card",
                    "rect": [0.0, 0.0, 1.0, 1.0],
                    "score": round(full_score, 6),
                    "area": 1.0,
                    "fullCoverage": True,
                }

        best = None
        step = max(4, min(p_w, p_h) // 24)
        min_ratio = 0.16 if transparent else 0.32
        min_h = max(18, int(p_h * min_ratio))
        max_h = max(min_h + 1, int(p_h * 2.25))
        for target_h in range(min_h, max_h + 1, max(4, p_h // 20)):
            target_w = max(1, int(round(visible.width * target_h / max(1, visible.height))))
            resized_rgb = rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
            resized_alpha = alpha.resize((target_w, target_h), Image.Resampling.LANCZOS)
            x_start, x_end = min(0, p_w - target_w), max(0, p_w - target_w)
            y_start, y_end = min(0, p_h - target_h), max(0, p_h - target_h)
            for y in range(y_start, y_end + 1, step):
                for x in range(x_start, x_end + 1, step):
                    left, top = max(0, x), max(0, y)
                    right, bottom = min(p_w, x + target_w), min(p_h, y + target_h)
                    if right <= left or bottom <= top:
                        continue
                    coverage = ((right - left) * (bottom - top)) / max(1, p_w * p_h)
                    if coverage < 0.05:
                        continue
                    region = preview.crop((left, top, right, bottom))
                    source_box = (left - x, top - y, right - x, bottom - y)
                    candidate_region = resized_rgb.crop(source_box)
                    alpha_region = resized_alpha.crop(source_box)
                    raw_score = masked_difference_score(region, candidate_region, alpha_region)
                    size_penalty = (0.012 if transparent else 0.08) * (1.0 - coverage)
                    score = raw_score + size_penalty
                    if best is None or score < best[0]:
                        best = (score, raw_score, x, y, target_w, target_h, coverage)
                    region.close()
                    candidate_region.close()
                    alpha_region.close()
            resized_rgb.close()
            resized_alpha.close()
        if not best:
            return {"accepted": False, "reason": "no-fit", "rect": None, "area": 0.0}
        _, raw_score, x, y, w, h, area = best
        accepted = raw_score <= 0.30 and (transparent or area >= 0.08)
        rect = [x / p_w, y / p_h, (x + w) / p_w, (y + h) / p_h] if accepted else None
        return {
            "accepted": accepted,
            "reason": "localized" if accepted else "low-confidence",
            "rect": rect,
            "score": round(raw_score, 6),
            "area": round(area, 6),
            "fullCoverage": bool(area >= 0.72),
        }
    except Exception as exc:
        return {"accepted": False, "reason": f"error: {exc}", "rect": None, "area": 0.0}
    finally:
        if preview is not None:
            try:
                preview.close()
            except Exception:
                pass
        if source is not None:
            try:
                source.close()
            except Exception:
                pass


def estimate_order_overlay_rect(order_image_path, preview_crop_path):
    result = estimate_order_overlay(order_image_path, preview_crop_path)
    return result.get("rect") if result.get("accepted") else None


def usable_overlay_rect(rect, max_area=0.88):
    if not rect or len(rect) != 4:
        return None
    left, top, right, bottom = [max(0.0, min(1.0, float(value))) for value in rect]
    if right <= left or bottom <= top:
        return None
    if (right - left) * (bottom - top) >= max_area:
        return None
    return [left, top, right, bottom]


def normalized_rect_mask(size, excluded_rects, padding=0.015):
    width, height = size
    mask = Image.new("L", size, 255)
    draw = ImageDraw.Draw(mask)
    for rect in excluded_rects or []:
        rect = usable_overlay_rect(rect)
        if not rect:
            continue
        left, top, right, bottom = rect
        left = max(0.0, left - padding)
        top = max(0.0, top - padding)
        right = min(1.0, right + padding)
        bottom = min(1.0, bottom + padding)
        draw.rectangle(
            (
                int(left * width),
                int(top * height),
                max(0, int(right * width) - 1),
                max(0, int(bottom * height) - 1),
            ),
            fill=0,
        )
    return mask


def masked_refine_distance(preview_path, candidate_path, excluded_rects=None, size=(160, 100)):
    preview_source = matcher.open_rgb(preview_path)
    candidate_source = matcher.open_rgb(candidate_path)
    preview = None
    candidate = None
    try:
        preview = preview_source.resize(size, Image.Resampling.LANCZOS)
        candidate = candidate_source.resize(size, Image.Resampling.LANCZOS)
        mask = normalized_rect_mask(size, excluded_rects or [])
        effective_ratio = sum(mask.histogram()[1:]) / max(1, size[0] * size[1])
        if effective_ratio < 0.12:
            return None, round(effective_ratio, 4)

        # A light blur suppresses small text while retaining template artwork and layout.
        preview_blur = preview.filter(ImageFilter.GaussianBlur(radius=1.35))
        candidate_blur = candidate.filter(ImageFilter.GaussianBlur(radius=1.35))
        color_score = masked_difference_score(preview_blur, candidate_blur, mask)
        preview_edges = preview_blur.filter(ImageFilter.FIND_EDGES)
        candidate_edges = candidate_blur.filter(ImageFilter.FIND_EDGES)
        edge_score = masked_difference_score(preview_edges, candidate_edges, mask)
        return round(color_score * 0.78 + edge_score * 0.22, 6), round(effective_ratio, 4)
    finally:
        preview_source.close()
        candidate_source.close()
        if preview is not None:
            preview.close()
        if candidate is not None:
            candidate.close()


def order_overlay_masks(workbook_dir, order_no, order_id, crops, exclude_paths=""):
    candidates = exact_order_output_candidates_from_directory(
        workbook_dir,
        order_no,
        order_id,
        exclude_paths=exclude_paths,
    )
    matches, assignment_report = assign_order_candidates_by_content(candidates, crops)
    masks = {"front": [], "back": []}
    report = {
        "candidateCount": len(candidates),
        "assignment": assignment_report,
        "front": None,
        "back": None,
    }
    for side, candidate in matches.items():
        if not candidate or side not in crops:
            continue
        placement = estimate_order_overlay(candidate["path"], crops[side]["path"])
        rect = usable_overlay_rect(placement.get("rect"))
        report[side] = {"path": candidate["path"], **placement, "maskRect": rect, "used": bool(rect)}
        if rect:
            masks[side].append(rect)
    return masks, report


def refine_ranked_candidates(ranked, crops, masks, shortlist=DEFAULT_HIGH_ACCURACY_SHORTLIST):
    front_top = sorted(ranked, key=lambda item: (item["frontScore"], item["path"]))[:shortlist]
    back_top = sorted(ranked, key=lambda item: (item["backScore"], item["path"]))[:shortlist]
    selected_paths = {item["path"] for item in front_top + back_top}
    refined = []
    for original in ranked:
        if original["path"] not in selected_paths:
            continue
        item = dict(original)
        for side in ("front", "back"):
            score_key = f"{side}Score"
            base_score = float(item[score_key])
            refine_score, effective_ratio = masked_refine_distance(
                crops[side]["path"],
                item["path"],
                masks.get(side, []),
            )
            item[f"{side}BaseScore"] = round(base_score, 6)
            item[f"{side}RefineScore"] = refine_score
            item[f"{side}EffectiveRatio"] = effective_ratio
            if refine_score is not None:
                refine_weight = 0.75 if masks.get(side) else 0.45
                item[score_key] = round(base_score * (1.0 - refine_weight) + refine_score * refine_weight, 6)
        item["score"] = min(item["frontScore"], item["backScore"])
        item["side"] = "front" if item["frontScore"] <= item["backScore"] else "back"
        refined.append(item)
    refined.sort(key=lambda item: (item["score"], item["path"]))
    return refined


def preview_edge_color(preview_crop_path):
    image = matcher.open_rgb(preview_crop_path)
    try:
        width, height = image.size
        edge_x = max(1, int(width * 0.04))
        edge_y = max(1, int(height * 0.04))
        strips = (
            image.crop((0, 0, width, edge_y)),
            image.crop((0, height - edge_y, width, height)),
            image.crop((0, edge_y, edge_x, height - edge_y)),
            image.crop((width - edge_x, edge_y, width, height - edge_y)),
        )
        totals = [0.0, 0.0, 0.0]
        pixel_count = 0
        for strip in strips:
            count = strip.width * strip.height
            mean = ImageStat.Stat(strip).mean[:3]
            for channel in range(3):
                totals[channel] += mean[channel] * count
            pixel_count += count
        for strip in strips:
            strip.close()
        return tuple(
            max(0, min(255, int(round(value / max(1, pixel_count)))))
            for value in totals
        )
    finally:
        image.close()


def apply_neutral_backing_for_full_order_images(best_by_side, crops, row_dir, high_accuracy_report):
    overlay = (high_accuracy_report or {}).get("orderOverlay", {})
    for side, best in best_by_side.items():
        placement = overlay.get(side) or {}
        if not placement.get("accepted") or not placement.get("fullCoverage"):
            continue
        color = preview_edge_color(crops[side]["path"])
        target = Path(best["copyPath"])
        background = Image.new("RGB", (320, 200), color)
        background.save(target, "PNG")
        background.close()
        best["libraryPath"] = best.get("path", "")
        best["neutralBacking"] = True
        best["neutralBackingColor"] = list(color)


def fallback_order_overlay_rect(order_image_path):
    try:
        img = Image.open(order_image_path)
        transparent = image_has_transparency(img)
        img.close()
    except Exception:
        transparent = False
    if transparent:
        return [0.04, 0.10, 0.42, 0.88]
    return [0.0, 0.0, 1.0, 1.0]


def attach_order_dir_matches(item, row_dir, candidates, crops=None):
    matches, assignment_report = assign_order_candidates_by_content(candidates, crops)
    item["orderImageAssignment"] = assignment_report
    attached = {}
    for side, candidate in matches.items():
        if not candidate:
            continue
        source_path = Path(candidate["path"])
        target_suffix = ".png" if source_path.suffix.lower() == ".png" else source_path.suffix.lower()
        target = row_dir / f"order-match-{side}{target_suffix}"
        shutil.copy2(source_path, target)
        payload = {
            **candidate,
            "copyPath": str(target),
            "source": "workbook-dir",
            "sideHint": side,
        }
        placement = None
        rect = None
        if crops and side in crops:
            placement = estimate_order_overlay(source_path, crops[side]["path"])
            rect = placement.get("rect") if placement.get("accepted") else None
        if not rect:
            rect = fallback_order_overlay_rect(source_path)
        payload["rect"] = rect
        payload["placement"] = placement or {"accepted": False, "reason": "no-crops"}
        item[f"order{side.title()}"] = payload
        item[f"order{side.title()}Image"] = str(target.as_posix())
        item[f"order{side.title()}Rect"] = rect
        attached[side] = payload
    return attached


def scores_for_candidate(path, crops):
    img = open_oriented(path, "RGB")
    try:
        vector = matcher.image_vector_from_image(img)
    finally:
        img.close()
    front_score = matcher.dist(crops["front"]["vector"], vector)
    back_score = matcher.dist(crops["back"]["vector"], vector)
    return round(front_score, 6), round(back_score, 6)


def longest_dark_segment(img, y, x0, x1, threshold=80):
    pixels = img.load()
    best = None
    start = None
    for x in range(x0, x1):
        r, g, b = pixels[x, y]
        dark = r + g + b < threshold
        if dark and start is None:
            start = x
        if (not dark or x == x1 - 1) and start is not None:
            end = x if dark and x == x1 - 1 else x - 1
            if best is None or end - start > best[1] - best[0]:
                best = (start, end)
            start = None
    return best


def card_rect_from_half(img, y0, y1):
    width, _ = img.size
    pixels = img.load()
    row_threshold = max(80, int(width * 0.45))
    rows = []
    for y in range(y0, y1):
        count = 0
        for x in range(width):
            r, g, b = pixels[x, y]
            if r + g + b < 100:
                count += 1
        if count >= row_threshold:
            rows.append(y)
    if len(rows) < 2:
        return None
    top = rows[0]
    bottom = rows[-1]
    if bottom - top < 60:
        return None
    top_seg = longest_dark_segment(img, top, 0, width)
    bottom_seg = longest_dark_segment(img, bottom, 0, width)
    if not top_seg or not bottom_seg:
        return None
    left = min(top_seg[0], bottom_seg[0])
    right = max(top_seg[1], bottom_seg[1])
    if right - left < 120:
        return None
    return (max(0, left + 1), max(0, top + 1), min(width, right), min(img.size[1], bottom))


def card_rect_is_plausible(rect, image_size, half_bounds):
    if not rect:
        return False, "missing"
    image_width, _ = image_size
    y0, y1 = half_bounds
    left, top, right, bottom = rect
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return False, "empty"
    aspect = width / height
    if not 1.42 <= aspect <= 1.86:
        return False, "aspect-ratio"
    width_ratio = width / max(1, image_width)
    if not 0.52 <= width_ratio <= 0.88:
        return False, "width-ratio"
    height_ratio = height / max(1, y1 - y0)
    if not 0.55 <= height_ratio <= 0.95:
        return False, "height-ratio"
    return True, ""


def smart_preview_crops(preview_path, output_dir):
    img = matcher.open_rgb(preview_path)
    width, height = img.size
    mid = height // 2
    rects = {
        "front": card_rect_from_half(img, 0, mid),
        "back": card_rect_from_half(img, mid, height),
    }
    checks = {
        "front": card_rect_is_plausible(rects["front"], img.size, (0, mid)),
        "back": card_rect_is_plausible(rects["back"], img.size, (mid, height)),
    }
    if not all(ok for ok, _ in checks.values()):
        img.close()
        crops = matcher.preview_crops(preview_path, output_dir)
        reasons = {side: reason for side, (ok, reason) in checks.items() if not ok}
        for side, crop in crops.items():
            crop["smartCrop"] = False
            crop["cropFallbackReasons"] = reasons
        return crops
    crops = {}
    for side, rect in rects.items():
        crop = img.crop(rect)
        out = output_dir / f"preview-{side}-crop.png"
        crop.save(out)
        crops[side] = {
            "path": str(out),
            "vector": matcher.image_vector_from_image(crop),
            "borderVector": border_vector_from_image(crop),
            "centerVector": center_vector_from_image(crop),
            "rect": rect,
            "smartCrop": True,
            "cropFallbackReasons": {},
        }
        crop.close()
    img.close()
    return crops


def border_canvas_from_image(img):
    width, height = img.size
    top_h = max(1, int(height * 0.22))
    side_w = max(1, int(width * 0.18))
    top = img.crop((0, 0, width, top_h)).resize((32, 5), Image.Resampling.BICUBIC)
    bottom = img.crop((0, height - top_h, width, height)).resize((32, 5), Image.Resampling.BICUBIC)
    left = img.crop((0, 0, side_w, height)).resize((6, 20), Image.Resampling.BICUBIC)
    right = img.crop((width - side_w, 0, width, height)).resize((6, 20), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (44, 30), "white")
    canvas.paste(top, (6, 0))
    canvas.paste(bottom, (6, 25))
    canvas.paste(left, (0, 5))
    canvas.paste(right, (38, 5))
    top.close()
    bottom.close()
    left.close()
    right.close()
    return canvas


def border_vector_from_image(img):
    border = border_canvas_from_image(img)
    try:
        return matcher.image_vector_from_image(border, size=(44, 30))
    finally:
        border.close()


def center_vector_from_image(img):
    width, height = img.size
    left = int(width * 0.18)
    top = int(height * 0.18)
    right = max(left + 1, int(width * 0.82))
    bottom = max(top + 1, int(height * 0.82))
    center = img.crop((left, top, right, bottom))
    try:
        return matcher.image_vector_from_image(center)
    finally:
        center.close()


def border_vector_from_path(path):
    img = matcher.open_rgb(path)
    try:
        return border_vector_from_image(img)
    finally:
        img.close()


def compare_vectors_from_path(path):
    img = matcher.open_rgb(path)
    try:
        return border_vector_from_image(img), center_vector_from_image(img)
    finally:
        img.close()


def normalize_similarity_weights(full=None, border=None, center=None):
    raw = {
        "full": DEFAULT_SIMILARITY_WEIGHTS["full"] if full is None else float(full),
        "border": DEFAULT_SIMILARITY_WEIGHTS["border"] if border is None else float(border),
        "center": DEFAULT_SIMILARITY_WEIGHTS["center"] if center is None else float(center),
    }
    raw = {key: max(0.0, value) for key, value in raw.items()}
    total = sum(raw.values())
    if total <= 0:
        raw = dict(DEFAULT_SIMILARITY_WEIGHTS)
        total = sum(raw.values())
    return {key: value / total for key, value in raw.items()}


def crop_border_vector(crop):
    if crop.get("borderVector"):
        return crop["borderVector"]
    return border_vector_from_path(crop["path"])


def crop_center_vector(crop):
    if crop.get("centerVector"):
        return crop["centerVector"]
    img = matcher.open_rgb(crop["path"])
    try:
        return center_vector_from_image(img)
    finally:
        img.close()


def enhanced_side_distance(crop, candidate_vector, candidate_border_vector, candidate_center_vector, weights=None):
    weights = weights or normalize_similarity_weights()
    full = matcher.dist(crop["vector"], candidate_vector)
    border = matcher.dist(crop_border_vector(crop), candidate_border_vector)
    center = matcher.dist(crop_center_vector(crop), candidate_center_vector) if weights.get("center") and candidate_center_vector else 0.0
    blended = weights["full"] * full + weights["border"] * border + weights["center"] * center
    return round(blended, 6), round(full, 6), round(border, 6), round(center, 6)


def rank_candidates_enhanced(entries, crops, top_n=12, similarity_weights=None):
    weights = normalize_similarity_weights(**(similarity_weights or {}))
    ranked = []
    for entry in entries:
        if weights.get("center"):
            candidate_border, candidate_center = compare_vectors_from_path(entry["path"])
        else:
            candidate_border = border_vector_from_path(entry["path"])
            candidate_center = None
        front_score, front_full, front_border, front_center = enhanced_side_distance(
            crops["front"], entry["vector"], candidate_border, candidate_center, weights
        )
        back_score, back_full, back_border, back_center = enhanced_side_distance(
            crops["back"], entry["vector"], candidate_border, candidate_center, weights
        )
        score = min(front_score, back_score)
        ranked.append({
            "path": entry["path"],
            "name": entry["name"],
            "width": entry["width"],
            "height": entry["height"],
            "score": round(score, 6),
            "frontScore": front_score,
            "backScore": back_score,
            "frontFullScore": front_full,
            "backFullScore": back_full,
            "frontBorderScore": front_border,
            "backBorderScore": back_border,
            "frontCenterScore": front_center,
            "backCenterScore": back_center,
            "side": "front" if front_score <= back_score else "back",
        })
    ranked.sort(key=lambda item: item["score"])
    return ranked[:top_n], ranked


def candidate_pair_signature(path):
    stem = Path(path).stem
    stem = re.sub(r"\s*(?:拷贝|copy)\s*$", "", stem, flags=re.IGNORECASE).strip()
    plain_number = re.fullmatch(r"\d+", stem)
    if plain_number:
        return "__plain_number__", int(plain_number.group(0))
    compound_with_suffix = re.search(
        r"^(.*?)[\s_-]*[（(]\s*(\d+)\s*[-_]\s*(\d+)\s*[）)]\s*([^\d].*)$",
        stem,
    )
    if compound_with_suffix:
        base = re.sub(r"[\s_-]+$", "", compound_with_suffix.group(1)).strip()
        suffix = re.sub(r"\s+", " ", compound_with_suffix.group(4)).strip().lower()
        normalized_base = re.sub(r"\s+", " ", base).lower()
        return f"{normalized_base}|variant:{compound_with_suffix.group(3)}|suffix:{suffix}", int(compound_with_suffix.group(2))
    compound = re.search(r"^(.*?)[\s_-]*[（(]\s*(\d+)\s*[-_]\s*(\d+)\s*[）)]\s*$", stem)
    if compound:
        base = re.sub(r"[\s_-]+$", "", compound.group(1)).strip()
        return f"{re.sub(r'\s+', ' ', base).lower()}|variant:{compound.group(3)}", int(compound.group(2))
    match = re.search(r"^(.*?)[\s_-]*[（(]\s*(\d+)\s*[）)]\s*$", stem)
    if not match:
        numbered_with_suffix = re.search(r"^(.*?)[\s_-]*[（(]\s*(\d+)\s*[）)]\s*([^\d].*)$", stem)
        if numbered_with_suffix:
            base = re.sub(r"[\s_-]+$", "", numbered_with_suffix.group(1)).strip()
            suffix = re.sub(r"\s+", " ", numbered_with_suffix.group(3)).strip().lower()
            return f"{re.sub(r'\s+', ' ', base).lower()}|suffix:{suffix}", int(numbered_with_suffix.group(2))
    if not match:
        match = re.search(r"^(.*?)[_-](\d+)\s*$", stem)
    if not match:
        match = re.search(r"^(.*?[^\W\d_])(\d+)\s*$", stem, flags=re.UNICODE)
    if not match:
        return re.sub(r"\s+", " ", stem).lower(), None
    base = re.sub(r"[\s_-]+$", "", match.group(1)).strip()
    return re.sub(r"\s+", " ", base).lower(), int(match.group(2))


def candidate_paths_form_pair(left_path, right_path):
    left_stem = re.sub(
        r"\s*(?:拷贝|copy)\s*$", "", Path(left_path).stem, flags=re.IGNORECASE
    ).strip()
    right_stem = re.sub(
        r"\s*(?:拷贝|copy)\s*$", "", Path(right_path).stem, flags=re.IGNORECASE
    ).strip()

    for base, variant in ((left_stem, right_stem), (right_stem, left_stem)):
        escaped = re.escape(base)
        if re.fullmatch(rf"{escaped}\s*(?:[-_]\s*1|[（(]\s*1\s*[）)])", variant, re.IGNORECASE):
            return True

    doubled_left = re.fullmatch(r"(.*?)(11|22)", left_stem, re.IGNORECASE)
    doubled_right = re.fullmatch(r"(.*?)(11|22)", right_stem, re.IGNORECASE)
    if (
        doubled_left
        and doubled_right
        and doubled_left.group(1).lower() == doubled_right.group(1).lower()
        and {doubled_left.group(2), doubled_right.group(2)} == {"11", "22"}
    ):
        return True

    left_base, left_number = candidate_pair_signature(left_path)
    right_base, right_number = candidate_pair_signature(right_path)
    if not left_base or left_base != right_base:
        return False
    if left_number is None or right_number is None:
        return False
    lower, upper = sorted((left_number, right_number))
    if "|variant:" in left_base:
        return upper == lower + 1
    return upper == lower + 1 and lower % 2 == 1


def definite_pair_mate(path):
    source = Path(path)
    if not source.is_file():
        return None
    source_stem = re.sub(
        r"\s*(?:拷贝|copy)\s*$", "", source.stem, flags=re.IGNORECASE
    ).strip()
    direct_match = re.fullmatch(r"(.*?)\s*(?:[-_]\s*1|[（(]\s*1\s*[）)])", source_stem)
    if direct_match:
        direct_base = direct_match.group(1).strip().lower()
        direct = [
            candidate
            for candidate in source.parent.iterdir()
            if candidate.is_file()
            and re.sub(
                r"\s*(?:拷贝|copy)\s*$", "", candidate.stem, flags=re.IGNORECASE
            ).strip().lower() == direct_base
        ]
        if len(direct) == 1:
            return direct[0]
    candidates = [
        candidate
        for candidate in source.parent.iterdir()
        if candidate.is_file()
        and candidate != source
        and candidate.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
        and candidate_paths_form_pair(source, candidate)
    ]
    return sorted(candidates, key=lambda candidate: str(candidate).lower())[0] if len(candidates) == 1 else None


def choose_best_side_candidates(ranked, pair_tolerance=DEFAULT_PAIR_TOLERANCE):
    best_front = min(ranked, key=lambda item: (item["frontScore"], item["path"]))
    back_pool = [item for item in ranked if item["path"] != best_front["path"]] or ranked
    best_back = min(back_pool, key=lambda item: (item["backScore"], item["path"]))
    independent_total = best_front["frontScore"] + best_back["backScore"]
    selection_mode = "independent"

    best_pair = None
    for index, left in enumerate(ranked):
        for right in ranked[index + 1:]:
            if not candidate_paths_form_pair(left["path"], right["path"]):
                continue
            orientations = (
                (left["frontScore"] + right["backScore"], left, right),
                (right["frontScore"] + left["backScore"], right, left),
            )
            candidate = min(orientations, key=lambda value: (value[0], value[1]["path"], value[2]["path"]))
            if best_pair is None or candidate[0] < best_pair[0]:
                best_pair = candidate
    if best_pair and best_pair[0] <= independent_total + pair_tolerance:
        best_front, best_back = best_pair[1], best_pair[2]
        selection_mode = "consecutive-number-pair"
    return best_front, best_back, selection_mode


def copy_best_sides_enhanced(ranked, output_dir):
    best_front, best_back, selection_mode = choose_best_side_candidates(ranked)

    front_out = output_dir / "best-match-front.png"
    back_out = output_dir / "best-match-back.png"
    shutil.copy2(best_front["path"], front_out)
    shutil.copy2(best_back["path"], back_out)
    return (
        {**best_front, "copyPath": str(front_out), "selectionMode": selection_mode},
        {**best_back, "copyPath": str(back_out), "selectionMode": selection_mode},
    )


def build_match_review(best_front, best_back, ranked, high_accuracy_report=None):
    reasons = []
    margins = {}
    for side, selected in (("front", best_front), ("back", best_back)):
        score_key = f"{side}Score"
        ordered = sorted(ranked, key=lambda item: (item[score_key], item["path"]))
        margin = None
        if len(ordered) > 1:
            margin = round(float(ordered[1][score_key]) - float(ordered[0][score_key]), 6)
        margins[side] = margin
        score = float(selected.get(score_key, 1.0))
        if score > 0.20:
            reasons.append(f"{side}-high-distance")
        if margin is not None and margin < 0.008:
            reasons.append(f"{side}-small-margin")
    if best_front.get("path") == best_back.get("path"):
        reasons.append("same-file-both-sides")
    overlay = (high_accuracy_report or {}).get("orderOverlay", {})
    for side in ("front", "back"):
        if (overlay.get(side) or {}).get("fullCoverage"):
            reasons.append(f"{side}-order-image-full-coverage")
    return {
        "needsReview": bool(reasons),
        "reasons": reasons,
        "margins": margins,
        "selectionMode": best_front.get("selectionMode", "independent"),
    }


def rank_global_candidates(entries, crops, top_n=24, include_order_outputs=True):
    ranked = []
    for entry in entries:
        if entry.get("isOrderOutput") and not include_order_outputs:
            continue
        vector = entry["vector"]
        front_score = matcher.dist(crops["front"]["vector"], vector)
        back_score = matcher.dist(crops["back"]["vector"], vector)
        score = min(front_score, back_score)
        ranked.append({
            "path": entry["path"],
            "name": entry["name"],
            "folder": entry.get("folder", ""),
            "width": entry["width"],
            "height": entry["height"],
            "score": round(score, 6),
            "frontScore": round(front_score, 6),
            "backScore": round(back_score, 6),
            "side": "front" if front_score <= back_score else "back",
            "isOrderOutput": bool(entry.get("isOrderOutput")),
        })
    ranked.sort(key=lambda item: item["score"])
    front = sorted(ranked, key=lambda item: item["frontScore"])
    back = sorted(ranked, key=lambda item: item["backScore"])
    return front[:top_n], back[:top_n], ranked[:top_n], ranked


def contact_sheet_with_folder(top, output_path, score_key="score", cols=4):
    thumb_w, thumb_h = 220, 135
    label_h, pad = 62, 16
    rows = max(1, math.ceil(len(top) / cols))
    sheet = Image.new("RGB", (cols * (thumb_w + pad) + pad, rows * (thumb_h + label_h + pad) + pad), "white")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("arial.ttf", 11)
    except Exception:
        font = ImageFont.load_default()
    for i, item in enumerate(top):
        x = pad + (i % cols) * (thumb_w + pad)
        y = pad + (i // cols) * (thumb_h + label_h + pad)
        try:
            img = matcher.open_rgb(item["path"])
            img.thumbnail((thumb_w, thumb_h), Image.Resampling.LANCZOS)
            sheet.paste(img, (x, y))
            img.close()
        except Exception:
            pass
        label = f"#{i + 1} {item['name']}\n{item.get('folder', '')}\n{score_key}={item.get(score_key, item.get('score'))}"
        draw.text((x, y + thumb_h + 4), label, fill="black", font=font)
    sheet.save(output_path)


def exact_order_output_candidates(global_entries, order_no, order_id):
    needles = [str(order_no or "").strip(), str(order_id or "").strip()]
    needles = [needle for needle in needles if needle]
    if not needles:
        return []
    found = []
    for entry in global_entries:
        if not entry.get("isOrderOutput"):
            continue
        path_text = str(entry.get("path", ""))
        if any(needle in path_text for needle in needles):
            found.append(entry)
    return found


def choose_exact_side(exact_candidates, side):
    suffixes = ("_1", "-1") if side == "front" else ("_2", "-2")
    other_suffixes = ("_2", "-2") if side == "front" else ("_1", "-1")
    side_matches = []
    unsuffixed = []
    has_any_suffix = False
    for entry in exact_candidates:
        stem = Path(entry["path"]).stem.lower()
        if stem.endswith(suffixes):
            has_any_suffix = True
            side_matches.append((entry["path"], entry))
        elif stem.endswith(other_suffixes):
            has_any_suffix = True
        else:
            unsuffixed.append((entry["path"], entry))
    if side_matches:
        side_matches.sort(key=lambda item: item[0])
        return side_matches[0][1]
    if has_any_suffix:
        return None
    unsuffixed.sort(key=lambda item: item[0])
    return unsuffixed[0][1] if unsuffixed else None


def exact_side_hint(path):
    stem = Path(path).stem.lower()
    if stem.endswith(("_1", "-1")):
        return "front"
    if stem.endswith(("_2", "-2")):
        return "back"
    return ""


def exact_candidate_usable(
    candidate,
    side,
    side_score,
    local_side_score=None,
    max_distance=0.18,
    hinted_max_distance=0.34,
    reliable_local_distance=0.22,
    improvement_margin=0.015,
):
    hint = exact_side_hint(candidate.get("path", ""))
    if hint and hint != side:
        return False, f"suffix-hints-{hint}"
    score = float(side_score)
    limit = hinted_max_distance if hint == side else max_distance
    if score > limit:
        return False, f"low-similarity-distance {side_score:.6f}"
    if (
        local_side_score is not None
        and (not hint or float(local_side_score) <= reliable_local_distance)
        and score > max(0.0, float(local_side_score) - improvement_margin)
    ):
        return False, f"not-better-than-local exact={side_score:.6f} local={float(local_side_score):.6f}"
    return True, ""


def choose_exact_sides_by_similarity(exact_candidates, crops, local_front_score=None, local_back_score=None):
    scored = []
    rejected = []
    for candidate in exact_candidates:
        front_score, back_score = scores_for_candidate(candidate["path"], crops)
        enriched = {
            **candidate,
            "frontScore": front_score,
            "backScore": back_score,
            "score": min(front_score, back_score),
        }
        front_ok, front_reason = exact_candidate_usable(enriched, "front", front_score, local_front_score)
        back_ok, back_reason = exact_candidate_usable(enriched, "back", back_score, local_back_score)
        enriched["frontUsable"] = front_ok
        enriched["backUsable"] = back_ok
        scored.append(enriched)
        if not front_ok and not back_ok:
            rejected.append({"path": candidate["path"], "reason": f"front {front_reason}; back {back_reason}"})

    front_pool = sorted(
        [item for item in scored if item.get("frontUsable")],
        key=lambda item: (item["frontScore"], item["path"]),
    )
    back_pool = sorted(
        [item for item in scored if item.get("backUsable")],
        key=lambda item: (item["backScore"], item["path"]),
    )
    selected_front = front_pool[0] if front_pool else None
    selected_back = next(
        (item for item in back_pool if not selected_front or item["path"] != selected_front["path"]),
        back_pool[0] if back_pool else None,
    )

    if selected_front and selected_back and selected_front["path"] == selected_back["path"]:
        if selected_front["frontScore"] <= selected_back["backScore"]:
            selected_back = None
        else:
            selected_front = None

    for selected in (selected_front, selected_back):
        if selected:
            selected["reason"] = "exact-order-output"
    return selected_front, selected_back, rejected, scored


def apply_global_fallback(
    item,
    crops,
    template_root,
    row_dir,
    refresh_cache=False,
    exclude_paths="",
    workbook_dir=None,
    enable_global_search=True,
):
    color = item.get("color", "")
    generic = is_generic_template(color) or is_generic_template(item.get("matchedFolder", {}).get("name", ""))
    compare_threshold = 0.20 if generic else 0.24
    force_threshold = 0.24 if generic else 0.28
    front_score = float(item["bestFront"]["frontScore"])
    back_score = float(item["bestBack"]["backScore"])
    local_same = item["bestFront"]["path"] == item["bestBack"]["path"]
    triggered = {
        "front": generic or front_score > compare_threshold,
        "back": generic or back_score > compare_threshold,
    }
    forced = {
        "front": front_score > force_threshold,
        "back": back_score > force_threshold,
    }
    if local_same and max(front_score, back_score) > compare_threshold:
        triggered["front"] = True
        triggered["back"] = True

    report = {
        "genericTemplate": generic,
        "compareThreshold": compare_threshold,
        "forceThreshold": force_threshold,
        "localFrontScore": front_score,
        "localBackScore": back_score,
        "triggered": triggered,
        "forced": forced,
        "globalSearchEnabled": bool(enable_global_search),
        "used": {"front": "local", "back": "local"},
    }

    root_exact_candidates = exact_order_output_candidates_from_roots(
        template_root,
        item.get("orderNo", ""),
        item.get("orderId", ""),
        exclude_paths=exclude_paths,
    )
    workbook_exact_candidates = exact_order_output_candidates_from_directory(
        workbook_dir,
        item.get("orderNo", ""),
        item.get("orderId", ""),
        exclude_paths=exclude_paths,
    )
    exact_candidates = merge_exact_candidates(workbook_exact_candidates, root_exact_candidates)
    report["exactOrderOutputCount"] = len(exact_candidates)
    report["workbookDirExactOutputCount"] = len(workbook_exact_candidates)
    report["rootExactOutputCount"] = len(root_exact_candidates)
    attached_order = attach_order_dir_matches(item, row_dir, workbook_exact_candidates, crops=crops)
    report["attachedOrderDir"] = {
        side: {
            "path": value["path"],
            "copyPath": value["copyPath"],
            "name": value["name"],
            "sideHint": value["sideHint"],
        }
        for side, value in attached_order.items()
    }
    selected_front = None
    selected_back = None
    report["rejectedExact"] = []
    report["scoredExact"] = [
        {
            "path": item["path"],
            "source": item.get("source", ""),
            "sideHint": exact_side_hint(item["path"]),
        }
        for item in exact_candidates
    ]

    need_global = (triggered["front"] and not selected_front) or (triggered["back"] and not selected_back)
    if not need_global or not enable_global_search:
        for side, selected in (("front", selected_front), ("back", selected_back)):
            if not selected:
                continue
            target = row_dir / f"best-match-{side}.png"
            shutil.copy2(selected["path"], target)
            item[f"{side}Image"] = str(target.as_posix())
            best_key = "bestFront" if side == "front" else "bestBack"
            item[best_key] = {
                **item[best_key],
                **selected,
                "copyPath": str(target),
                "globalOverride": True,
            }
            report["used"][side] = selected.get("reason", "global")
        item["globalFallback"] = report
        (row_dir / "row-job.json").write_text(json.dumps(item, ensure_ascii=False, indent=2), "utf-8")
        return item

    entries, cache = build_global_feature_cache(template_root, refresh=refresh_cache, exclude_paths=exclude_paths)
    include_order_outputs = forced["front"] or forced["back"]
    global_front_top, global_back_top, global_top, global_all = rank_global_candidates(
        entries, crops, top_n=24, include_order_outputs=include_order_outputs
    )
    contact_sheet_with_folder(global_front_top, row_dir / "global-front-candidates.png", "frontScore")
    contact_sheet_with_folder(global_back_top, row_dir / "global-back-candidates.png", "backScore")
    report["cache"] = cache
    report["includeOrderOutputs"] = include_order_outputs
    report["globalFrontBest"] = global_front_top[0] if global_front_top else None
    report["globalBackBest"] = global_back_top[0] if global_back_top else None

    if triggered["front"]:
        if not selected_front and generic and global_front_top and global_front_top[0]["frontScore"] < front_score:
            selected_front = {**global_front_top[0], "reason": "global-score"}
    if triggered["back"]:
        if not selected_back:
            back_pool = global_back_top
            if selected_front and selected_front.get("folder") and not selected_front.get("isOrderOutput"):
                same_folder = [cand for cand in global_all if cand.get("folder") == selected_front.get("folder")]
                same_folder.sort(key=lambda cand: cand["backScore"])
                if same_folder:
                    back_pool = same_folder
            if generic and back_pool and back_pool[0]["backScore"] < back_score:
                selected_back = {**back_pool[0], "reason": "global-score"}

    if triggered["front"] and not selected_front and not forced["front"] and not generic:
        report["used"]["front"] = "local-global-candidates-only"
    if triggered["back"] and not selected_back and not forced["back"] and not generic:
        report["used"]["back"] = "local-global-candidates-only"

    for side, selected in (("front", selected_front), ("back", selected_back)):
        if not selected:
            continue
        target = row_dir / f"best-match-{side}.png"
        shutil.copy2(selected["path"], target)
        item[f"{side}Image"] = str(target.as_posix())
        best_key = "bestFront" if side == "front" else "bestBack"
        item[best_key] = {
            **item[best_key],
            **selected,
            "copyPath": str(target),
            "globalOverride": True,
        }
        report["used"][side] = selected.get("reason", "global")

    item["globalFallback"] = report
    (row_dir / "row-job.json").write_text(json.dumps(item, ensure_ascii=False, indent=2), "utf-8")
    return item


def apply_override(item, override):
    row_dir = Path(item["outputDir"])
    for side in ("front", "back"):
        source = override.get(side)
        if not source:
            continue
        source_path = Path(source)
        target = row_dir / f"best-match-{side}.png"
        shutil.copy2(source_path, target)
        item[f"{side}Image"] = str(target.as_posix())
        best_key = "bestFront" if side == "front" else "bestBack"
        item[best_key]["path"] = str(source_path)
        item[best_key]["name"] = source_path.name
        item[best_key]["copyPath"] = str(target)
        item[best_key]["manualOverride"] = True
    if override.get("skipText"):
        item["frontBlocks"] = []
        item["backBlocks"] = []
    if "frontBlocks" in override:
        item["frontBlocks"] = override["frontBlocks"]
    if "backBlocks" in override:
        item["backBlocks"] = override["backBlocks"]
    (row_dir / "row-job.json").write_text(json.dumps(item, ensure_ascii=False, indent=2), "utf-8")
    return item


def apply_high_confidence_pair_anchor(item, crops, row_dir, max_anchor_score=0.10):
    for anchor_side, covered_side in (("front", "back"), ("back", "front")):
        anchor_key = "bestFront" if anchor_side == "front" else "bestBack"
        covered_key = "bestFront" if covered_side == "front" else "bestBack"
        anchor = item.get(anchor_key) or {}
        anchor_score = float(anchor.get(f"{anchor_side}Score", 1.0))
        if anchor_score > max_anchor_score:
            continue

        anchor_order = item.get(f"order{anchor_side.title()}") or {}
        if (anchor_order.get("placement") or {}).get("fullCoverage"):
            continue
        covered_order = item.get(f"order{covered_side.title()}") or {}
        if not (covered_order.get("placement") or {}).get("fullCoverage"):
            continue

        mate_path = definite_pair_mate(anchor.get("path", ""))
        if not mate_path:
            continue
        selected = item.get(covered_key) or {}
        if Path(selected.get("path", "")) == mate_path:
            continue

        front_score, back_score = scores_for_candidate(mate_path, crops)
        target = row_dir / f"best-match-{covered_side}.png"
        shutil.copy2(mate_path, target)
        with open_oriented(mate_path, "RGB") as mate_image:
            width, height = mate_image.size
        item[covered_key] = {
            **selected,
            "path": str(mate_path),
            "name": mate_path.name,
            "width": width,
            "height": height,
            "score": min(front_score, back_score),
            "frontScore": front_score,
            "backScore": back_score,
            "copyPath": str(target),
            "selectionMode": "high-confidence-mate",
            "pairAnchor": {
                "side": anchor_side,
                "name": anchor.get("name", Path(anchor.get("path", "")).name),
                "score": round(anchor_score, 6),
            },
        }
        item[f"{covered_side}Image"] = str(target.as_posix())
        anchor["selectionMode"] = "high-confidence-mate-anchor"
        review = item.setdefault("matchReview", {})
        review["selectionMode"] = "high-confidence-mate"
        review["pairAnchor"] = {
            "side": anchor_side,
            "name": anchor.get("name", ""),
            "score": round(anchor_score, 6),
            "mate": mate_path.name,
            "coveredSide": covered_side,
        }
        break
    return item


def wps_cell_image_map(zip_file):
    if "xl/cellimages.xml" not in zip_file.namelist() or "xl/_rels/cellimages.xml.rels" not in zip_file.namelist():
        return {}
    rel_root = ET.fromstring(zip_file.read("xl/_rels/cellimages.xml.rels"))
    rels = {}
    for rel in rel_root.findall("{*}Relationship"):
        rel_id = rel.attrib.get("Id")
        target = rel.attrib.get("Target", "").replace("\\", "/")
        if rel_id and target:
            rels[rel_id] = target if target.startswith("xl/") else f"xl/{target.lstrip('/')}"

    image_root = ET.fromstring(zip_file.read("xl/cellimages.xml"))
    ns_r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    images = {}
    for cell_image in image_root.findall(".//{*}cellImage"):
        props = cell_image.find(".//{*}cNvPr")
        blip = cell_image.find(".//{*}blip")
        image_id = props.attrib.get("name") if props is not None else ""
        rel_id = blip.attrib.get(f"{{{ns_r}}}embed") if blip is not None else ""
        media_path = rels.get(rel_id)
        if image_id and media_path:
            images[image_id] = media_path
    return images


def extract_wps_cell_image(zip_file, values, preview_col, row_number, output_dir, headers):
    formula = str(values.get(preview_col, "") or "")
    match = re.search(r'DISPIMG\("([^"]+)"', formula, re.IGNORECASE)
    if not match:
        return None
    image_id = match.group(1)
    media_path = wps_cell_image_map(zip_file).get(image_id)
    if not media_path or media_path not in zip_file.namelist():
        return None
    suffix = Path(media_path).suffix or ".img"
    out_path = output_dir / f"row{row_number}_col{preview_col}_wps{suffix}"
    out_path.write_bytes(zip_file.read(media_path))
    return {
        "row": row_number,
        "col": preview_col,
        "columnName": headers.get(preview_col, f"COL{preview_col}"),
        "path": str(out_path),
        "source": media_path,
        "wpsCellImage": True,
    }


def match_row(
    workbook,
    template_root,
    row_number,
    output_dir,
    refresh_cache=False,
    override=None,
    global_fallback=False,
    exclude_paths="",
    similarity_weights=None,
    high_accuracy=False,
):
    row_dir = output_dir / f"row{row_number:03d}"
    row_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(workbook) as zf:
        sheet_path, headers, data = matcher.parse_row(zf, row_number)
        values = row_values(zf, sheet_path, row_number)
        header_cols = header_map(zf, sheet_path)
        images = matcher.extract_row_images(zf, sheet_path, headers, row_number, row_dir)
        meta = row_meta_from_headers(values, header_cols)
        preview = next((img for img in images if img["col"] == meta["previewCol"]), None) or (images[0] if images else None)
        if preview is None:
            preview = extract_wps_cell_image(zf, values, meta["previewCol"], row_number, row_dir, headers)
    if preview is None:
        raise RuntimeError(f"Row {row_number}: no preview image found")

    color_value = meta["color"] or data.get("棰滆壊", "")
    if not str(color_value).strip():
        raise RuntimeError(f"Row {row_number}: empty color")

    best_folder, folder_top = find_best_folder_across_roots(template_root, color_value)
    crops = smart_preview_crops(preview["path"], row_dir)
    entries, cache_stats = matcher.build_feature_cache(best_folder["path"], refresh=refresh_cache)
    before_exclude = len(entries)
    entries = [entry for entry in entries if not is_excluded_path(entry.get("path", ""), exclude_paths)]
    cache_stats["excludedLocal"] = before_exclude - len(entries)
    if not entries:
        raise RuntimeError(f"Row {row_number}: no candidate images after exclusions in {best_folder['path']}")
    weights = normalize_similarity_weights(**(similarity_weights or {}))
    top, ranked_all = rank_candidates_enhanced(entries, crops, top_n=12, similarity_weights=weights)
    high_accuracy_report = {"enabled": bool(high_accuracy), "used": False}
    if high_accuracy:
        masks, mask_report = order_overlay_masks(
            Path(workbook).parent,
            meta["orderNo"],
            meta["orderId"],
            crops,
            exclude_paths=exclude_paths,
        )
        refined = refine_ranked_candidates(ranked_all, crops, masks)
        if refined:
            ranked_all = refined
            top = refined[:12]
            high_accuracy_report = {
                "enabled": True,
                "used": True,
                "shortlist": len(refined),
                "orderOverlay": mask_report,
                "maskApplied": {side: bool(masks.get(side)) for side in ("front", "back")},
            }
    best_front, best_back = copy_best_sides_enhanced(ranked_all, row_dir)
    apply_neutral_backing_for_full_order_images(
        {"front": best_front, "back": best_back},
        crops,
        row_dir,
        high_accuracy_report,
    )
    match_review = build_match_review(best_front, best_back, ranked_all, high_accuracy_report)
    contact_path = row_dir / "candidate-contact-sheet.png"
    matcher.contact_sheet(top, contact_path)

    text_blocks = apply_text_style_inheritance([
        block_from_headers(values, header_cols, 1),
        block_from_headers(values, header_cols, 2),
        block_from_headers(values, header_cols, 3),
        block_from_headers(values, header_cols, 4),
    ])
    front_blocks = text_blocks[:2]
    back_blocks = text_blocks[2:]
    item = {
        "row": row_number,
        "color": color_value,
        "orderNo": meta["orderNo"],
        "orderId": meta["orderId"],
        "outputDir": str(row_dir),
        "sourcePreview": str(Path(preview["path"]).as_posix()),
        "frontImage": str(Path(best_front["copyPath"]).as_posix()),
        "backImage": str(Path(best_back["copyPath"]).as_posix()),
        "frontPreview": str((row_dir / "ps-preview-front.png").as_posix()),
        "backPreview": str((row_dir / "ps-preview-back.png").as_posix()),
        "textBlocks": text_blocks,
        "frontBlocks": [b for b in front_blocks if str(b["content"]).strip()],
        "backBlocks": [b for b in back_blocks if str(b["content"]).strip()],
        "matchedFolder": best_folder,
        "folderCandidates": folder_top,
        "bestFront": best_front,
        "bestBack": best_back,
        "similarityWeights": weights,
        "highAccuracy": high_accuracy_report,
        "cropDiagnostics": {
            side: {
                "rect": crops[side].get("rect"),
                "smartCrop": bool(crops[side].get("smartCrop")),
                "fallbackReasons": crops[side].get("cropFallbackReasons", {}),
            }
            for side in ("front", "back")
        },
        "matchReview": match_review,
        "cache": cache_stats,
        "contactSheet": str(contact_path),
    }
    item = apply_global_fallback(
        item,
        crops,
        template_root,
        row_dir,
        refresh_cache=refresh_cache,
        exclude_paths=exclude_paths,
        workbook_dir=Path(workbook).parent,
        enable_global_search=global_fallback,
    )
    item = apply_high_confidence_pair_anchor(item, crops, row_dir)
    if override:
        item = apply_override(item, override)
    (row_dir / "row-job.json").write_text(json.dumps(item, ensure_ascii=False, indent=2), "utf-8")
    return item


def active_rows(workbook, start_row, end_row):
    rows = []
    with zipfile.ZipFile(workbook) as zf:
        sheet_path = matcher.first_sheet_path(zf)
        header_cols = header_map(zf, sheet_path)
        for row_number in iter_sheet_rows(zf, sheet_path):
            if row_number < start_row or (end_row and row_number > end_row):
                continue
            values = row_values(zf, sheet_path, row_number)
            blocks = [block_from_headers(values, header_cols, slot) for slot in (1, 2, 3, 4)]
            if value_for_header(values, header_cols, "棰滆壊", 4):
                rows.append(row_number)
    return rows


def js_string(value):
    return json.dumps(str(value or "").replace("\\", "/"), ensure_ascii=True)


def vbs_string(value):
    return '"' + str(value or "").replace('"', '""') + '"'


def write_photoshop_scripts(items, output_dir, psd_template="", script_name="batch_place_order_cards", manifest_items=None, finalize=False, write_manifest=True):
    output_dir = Path(output_dir).resolve()
    manifest_path = output_dir / "batch-manifest.json"
    if write_manifest:
        manifest_path.write_text(json.dumps(manifest_items if manifest_items is not None else items, ensure_ascii=False, indent=2), "utf-8")

    items_json = json.dumps(items, ensure_ascii=True)
    psd_template_json = js_string(psd_template)
    safe_script_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(script_name or "batch_place_order_cards")).strip("_")
    if not safe_script_name:
        safe_script_name = "batch_place_order_cards"
    jsx_path = output_dir / f"{safe_script_name}.jsx"
    vbs_path = output_dir / f"run_{safe_script_name}.vbs"
    result_path = (output_dir / f"{safe_script_name}-result.txt").as_posix()
    jsx = f"""#target photoshop
app.displayDialogs = DialogModes.NO;
var oldRulerUnits = app.preferences.rulerUnits;
var resultPath = {js_string(result_path)};
var items = {items_json};
var psdTemplate = {psd_template_json};
var shouldFinalize = {str(bool(finalize)).lower()};
var styleWarnings = [];
var styleWarningSeen = {{}};
var styleChecks = [];

function writeResult(text) {{
    var file = new File(resultPath);
    file.encoding = "UTF8";
    file.open("w");
    file.write(text);
    file.close();
}}

function px(value) {{ return Number(value.value); }}

function rgbColor(rgb) {{
    var c = new SolidColor();
    c.rgb.red = rgb[0]; c.rgb.green = rgb[1]; c.rgb.blue = rgb[2];
    return c;
}}

function hideBatchLayers(container) {{
    for (var i = 0; i < container.layers.length; i++) {{
        var layer = container.layers[i];
        if (isGeneratedLayerName(layer.name)) {{
            layer.visible = false;
        }}
        if (layer.typename === "LayerSet") hideBatchLayers(layer);
    }}
}}

function collectGeneratedGroups(container, out) {{
    for (var i = 0; i < container.layerSets.length; i++) {{
        var group = container.layerSets[i];
        if (isGeneratedLayerName(group.name)) out.push(group);
        collectGeneratedGroups(group, out);
    }}
}}

function showAllChildren(container) {{
    for (var i = 0; i < container.layers.length; i++) {{
        var layer = container.layers[i];
        layer.visible = true;
        if (layer.typename === "LayerSet") showAllChildren(layer);
    }}
}}

function moveGroupToTop(group, doc) {{
    try {{
        group.move(doc, ElementPlacement.PLACEATBEGINNING);
    }} catch (e1) {{
        try {{
            group.move(doc.layers[0], ElementPlacement.PLACEBEFORE);
        }} catch (e2) {{}}
    }}
}}

function removeGeneratedGroupByName(container, name) {{
    for (var i = container.layerSets.length - 1; i >= 0; i--) {{
        var group = container.layerSets[i];
        if (String(group.name || "") === String(name || "")) {{
            try {{ group.remove(); }} catch (e1) {{}}
        }} else {{
            removeGeneratedGroupByName(group, name);
        }}
    }}
}}

function generatedGroupOrder(group) {{
    var name = String(group.name || "");
    var row = 999999;
    var side = 9;
    var shortMatch = name.match(/^(\\d+)_([FB12])$/);
    if (shortMatch) {{
        row = Number(shortMatch[1]);
        side = (shortMatch[2] === "F" || shortMatch[2] === "1") ? 0 : 1;
    }} else {{
        var batchMatch = name.match(/^BATCH_ROW(\\d+).*?(FRONT|BACK|_F_|_B_)/);
        if (batchMatch) {{
            row = Number(batchMatch[1]);
            side = (batchMatch[2] === "FRONT" || batchMatch[2] === "_F_") ? 0 : 1;
        }}
    }}
    return {{ row: row, side: side, name: name }};
}}

function sortGeneratedGroups(groups) {{
    groups.sort(function(a, b) {{
        var aa = generatedGroupOrder(a);
        var bb = generatedGroupOrder(b);
        if (aa.row !== bb.row) return aa.row - bb.row;
        if (aa.side !== bb.side) return aa.side - bb.side;
        return aa.name < bb.name ? -1 : (aa.name > bb.name ? 1 : 0);
    }});
    return groups;
}}

function collapseAllLayerGroups() {{
    try {{
        executeAction(stringIDToTypeID("collapseAllGroupsEvent"), new ActionDescriptor(), DialogModes.NO);
    }} catch (e) {{}}
}}

function setSelectedGroupExpanded(expanded) {{
    try {{
        var ref = new ActionReference();
        ref.putEnumerated(charIDToTypeID("Lyr "), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
        var layerDesc = new ActionDescriptor();
        layerDesc.putBoolean(stringIDToTypeID("layerSectionExpanded"), !!expanded);
        var desc = new ActionDescriptor();
        desc.putReference(charIDToTypeID("null"), ref);
        desc.putObject(charIDToTypeID("T   "), charIDToTypeID("Lyr "), layerDesc);
        executeAction(charIDToTypeID("setd"), desc, DialogModes.NO);
    }} catch (e) {{}}
}}

function finalizeGeneratedGroups(doc) {{
    var orderedGroups = [];
    collectGeneratedGroups(doc, orderedGroups);
    sortGeneratedGroups(orderedGroups);
    if (!orderedGroups.length) return;
    for (var i = orderedGroups.length - 1; i >= 0; i--) {{
        moveGroupToTop(orderedGroups[i], doc);
    }}
    for (var j = 0; j < orderedGroups.length; j++) {{
        showAllChildren(orderedGroups[j]);
        orderedGroups[j].visible = false;
    }}
    orderedGroups[0].visible = true;
    try {{ doc.activeLayer = orderedGroups[0]; }} catch (e) {{}}
    collapseAllLayerGroups();
    try {{ doc.activeLayer = orderedGroups[0]; }} catch (e) {{}}
    setSelectedGroupExpanded(true);
}}

function isGeneratedLayerName(name) {{
    name = String(name || "");
    return name.indexOf("BATCH_ROW") === 0 || /^\\d+_[FB]$/.test(name) || /^\\d+_[12]$/.test(name);
}}

function placeFile(filePath) {{
    var desc = new ActionDescriptor();
    desc.putPath(charIDToTypeID("null"), new File(filePath));
    desc.putEnumerated(charIDToTypeID("FTcs"), charIDToTypeID("QCSt"), charIDToTypeID("Qcsa"));
    var offset = new ActionDescriptor();
    offset.putUnitDouble(charIDToTypeID("Hrzn"), charIDToTypeID("#Pxl"), 0);
    offset.putUnitDouble(charIDToTypeID("Vrtc"), charIDToTypeID("#Pxl"), 0);
    desc.putObject(charIDToTypeID("Ofst"), charIDToTypeID("Ofst"), offset);
    executeAction(charIDToTypeID("Plc "), desc, DialogModes.NO);
    return app.activeDocument.activeLayer;
}}

function fitLayerToRect(layer, rect) {{
    var b = layer.bounds;
    var layerW = px(b[2]) - px(b[0]);
    var layerH = px(b[3]) - px(b[1]);
    var targetW = rect[2] - rect[0];
    var targetH = rect[3] - rect[1];
    var scale = Math.max(targetW / layerW, targetH / layerH) * 100;
    layer.resize(scale, scale, AnchorPosition.MIDDLECENTER);
    b = layer.bounds;
    var centerX = (px(b[0]) + px(b[2])) / 2;
    var centerY = (px(b[1]) + px(b[3])) / 2;
    layer.translate(((rect[0] + rect[2]) / 2) - centerX, ((rect[1] + rect[3]) / 2) - centerY);
}}

function pxToPoints(doc, pixelSize) {{
    var resolution = Number(doc.resolution);
    if (!resolution || resolution <= 0) resolution = 300;
    return pixelSize * 72 / resolution;
}}

function normalizeFontKey(value) {{
    return String(value || "").toLowerCase().replace(/[\\s\\-_]/g, "");
}}

function uniqueFontCandidates(values) {{
    var result = [];
    var seen = {{}};
    for (var i = 0; i < values.length; i++) {{
        var value = String(values[i] || "");
        if (!value) continue;
        var key = value.toLowerCase();
        if (seen[key]) continue;
        seen[key] = true;
        result.push(value);
    }}
    return result;
}}

var fontIndex = null;

function buildFontIndex() {{
    if (fontIndex) return fontIndex;
    fontIndex = {{}};
    try {{
        var allFonts = app.fonts;
        for (var i = 0; i < allFonts.length; i++) {{
            var psName = String(allFonts[i].postScriptName || "");
            var key = normalizeFontKey(psName);
            if (key && !fontIndex[key]) fontIndex[key] = psName;
        }}
    }} catch (e) {{}}
    return fontIndex;
}}

function mappedFontKey(cleanInput) {{
    var fontMap = {{
        "vuthahuong": "vuthahuongbolditalic",
        "varsityteam": "varsityteambold",
        "lucidahandwriting": "lucidahandwritingitalic",
        "merienda": "meriendaregular0wt",
        "baloobhai": "baloobhainaregular",
        "amapola": "amapolanormal",
        "baloo": "baloobhainaregular",
        "greatvibes": "greatvibesregular",
        "dancingscript": "dancingscriptregular",
        "lobster": "lobsterregular",
        "kaushanscript": "kaushanscriptregular",
        "alfaslabone": "alfaslaboneregular",
        "abrilfatface": "abrilfatfaceregular",
        "archivoblack": "archivoblackregular",
        "oldstandardtt": "oldstandardttregular"
    }};
    return fontMap[cleanInput] || cleanInput;
}}

function fontLookupKeys(rawName) {{
    var cleanInput = mappedFontKey(normalizeFontKey(rawName));
    if (!cleanInput) return [];
    var keys = [cleanInput];
    var suffixes = ["regular", "mt", "std", "pro", "ps"];
    for (var i = 0; i < suffixes.length; i++) {{
        keys.push(cleanInput + suffixes[i]);
    }}
    if (cleanInput.indexOf("regular") > -1) {{
        var noReg = cleanInput.replace("regular", "");
        keys.push(noReg);
        keys.push(noReg + "mt");
    }}
    return uniqueFontCandidates(keys);
}}

function recordStyleWarning(text) {{
    text = String(text || "");
    if (!text || styleWarningSeen[text]) return;
    styleWarningSeen[text] = true;
    styleWarnings.push(text);
}}

function recordStyleCheck(text) {{
    text = String(text || "");
    if (text) styleChecks.push(text);
}}

function findFont(rawName) {{
    if (!rawName) return "";
    var index = buildFontIndex();
    var keys = fontLookupKeys(rawName);
    for (var i = 0; i < keys.length; i++) {{
        if (index[keys[i]]) return index[keys[i]];
    }}
    return "";
}}

function fontMatchesExpected(expected, actual) {{
    expected = String(expected || "");
    actual = String(actual || "");
    if (!expected) return true;
    if (!actual) return false;
    var found = findFont(expected) || expected;
    return normalizeFontKey(found) === normalizeFontKey(actual);
}}

function applyFont(layer, name) {{
    var requested = String(name || "");
    if (!requested) return "";
    var finalFont = findFont(requested);
    if (finalFont) {{
        try {{
            layer.textItem.font = finalFont;
            return finalFont;
        }} catch (e) {{}}
    }}
    recordStyleWarning(requested + " => FONT_NOT_FOUND");
    return "";
}}

function setActiveLayerLabelColor(colorName) {{
    try {{
        var desc = new ActionDescriptor();
        var ref = new ActionReference();
        ref.putEnumerated(charIDToTypeID("Lyr "), charIDToTypeID("Ordn"), charIDToTypeID("Trgt"));
        desc.putReference(charIDToTypeID("null"), ref);
        var layerDesc = new ActionDescriptor();
        layerDesc.putEnumerated(charIDToTypeID("Clr "), charIDToTypeID("Clr "), stringIDToTypeID(colorName));
        desc.putObject(charIDToTypeID("T   "), charIDToTypeID("Lyr "), layerDesc);
        executeAction(charIDToTypeID("setd"), desc, DialogModes.NO);
    }} catch (e) {{}}
}}

function markFontErrorLayer(layer, requestedFont) {{
    app.activeDocument.activeLayer = layer;
    setActiveLayerLabelColor("red");
}}

function actualTextFont(layer) {{
    try {{ return String(layer.textItem.font || ""); }} catch (e) {{ return ""; }}
}}

function checkTextLayerStyle(item, side, block, layer, appliedFont) {{
    var actualFont = actualTextFont(layer);
    var expectedFont = String(block.font || "");
    var label = "row " + item.row + " " + side + " slot " + block.slot;
    if (expectedFont && !fontMatchesExpected(expectedFont, actualFont)) {{
        recordStyleCheck(label + " font mismatch: expected=" + expectedFont + ", applied=" + String(appliedFont || "") + ", actual=" + actualFont);
    }}
}}

function fitText(layer, centerX, centerY, maxW, maxH) {{
    var b = layer.bounds;
    var w = px(b[2]) - px(b[0]);
    var h = px(b[3]) - px(b[1]);
    if (w > 1 && h > 1) {{
        var scale = Math.min(100, (maxW / w) * 100, (maxH / h) * 100);
        if (scale < 100) layer.resize(scale, scale, AnchorPosition.MIDDLECENTER);
    }}
    b = layer.bounds;
    var currentX = (px(b[0]) + px(b[2])) / 2;
    var currentY = (px(b[1]) + px(b[3])) / 2;
    layer.translate(centerX - currentX, centerY - currentY);
}}

function blockFontPx(docH, content, count) {{
    var lines = Math.max(1, String(content || "").split(/\\r\\n|\\r|\\n/).length);
    var base = docH * 0.25 / Math.max(lines, count > 1 ? 3.4 : 2.8);
    return Math.max(24, Math.min(64, Math.round(base)));
}}

function addTextBlock(item, block, side, index, total, group, docW, docH) {{
    if (!block.content || !String(block.content).replace(/\\s+/g, "")) return null;
    var y;
    if (total <= 1) y = side === "front" ? 0.48 : 0.50;
    else y = index === 0 ? 0.34 : 0.64;
    var layer = app.activeDocument.artLayers.add();
    layer.kind = LayerKind.TEXT;
    app.activeDocument.activeLayer = layer;
    var appliedFont = applyFont(layer, block.font);
    layer.textItem.contents = String(block.content).replace(/\\n/g, "\\r");
    layer.textItem.size = pxToPoints(app.activeDocument, blockFontPx(docH, block.content, total));
    layer.textItem.position = [Math.round(docW * 0.5), Math.round(docH * y)];
    layer.textItem.color = rgbColor(block.rgb || [0, 0, 0]);
    try {{ layer.textItem.justification = Justification.CENTER; }} catch (e1) {{}}
    appliedFont = applyFont(layer, block.font) || appliedFont;
    fitText(layer, Math.round(docW * 0.5), Math.round(docH * y), Math.round(docW * 0.82), Math.round(docH * (total > 1 ? 0.28 : 0.48)));
    if (block.font && !appliedFont) markFontErrorLayer(layer, block.font);
    checkTextLayerStyle(item, side, block, layer, appliedFont);
    layer.move(group, ElementPlacement.INSIDE);
    return layer;
}}

function orderImagePath(item, side) {{
    return side === "front" ? item.orderFrontImage : item.orderBackImage;
}}

function orderImageRect(item, side) {{
    return side === "front" ? item.orderFrontRect : item.orderBackRect;
}}

function moveLayerCenterToRect(layer, rect) {{
    var b = layer.bounds;
    var centerX = (px(b[0]) + px(b[2])) / 2;
    var centerY = (px(b[1]) + px(b[3])) / 2;
    layer.translate(((rect[0] + rect[2]) / 2) - centerX, ((rect[1] + rect[3]) / 2) - centerY);
}}

function addOrderImage(item, side, group, docW, docH) {{
    var imagePath = orderImagePath(item, side);
    if (!imagePath) return null;
    var rectNorm = orderImageRect(item, side) || [0, 0, 1, 1];
    var rect = [
        Math.round(rectNorm[0] * docW),
        Math.round(rectNorm[1] * docH),
        Math.round(rectNorm[2] * docW),
        Math.round(rectNorm[3] * docH)
    ];
    var layer = placeFile(imagePath);
    moveLayerCenterToRect(layer, rect);
    layer.move(group, ElementPlacement.INSIDE);
    return layer;
}}

function generatedLayerName(row, side, suffix) {{
    var sideKey = side === "front" ? "F" : "B";
    if (suffix === "GROUP") return row + "_" + sideKey;
    return "BATCH_ROW" + row + "_" + sideKey + "_" + suffix;
}}

function addSide(item, side, imagePath, blocks, docW, docH) {{
    removeGeneratedGroupByName(app.activeDocument, generatedLayerName(item.row, side, "GROUP"));
    var group = app.activeDocument.layerSets.add();
    group.name = generatedLayerName(item.row, side, "GROUP");
    var bg = placeFile(imagePath);
    fitLayerToRect(bg, [0, 0, docW, docH]);
    bg.move(group, ElementPlacement.INSIDE);
    addOrderImage(item, side, group, docW, docH);
    for (var i = 0; i < blocks.length; i++) addTextBlock(item, blocks[i], side, i, blocks.length, group, docW, docH);
    group.visible = false;
    return group;
}}

function exportPng(doc, path) {{
    var file = new File(path);
    var opts = new ExportOptionsSaveForWeb();
    opts.format = SaveDocumentType.PNG;
    opts.PNG8 = false;
    opts.transparency = true;
    opts.interlaced = false;
    opts.quality = 100;
    doc.exportDocument(file, ExportType.SAVEFORWEB, opts);
}}

function normalizedPath(path) {{
    return String(path || "").replace(/\\\\/g, "/").toLowerCase();
}}

function activateTemplateDocument() {{
    if (!psdTemplate) {{
        if (app.documents.length < 1) throw new Error("No Photoshop document is open.");
        return app.activeDocument;
    }}
    var target = normalizedPath(new File(psdTemplate).fsName);
    for (var i = 0; i < app.documents.length; i++) {{
        var candidate = app.documents[i];
        try {{
            if (normalizedPath(candidate.fullName.fsName) === target) {{
                app.activeDocument = candidate;
                return candidate;
            }}
        }} catch (e) {{}}
    }}
    var file = new File(psdTemplate);
    if (!file.exists) throw new Error("PSD template not found: " + psdTemplate);
    return app.open(file);
}}

try {{
    app.preferences.rulerUnits = Units.PIXELS;
    var doc = activateTemplateDocument();
    var docW = px(doc.width), docH = px(doc.height);
    hideBatchLayers(doc);
    var groups = [];
    for (var i = 0; i < items.length; i++) {{
        var item = items[i];
        var front = addSide(item, "front", item.frontImage, item.frontBlocks || [], docW, docH);
        var back = addSide(item, "back", item.backImage, item.backBlocks || [], docW, docH);
        groups.push(front); groups.push(back);
        front.visible = true;
        exportPng(doc, item.frontPreview);
        front.visible = false;
        back.visible = true;
        exportPng(doc, item.backPreview);
        back.visible = false;
    }}
    if (shouldFinalize) finalizeGeneratedGroups(doc);
    var resultText = "ok=true\\ncount=" + items.length + "\\nwidth=" + docW + "\\nheight=" + docH + "\\n";
    if (styleWarnings.length) resultText += "styleWarnings=" + styleWarnings.join(" | ") + "\\n";
    if (styleChecks.length) resultText += "styleCheckFailed=" + styleChecks.join(" | ") + "\\n";
    writeResult(resultText);
}} catch (e) {{
    writeResult("ok=false\\nerror=" + String(e) + "\\nline=" + (e.line || "") + "\\n");
}} finally {{
    app.preferences.rulerUnits = oldRulerUnits;
}}
"""
    jsx_path.write_text(jsx, "utf-8")
    jsx_path_vbs = vbs_string(jsx_path)
    vbs = f"""On Error Resume Next
Dim app, fso, jsxPath
jsxPath = {jsx_path_vbs}

Set fso = CreateObject("Scripting.FileSystemObject")
If Not fso.FileExists(jsxPath) Then
  WScript.Echo "ok=false"
  WScript.Echo "error=JSX file not found: " & jsxPath
  WScript.Quit 1
End If

Err.Clear
Set app = CreateObject("Photoshop.Application")
If Err.Number <> 0 Then
  WScript.Echo "ok=false"
  WScript.Echo "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.Quit 1
End If

Err.Clear
app.DoJavaScriptFile jsxPath
If Err.Number <> 0 Then
  WScript.Echo "ok=false"
  WScript.Echo "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.Quit 1
End If
WScript.Echo "done"
"""
    vbs_path.write_text(vbs, "utf-16")
    return manifest_path, jsx_path, vbs_path


def make_overview(items, output_dir):
    previews = []
    for item in items:
        previews.append((f"row {item['row']} front", Path(item["frontPreview"])))
        previews.append((f"row {item['row']} back", Path(item["backPreview"])))
    thumb_w, thumb_h = 260, 160
    label_h, pad, cols = 28, 14, 4
    rows = max(1, (len(previews) + cols - 1) // cols)
    sheet = Image.new("RGB", (cols * (thumb_w + pad) + pad, rows * (thumb_h + label_h + pad) + pad), "white")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("arial.ttf", 13)
    except Exception:
        font = ImageFont.load_default()
    for i, (label, path) in enumerate(previews):
        x = pad + (i % cols) * (thumb_w + pad)
        y = pad + (i // cols) * (thumb_h + label_h + pad)
        if path.exists():
            img = Image.open(path).convert("RGB")
            img.thumbnail((thumb_w, thumb_h), Image.Resampling.LANCZOS)
            sheet.paste(img, (x, y))
            img.close()
        draw.text((x, y + thumb_h + 5), label, fill="black", font=font)
    overview = output_dir / "batch-preview-overview.png"
    sheet.save(overview)
    return overview


def sorted_items(items_by_row):
    return [items_by_row[row] for row in sorted(items_by_row)]


def photoshop_result_path(jsx_path):
    jsx_path = Path(jsx_path)
    return jsx_path.with_name(f"{jsx_path.stem}-result.txt")


def run_photoshop_vbs(vbs_path, jsx_path, attempts=1, retry_delay=1.5):
    result_path = photoshop_result_path(jsx_path)
    last_proc = None
    last_result = ""
    for attempt in range(1, max(1, attempts) + 1):
        if result_path.exists():
            result_path.unlink()
        last_proc = subprocess.run(
            ["cscript", "//nologo", str(vbs_path)],
            check=False,
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
        )
        if result_path.exists():
            last_result = result_path.read_text("utf-8", errors="replace")
        ok = last_proc.returncode == 0 and "ok=true" in last_result
        if ok:
            return last_proc, last_result
        if attempt < attempts:
            print(f"Photoshop script retry {attempt + 1}/{attempts}: {Path(jsx_path).name}", flush=True)
            time.sleep(retry_delay)
    return last_proc, last_result


def run_photoshop_batch(batch_items, all_items, output_dir, psd_template, batch_index):
    row_label = ",".join(str(item["row"]) for item in batch_items)
    print(f"Generating Photoshop script: batch {batch_index}, {len(batch_items)} rows ({row_label})", flush=True)
    manifest_path, jsx_path, vbs_path = write_photoshop_scripts(
        batch_items,
        output_dir,
        psd_template=psd_template,
        script_name=f"batch_place_order_cards_{batch_index:03d}",
        manifest_items=all_items,
    )
    print(f"Running Photoshop script: batch {batch_index}, {len(batch_items)} rows", flush=True)
    ps_proc, result_text = run_photoshop_vbs(vbs_path, jsx_path, attempts=1)
    if ps_proc.stdout.strip():
        print(ps_proc.stdout.strip())
    if ps_proc.stderr.strip():
        print(ps_proc.stderr.strip(), file=sys.stderr)
    if result_text.strip():
        print(result_text.strip())
    if ps_proc.returncode != 0 or "ok=true" not in result_text:
        print(f"photoshop script failed: batch {batch_index}, exit {ps_proc.returncode}", file=sys.stderr)
    return {
        "batch": batch_index,
        "rows": [item["row"] for item in batch_items],
        "manifest": str(manifest_path),
        "photoshopScript": str(jsx_path),
        "exitCode": ps_proc.returncode,
    }


def run_photoshop_finalize(output_dir, psd_template):
    print("Finalizing Photoshop layer order after all batches", flush=True)
    manifest_path, jsx_path, vbs_path = write_photoshop_scripts(
        [],
        output_dir,
        psd_template=psd_template,
        script_name="batch_finalize_order_cards",
        manifest_items=None,
        finalize=True,
        write_manifest=False,
    )
    ps_proc, result_text = run_photoshop_vbs(vbs_path, jsx_path, attempts=3)
    if ps_proc.stdout.strip():
        print(ps_proc.stdout.strip())
    if ps_proc.stderr.strip():
        print(ps_proc.stderr.strip(), file=sys.stderr)
    if result_text.strip():
        print(result_text.strip())
    if ps_proc.returncode != 0 or "ok=true" not in result_text:
        print(f"photoshop finalize failed: exit {ps_proc.returncode}", file=sys.stderr)
    return {
        "manifest": str(manifest_path),
        "photoshopScript": str(jsx_path),
        "exitCode": ps_proc.returncode,
    }


def match_row_for_batch(workbook, template_root, row_number, output_dir, args, overrides):
    print(f"Matching row {row_number}: extracting preview and finding assets", flush=True)
    similarity_weights = {
        "full": args.similarity_full,
        "border": args.similarity_border,
        "center": args.similarity_center,
    }
    item = match_row(
        workbook,
        template_root,
        row_number,
        output_dir,
        refresh_cache=args.refresh_cache,
        override=overrides.get(str(row_number)) or overrides.get(row_number),
        global_fallback=args.global_fallback,
        exclude_paths=args.exclude_paths,
        similarity_weights=similarity_weights,
        high_accuracy=args.high_accuracy_match,
    )
    print(f"Matched row {row_number}: {Path(item['bestFront']['path']).name} / {Path(item['bestBack']['path']).name}", flush=True)
    return item


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workbook")
    parser.add_argument("--order-id", default=os.environ.get("CARD_MAKER_ORDER_ID", ""))
    parser.add_argument("--template-root", default=DEFAULT_TEMPLATE_ROOT)
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--start-row", type=int, default=2)
    parser.add_argument("--end-row", type=int, default=0)
    parser.add_argument("--rows", default="")
    parser.add_argument("--override-json", default="")
    parser.add_argument("--global-fallback", action="store_true")
    parser.add_argument("--psd-template", default="")
    parser.add_argument("--exclude-paths", default="")
    parser.add_argument("--refresh-cache", action="store_true")
    parser.add_argument("--skip-photoshop", action="store_true")
    parser.add_argument("--match-workers", type=int, default=DEFAULT_MATCH_WORKERS)
    parser.add_argument("--photoshop-batch-size", type=int, default=DEFAULT_PHOTOSHOP_BATCH_SIZE)
    parser.add_argument("--similarity-full", type=float, default=DEFAULT_SIMILARITY_WEIGHTS["full"])
    parser.add_argument("--similarity-border", type=float, default=DEFAULT_SIMILARITY_WEIGHTS["border"])
    parser.add_argument("--similarity-center", type=float, default=DEFAULT_SIMILARITY_WEIGHTS["center"])
    parser.add_argument("--high-accuracy-match", action="store_true")
    args = parser.parse_args()
    args.similarity_weights = normalize_similarity_weights(
        full=args.similarity_full,
        border=args.similarity_border,
        center=args.similarity_center,
    )

    workbook = Path(args.workbook) if args.workbook else find_workbook(args.order_id)
    output_dir = Path(args.output_dir)
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    template_root = args.template_root
    if args.rows.strip():
        rows = [int(part.strip()) for part in args.rows.split(",") if part.strip()]
    else:
        rows = active_rows(workbook, args.start_row, args.end_row)
    overrides = {}
    if args.override_json:
        overrides = json.loads(Path(args.override_json).read_text("utf-8"))

    items_by_row = {}
    failures = []
    photoshop_batches = []
    pending_photoshop = []
    batch_index = 0
    batch_size = max(1, int(args.photoshop_batch_size or DEFAULT_PHOTOSHOP_BATCH_SIZE))
    max_workers = max(1, int(args.match_workers or DEFAULT_MATCH_WORKERS))
    if args.refresh_cache:
        max_workers = 1
        print("Refresh cache enabled: match workers set to 1", flush=True)
    print(
        "Match workers: "
        f"{max_workers}, Photoshop batch size: {batch_size}, rows: {len(rows)}, "
        "similarity weights "
        f"full={args.similarity_weights['full']:.2f} "
        f"border={args.similarity_weights['border']:.2f} "
        f"center={args.similarity_weights['center']:.2f}",
        flush=True,
    )

    def flush_photoshop_batch(force=False):
        nonlocal batch_index, pending_photoshop
        if args.skip_photoshop or not pending_photoshop:
            return
        if not force and len(pending_photoshop) < batch_size:
            return
        batch_index += 1
        batch_items = pending_photoshop[:batch_size] if not force else list(pending_photoshop)
        pending_photoshop = pending_photoshop[len(batch_items):]
        photoshop_batches.append(run_photoshop_batch(
            batch_items,
            sorted_items(items_by_row),
            output_dir,
            args.psd_template,
            batch_index,
        ))

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(match_row_for_batch, workbook, template_root, row_number, output_dir, args, overrides): row_number
            for row_number in rows
        }
        for future in as_completed(futures):
            row_number = futures[future]
            try:
                item = future.result()
                items_by_row[row_number] = item
                pending_photoshop.append(item)
                flush_photoshop_batch()
            except Exception as exc:
                trace = traceback.format_exc()
                failures.append({"row": row_number, "error": str(exc), "traceback": trace})
                print(f"failed row {row_number}: {exc}", file=sys.stderr)
                print(trace, file=sys.stderr)

    flush_photoshop_batch(force=True)
    photoshop_finalize = None
    if not args.skip_photoshop and photoshop_batches:
        photoshop_finalize = run_photoshop_finalize(output_dir, args.psd_template)
    items = sorted_items(items_by_row)
    manifest_path = output_dir / "batch-manifest.json"
    manifest_path.write_text(json.dumps(items, ensure_ascii=False, indent=2), "utf-8")
    jsx_path = Path(photoshop_batches[-1]["photoshopScript"]) if photoshop_batches else output_dir / "batch_place_order_cards.jsx"

    summary = {
        "workbook": str(workbook),
        "templateRoot": str(template_root),
        "excludePaths": str(args.exclude_paths),
        "outputDir": str(output_dir),
        "processed": len(items),
        "failures": failures,
        "photoshopBatches": photoshop_batches,
        "photoshopFinalize": photoshop_finalize,
        "similarityWeights": args.similarity_weights,
        "manifest": str(manifest_path),
        "photoshopScript": str(jsx_path),
    }
    summary_path = output_dir / "batch-summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
    print(f"batch complete: {len(items)} rows, failures {len(failures)}, output {output_dir}")


if __name__ == "__main__":
    main()
