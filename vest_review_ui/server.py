#!/usr/bin/env python3
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import webbrowser
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import xml.etree.ElementTree as ET

try:
    from PIL import Image
except Exception:
    Image = None


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
EXTRACTED_DIR = APP_DIR / "extracted"
GENERATED_DIR = APP_DIR / "generated"
DEFAULT_ORDER_DIR = Path(os.environ.get("VEST_ORDER_DIR", str(APP_DIR)))
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "relpkg": "http://schemas.openxmlformats.org/package/2006/relationships",
    "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}

PARTS = [
    {"key": "chest", "label": "胸部", "slot": 1, "groupId": 1, "placement": "top", "placementLabel": "模板最上面"},
    {"key": "back", "label": "背部", "slot": 2, "groupId": 2, "placement": "middle", "placementLabel": "模板中间"},
    {"key": "waist", "label": "腰部", "slot": 3, "groupId": 3, "placement": "bottom", "placementLabel": "模板最下面"},
]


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


def jsx_string(value):
    return json.dumps(str(value or ""), ensure_ascii=False)


def js_data(value):
    return json.dumps(value, ensure_ascii=False)


def file_url(path):
    if not path:
        return ""
    return "/file?path=" + str(Path(path)).replace("\\", "/")


def col_to_num(col):
    value = 0
    for char in col:
        value = value * 26 + ord(char) - 64
    return value


def col_name(num):
    value = ""
    while num:
        num, rem = divmod(num - 1, 26)
        value = chr(65 + rem) + value
    return value


def cell_rc(ref):
    match = re.match(r"([A-Z]+)(\d+)", ref)
    if not match:
        return 0, 0
    return int(match.group(2)), col_to_num(match.group(1))


def read_shared_strings(zf):
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    strings = []
    for item in root.findall("main:si", NS):
        strings.append("".join(t.text or "" for t in item.findall(".//main:t", NS)))
    return strings


def cell_value(cell, shared_strings):
    cell_type = cell.attrib.get("t")
    if cell_type == "s":
        value = cell.find("main:v", NS)
        if value is None or value.text is None:
            return ""
        return shared_strings[int(value.text)]
    if cell_type == "inlineStr":
        return "".join(t.text or "" for t in cell.findall(".//main:t", NS))
    value = cell.find("main:v", NS)
    return value.text if value is not None and value.text is not None else ""


def first_sheet_path(zf):
    workbook = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rid_to_target = {
        rel.attrib["Id"]: rel.attrib["Target"]
        for rel in rels.findall("relpkg:Relationship", NS)
    }
    sheet = workbook.find(".//main:sheet", NS)
    if sheet is None:
        raise ValueError("订单表没有工作表")
    rid = sheet.attrib["{" + NS["r"] + "}id"]
    target = rid_to_target[rid]
    return target if target.startswith("xl/") else "xl/" + target


def read_sheet_rows(zf, sheet_path):
    shared_strings = read_shared_strings(zf)
    root = ET.fromstring(zf.read(sheet_path))
    rows = []
    max_col = 0
    dimension = root.find("main:dimension", NS)
    for row in root.findall(".//main:sheetData/main:row", NS):
        row_number = int(row.attrib["r"])
        values = {}
        for cell in row.findall("main:c", NS):
            _, col = cell_rc(cell.attrib.get("r", ""))
            if not col:
                continue
            max_col = max(max_col, col)
            value = cell_value(cell, shared_strings)
            if value not in ("", None):
                values[col] = value
        if values:
            rows.append((row_number, values))
    return {
        "rows": rows,
        "maxCol": max_col,
        "dimension": dimension.attrib.get("ref", "") if dimension is not None else "",
    }


def sheet_relationship_path(sheet_path):
    path = Path(sheet_path)
    return str(path.parent / "_rels" / (path.name + ".rels")).replace("\\", "/")


def resolve_xl_target(base_path, target):
    if target.startswith("/"):
        return target.lstrip("/")
    if target.startswith("../"):
        return "xl/" + target[3:]
    if target.startswith("xl/"):
        return target
    return str(Path(base_path).parent / target).replace("\\", "/")


def image_dimensions(data):
    if Image is None:
        return {}
    try:
        with Image.open(io.BytesIO(data)) as img:
            return {"width": img.width, "height": img.height, "mode": img.mode}
    except Exception:
        return {}


def extract_preview_images(zf, sheet_path, workbook_path, rows_by_number):
    rel_path = sheet_relationship_path(sheet_path)
    if rel_path not in zf.namelist():
        return {}
    sheet_rels = ET.fromstring(zf.read(rel_path))
    drawing_path = ""
    for rel in sheet_rels.findall("relpkg:Relationship", NS):
        if "drawing" in rel.attrib.get("Type", ""):
            drawing_path = resolve_xl_target(sheet_path, rel.attrib["Target"])
            break
    if not drawing_path:
        return {}

    drawing_rels_path = str(Path(drawing_path).parent / "_rels" / (Path(drawing_path).name + ".rels")).replace("\\", "/")
    drawing_root = ET.fromstring(zf.read(drawing_path))
    drawing_rels = ET.fromstring(zf.read(drawing_rels_path))
    rid_to_target = {
        rel.attrib["Id"]: rel.attrib["Target"]
        for rel in drawing_rels.findall("relpkg:Relationship", NS)
    }

    workbook_key = hashlib.md5(str(workbook_path).encode("utf-8")).hexdigest()[:10]
    out_dir = EXTRACTED_DIR / workbook_key
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    previews = {}
    for anchor in list(drawing_root):
        tag = anchor.tag.split("}")[-1]
        if tag not in {"twoCellAnchor", "oneCellAnchor"}:
            continue
        start = anchor.find("xdr:from", NS)
        pic = anchor.find("xdr:pic", NS)
        if start is None or pic is None:
            continue
        row_number = int(start.find("xdr:row", NS).text) + 1
        col_number = int(start.find("xdr:col", NS).text) + 1
        blip = pic.find(".//a:blip", NS)
        if blip is None:
            continue
        rid = blip.attrib.get("{" + NS["r"] + "}embed")
        media_path = resolve_xl_target(drawing_path, rid_to_target.get(rid, ""))
        if not media_path or media_path not in zf.namelist():
            continue
        data = zf.read(media_path)
        ext = Path(media_path).suffix.lower() or ".jpg"
        order_seq = safe_name(str(rows_by_number.get(row_number, {}).get(7, "")) or f"row{row_number}")
        out_path = out_dir / f"row{row_number:04d}_{order_seq}{ext}"
        out_path.write_bytes(data)
        previews[row_number] = {
            "path": str(out_path),
            "url": file_url(out_path),
            "column": col_name(col_number),
            "media": media_path,
            "size": len(data),
            **image_dimensions(data),
        }
    return previews


def safe_name(value):
    text = str(value or "").strip()
    text = re.sub(r'[<>:"/\\|?*\s]+', "_", text)
    return text[:120] or "item"


def normalize_hex_color(value):
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.search(r"#([0-9a-fA-F]{6})", text)
    if match:
        return "#" + match.group(1).lower()
    match = re.search(r"(?<![0-9a-fA-F])([0-9a-fA-F]{6})(?![0-9a-fA-F])", text)
    if match:
        return "#" + match.group(1).lower()
    names = {
        "black": "#000000",
        "schwarz": "#000000",
        "nero": "#000000",
        "noir": "#000000",
        "white": "#ffffff",
        "weiss": "#ffffff",
        "weiß": "#ffffff",
        "rosa": "#ff66c4",
        "red": "#ff3131",
        "darkgreen": "#007749",
    }
    lowered = re.sub(r"\s+", "", text.lower())
    for key, color in names.items():
        if key in lowered:
            return color
    return ""


def script_color_hex(value):
    text = str(value or "").strip()
    if not text:
        return ""
    hex_only = re.sub(r"[^0-9a-fA-F]", "", text)
    if len(hex_only) >= 6:
        return "#" + hex_only[-6:].lower()
    return ""


def script_box_limits(size_tag, group_id):
    size = str(size_tag or "").strip().upper()
    large_sizes = {"3XL", "4XL", "5XL"}
    if group_id == 1:
        max_w = 10
        if size == "XL":
            max_w = 11
        elif size == "2XL":
            max_w = 13.5
        elif size == "3XL":
            max_w = 12
        elif size in {"4XL", "5XL"}:
            max_w = 15
        return {"maxWidthCm": max_w, "maxHeightCm": 10}
    if group_id == 2:
        if size == "S":
            return {"maxWidthCm": 22.5, "maxHeightCm": 25}
        if size == "M":
            return {"maxWidthCm": 24.5, "maxHeightCm": 26}
        if size in {"L", "XL"}:
            return {"maxWidthCm": 26.5, "maxHeightCm": 28}
        if size == "2XL":
            return {"maxWidthCm": 31, "maxHeightCm": 30}
        if size in large_sizes:
            return {"maxWidthCm": 34, "maxHeightCm": 30}
        return {"maxWidthCm": 26, "maxHeightCm": 28}
    if group_id == 3:
        return {"maxWidthCm": 35, "maxHeightCm": 6}
    return {"maxWidthCm": 0, "maxHeightCm": 0}


def has_value(block):
    return any(str(block.get(key, "")).strip() for key in ("text", "font", "color", "icon", "note"))


def risk_tags(remark, art_remark, attachments):
    text = f"{remark or ''} {art_remark or ''}"
    tags = []
    if "不要去背景" in text or "不用去背景" in text:
        tags.append("不要去背景")
    elif "去背景" in text:
        tags.append("去背景")
    checks = [
        ("存在历史订单", "历史订单"),
        ("历史订单", "历史订单"),
        ("参考", "参考订单"),
        ("相近字体", "相近字体"),
        ("一起发", "合并发货"),
    ]
    for needle, label in checks:
        if needle in text and label not in tags:
            tags.append(label)
    if not attachments:
        tags.append("无同目录图片")
    return tags


def list_directory_images(order_dir):
    images = []
    for path in sorted(Path(order_dir).iterdir()):
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
            continue
        match = re.match(r"(.+?)_(.+?)_(\d+)\.[^.]+$", path.name)
        data = path.read_bytes()
        item = {
            "fileName": path.name,
            "path": str(path),
            "url": file_url(path),
            "size": path.stat().st_size,
            "md5": hashlib.md5(data).hexdigest(),
            "seq": match.group(1) if match else "",
            "orderId": match.group(2) if match else "",
            "index": int(match.group(3)) if match else None,
        }
        item.update(image_dimensions(data))
        images.append(item)
    return images


def build_orders(workbook_path, start_row=2, end_row=0):
    workbook = Path(workbook_path)
    if not workbook.exists():
        raise FileNotFoundError(f"找不到订单表：{workbook}")
    order_dir = workbook.parent
    directory_images = list_directory_images(order_dir)
    images_by_seq = {}
    for image in directory_images:
        images_by_seq.setdefault(image["seq"], []).append(image)

    with zipfile.ZipFile(workbook) as zf:
        sheet_path = first_sheet_path(zf)
        sheet = read_sheet_rows(zf, sheet_path)
        if not sheet["rows"]:
            raise ValueError("订单表为空")
        header = sheet["rows"][0][1]
        rows_by_number = {row_number: values for row_number, values in sheet["rows"]}
        previews = extract_preview_images(zf, sheet_path, workbook, rows_by_number)

    orders = []
    header_pairs = [{"column": col_name(col), "index": col, "name": header.get(col, "")} for col in range(1, sheet["maxCol"] + 1)]
    for row_number, values in sheet["rows"][1:]:
        if row_number < int(start_row or 2):
            continue
        if int(end_row or 0) and row_number > int(end_row):
            continue
        seq = str(values.get(7, "")).strip()
        attachments = images_by_seq.get(seq, [])
        parts = {}
        last_font = ""
        last_color = "#000000"
        for part in PARTS:
            slot = part["slot"]
            base_col = 12 + (slot - 1) * 6
            color = str(values.get(base_col + 3, "")).strip()
            text = str(values.get(base_col + 1, "")).strip()
            font = str(values.get(base_col + 2, "")).strip()
            effective_font = ""
            effective_color = ""
            if text:
                effective_font = font or last_font
                if font:
                    last_font = font
                parsed_script_color = script_color_hex(color)
                effective_color = parsed_script_color or last_color
                if parsed_script_color:
                    last_color = parsed_script_color
            parts[part["key"]] = {
                "label": part["label"],
                "slot": slot,
                "groupId": part["groupId"],
                "placement": part["placement"],
                "placementLabel": part["placementLabel"],
                "text": text,
                "font": font,
                "effectiveFont": effective_font,
                "color": color,
                "colorHex": normalize_hex_color(color),
                "effectiveColorHex": effective_color,
                "icon": str(values.get(base_col + 4, "")).strip(),
                "note": str(values.get(base_col + 5, "")).strip(),
                "boxLimit": script_box_limits(values.get(5, ""), part["groupId"]),
            }
        remark = str(values.get(10, "")).strip()
        art_remark = str(values.get(11, "")).strip()
        order = {
            "excelRow": row_number,
            "sales": str(values.get(1, "")).strip(),
            "product": str(values.get(2, "")).strip(),
            "spec": str(values.get(3, "")).strip(),
            "vestColor": str(values.get(4, "")).strip(),
            "size": str(values.get(5, "")).strip(),
            "style": str(values.get(6, "")).strip(),
            "orderSeq": seq,
            "orderId": str(values.get(8, "")).strip(),
            "quantity": int(float(values.get(9, "0") or 0)),
            "remark": remark,
            "artRemark": art_remark,
            "parts": parts,
            "activeParts": [key for key, block in parts.items() if has_value(block)],
            "preview": previews.get(row_number, {}),
            "attachments": attachments,
            "riskTags": risk_tags(remark, art_remark, attachments),
        }
        orders.append(order)

    stats = summarize_orders(orders, directory_images, sheet, workbook)
    return {
        "workbook": str(workbook),
        "orderDir": str(order_dir),
        "parsedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        "headers": header_pairs,
        "parts": PARTS,
        "layoutRules": {
            "sourceScript": os.environ.get("VEST_SOURCE_SCRIPT", ""),
            "mapping": "内容1=胸部/模板最上面，内容2=背部/模板中间，内容3=腰部/模板最下面",
            "gapCm": 1.0,
            "baseFontPt": 50,
            "shortTextTightLeadingMaxChars": 8,
            "fontAndColorInheritance": "仅内容非空的组参与继承；空字体继承上一组字体，空/无效颜色继承上一组颜色，默认黑色。",
        },
        "orders": orders,
        "images": directory_images,
        "stats": stats,
    }


def summarize_orders(orders, directory_images, sheet, workbook):
    def count_by(key):
        result = {}
        for order in orders:
            value = order.get(key) or "空"
            result[value] = result.get(value, 0) + 1
        return result

    part_counts = {}
    for part in PARTS:
        key = part["key"]
        part_counts[key] = {
            "label": part["label"],
            "rowsWithAny": sum(1 for order in orders if has_value(order["parts"][key])),
            "rowsWithText": sum(1 for order in orders if order["parts"][key]["text"]),
        }

    return {
        "dimension": sheet["dimension"],
        "maxCol": sheet["maxCol"],
        "rowCount": len(orders),
        "totalQuantity": sum(order["quantity"] for order in orders),
        "previewCount": sum(1 for order in orders if order.get("preview")),
        "attachmentCount": len(directory_images),
        "ordersWithAttachments": sum(1 for order in orders if order["attachments"]),
        "ordersWithoutAttachments": sum(1 for order in orders if not order["attachments"]),
        "vestColors": count_by("vestColor"),
        "sizes": count_by("size"),
        "partCounts": part_counts,
        "workbookName": Path(workbook).name,
    }


def write_photoshop_runner_vbs():
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    path = GENERATED_DIR / "run_photoshop_jsx.vbs"
    path.write_text(
        r'''
On Error Resume Next
Dim app, jsxPath
jsxPath = WScript.Arguments.Item(0)
Err.Clear
Set app = CreateObject("Photoshop.Application")
If Err.Number <> 0 Then
  WScript.Echo "ok=false"
  WScript.Echo "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.Quit 1
End If
app.Visible = True
Err.Clear
app.DoJavaScriptFile jsxPath
If Err.Number <> 0 Then
  WScript.Echo "ok=false"
  WScript.Echo "error=" & Replace(Err.Description, vbCrLf, " ")
  WScript.Quit 1
Else
  WScript.Echo "ok=true"
End If
'''.lstrip(),
        "utf-8",
    )
    return path


def probe_photoshop(psd_template="", launch=False):
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    vbs_path = GENERATED_DIR / "probe_photoshop.vbs"
    psd_template = str(psd_template or "")
    template_exists = bool(psd_template and Path(psd_template).exists())
    vbs_path.write_text(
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
'''.lstrip(),
        "utf-8",
    )
    args = ["cscript", "//nologo", str(vbs_path), "1" if launch else "0"]
    if psd_template:
        args.append(psd_template)
    proc = subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    values = {}
    for line in (proc.stdout or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    data = {
        "ok": values.get("ok", "").lower() == "true",
        "running": values.get("running", "").lower() == "true",
        "documentCount": int(values.get("documents", "0") or 0),
        "activeName": values.get("activeName", ""),
        "activePath": values.get("activePath", ""),
        "templateExists": template_exists if psd_template else None,
        "templateOpen": values.get("templateOpen", "").lower() == "true",
        "templatePath": psd_template,
        "exitCode": proc.returncode,
    }
    if not data["ok"]:
        data["error"] = values.get("error", (proc.stderr or proc.stdout or "Photoshop status failed").strip())
    if psd_template and "templateExists" in values:
        data["templateExists"] = values.get("templateExists", "").lower() == "true"
    return data


def orders_for_rows(workbook, start_row=2, end_row=0, rows=None):
    payload = build_orders(workbook, start_row, end_row)
    selected_rows = {int(row) for row in rows or []}
    if selected_rows:
        payload["orders"] = [order for order in payload["orders"] if int(order["excelRow"]) in selected_rows]
        payload["stats"] = summarize_orders(payload["orders"], payload["images"], {"dimension": payload["stats"]["dimension"], "maxCol": payload["stats"]["maxCol"]}, workbook)
    return payload


def vest_order_js_payload(order):
    return {
        "excelRow": order["excelRow"],
        "orderSeq": order["orderSeq"],
        "orderId": order["orderId"],
        "size": order["size"],
        "quantity": order["quantity"],
        "parts": {
            key: {
                "key": key,
                "label": part["label"],
                "slot": part["slot"],
                "groupId": part["groupId"],
                "text": part["text"],
                "font": part.get("effectiveFont") or part.get("font") or "",
                "colorHex": (part.get("effectiveColorHex") or part.get("colorHex") or "#000000").replace("#", ""),
            }
            for key, part in order["parts"].items()
            if str(part.get("text", "")).strip()
        },
    }


def build_vest_jsx(psd_template, orders, result_path):
    orders_payload = [vest_order_js_payload(order) for order in orders]
    return f'''
#target photoshop
app.displayDialogs = DialogModes.NO;

var PSD_TEMPLATE = {jsx_string(psd_template)};
var RESULT_PATH = {jsx_string(result_path)};
var ORDERS = {js_data(orders_payload)};
var PREFIX = "VEST_ROW";

function writeResult(payload) {{
  var f = new File(RESULT_PATH);
  f.encoding = "UTF-8";
  f.open("w");
  f.write(JSON.stringify(payload, null, 2));
  f.close();
}}

function openOrSelectDocument(path) {{
  if (path) {{
    var file = new File(path);
    if (!file.exists) throw new Error("PSD template does not exist: " + path);
    for (var i = 0; i < app.documents.length; i++) {{
      try {{
        if (String(app.documents[i].fullName.fsName).toLowerCase() === String(file.fsName).toLowerCase()) {{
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

function inArray(arr, val) {{
  for (var i = 0; i < arr.length; i++) if (arr[i] === val) return true;
  return false;
}}

function cleanContent(str) {{
  if (!str) return "";
  return String(str).replace(/^\\s+|\\s+$/g, "").replace(/\\r\\n|\\n/g, "\\r");
}}

function safeLayerName(str) {{
  return String(str || "").replace(/[\\\\\\/\\:\\*\\?\\"\\<\\>\\|]/g, "_").substring(0, 120);
}}

function findFont(rawName) {{
  if (!rawName) return null;
  var cleanInput = String(rawName).toLowerCase().replace(/[\\s\\-\\_]/g, "");
  var fontMap = {{
    "vuthahuong": "vuthahuongbolditalic",
    "varsityteam": "varsityteambold",
    "lucidahandwriting": "lucidahandwritingitalic",
    "merienda": "meriendaregular0wt",
    "aldine401bt": "aldine401btbolda",
    "victorianlet": "victorianletplain",
    "bauerboddee": "bauerboddeeboldital",
    "baloobhai": "baloobhainaregular",
    "billiesignature": "billiesignaturedemo!demo!",
    "amapola": "amapolanormal",
    "baloo": "baloobhainaregular"
  }};
  if (fontMap[cleanInput]) cleanInput = fontMap[cleanInput];
  var allFonts = app.fonts;
  var suffixes = ["regular", "mt", "std", "pro", "ps"];
  for (var k = 0; k < allFonts.length; k++) {{
    var psName = allFonts[k].postScriptName;
    var cleanPSName = psName.toLowerCase().replace(/[\\s\\-\\_]/g, "");
    if (cleanPSName === cleanInput) return psName;
    for (var j = 0; j < suffixes.length; j++) {{
      if (cleanPSName === cleanInput + suffixes[j]) return psName;
    }}
    if (cleanInput.indexOf("regular") > -1) {{
      var noReg = cleanInput.replace("regular", "");
      if (cleanPSName === noReg || cleanPSName === noReg + "mt") return psName;
    }}
  }}
  return null;
}}

function smartResizeCM(layer, groupId, sizeTag) {{
  var maxW = 0, maxH = 0;
  var large = ["3XL", "4XL", "5XL"];
  if (groupId === 1) {{
    maxW = 10; maxH = 10;
    if (sizeTag === "XL") maxW = 11;
    else if (sizeTag === "2XL") maxW = 13.5;
    else if (sizeTag === "3XL") maxW = 12;
    else if (sizeTag === "4XL" || sizeTag === "5XL") maxW = 15;
  }} else if (groupId === 2) {{
    if (sizeTag === "S") {{ maxW = 22.5; maxH = 25; }}
    else if (sizeTag === "M") {{ maxW = 24.5; maxH = 26; }}
    else if (sizeTag === "L" || sizeTag === "XL") {{ maxW = 26.5; maxH = 28; }}
    else if (sizeTag === "2XL") {{ maxW = 31; maxH = 30; }}
    else if (inArray(large, sizeTag)) {{ maxW = 34; maxH = 30; }}
    else {{ maxW = 26; maxH = 28; }}
  }} else if (groupId === 3) {{
    maxW = 35; maxH = 6;
  }}
  if (maxW <= 0 || maxH <= 0) return;
  var b = layer.bounds;
  var curW = b[2].as("cm") - b[0].as("cm");
  var curH = b[3].as("cm") - b[1].as("cm");
  if (curW <= 0 || curH <= 0) return;
  var finalScale = Math.min((maxW / curW) * 100, (maxH / curH) * 100);
  layer.resize(finalScale, finalScale, AnchorPosition.MIDDLECENTER);
}}

function makeColor(hex) {{
  var c = new SolidColor();
  c.rgb.hexValue = String(hex || "000000").replace("#", "").substring(0, 6);
  return c;
}}

function createTextLayer(doc, group, order, part, errors) {{
  var layer = group.artLayers.add();
  layer.kind = LayerKind.TEXT;
  layer.name = "VEST_ROW" + order.excelRow + "_CONTENT" + part.slot + "_" + part.key.toUpperCase();
  var text = layer.textItem;
  text.contents = cleanContent(part.text);
  text.justification = Justification.CENTER;
  text.size = 50;
  var lines = text.contents.split("\\r");
  var maxChars = 0;
  for (var i = 0; i < lines.length; i++) if (lines[i].length > maxChars) maxChars = lines[i].length;
  if (maxChars <= 8) {{
    text.useAutoLeading = false;
    text.leading = 50;
  }} else {{
    text.useAutoLeading = true;
  }}
  if (part.font) {{
    var psFont = findFont(part.font);
    if (psFont) {{
      try {{ text.font = psFont; }} catch (e1) {{ errors.push("字体设置失败: " + part.font + " / " + part.text); }}
    }} else {{
      errors.push("找不到字体: " + part.font + " / " + part.text);
    }}
  }}
  text.color = makeColor(part.colorHex);
  text.position = [UnitValue(0, "cm"), UnitValue(0, "cm")];
  smartResizeCM(layer, part.groupId, String(order.size || "").toUpperCase());
  return layer;
}}

function moveLayerTopLeftTo(layer, leftCm, topCm) {{
  var b = layer.bounds;
  layer.translate(UnitValue(leftCm - b[0].as("cm"), "cm"), UnitValue(topCm - b[1].as("cm"), "cm"));
}}

function layoutLayersLeftAlignedCenterBlock(doc, layers, gapCm) {{
  if (!layers || layers.length === 0) return;
  var oldUnits = app.preferences.rulerUnits;
  app.preferences.rulerUnits = Units.CM;
  try {{
    var docW = doc.width.as("cm");
    var docH = doc.height.as("cm");
    var maxW = 0, totalH = 0, sizes = [];
    for (var i = 0; i < layers.length; i++) {{
      var b = layers[i].bounds;
      var w = b[2].as("cm") - b[0].as("cm");
      var h = b[3].as("cm") - b[1].as("cm");
      if (w < 0) w = 0;
      if (h < 0) h = 0;
      sizes.push({{w: w, h: h}});
      if (w > maxW) maxW = w;
      totalH += h;
    }}
    if (layers.length > 1) totalH += gapCm * (layers.length - 1);
    var left = (docW - maxW) / 2;
    var top = (docH - totalH) / 2;
    for (var j = 0; j < layers.length; j++) {{
      moveLayerTopLeftTo(layers[j], left, top);
      top += sizes[j].h + gapCm;
    }}
  }} finally {{
    app.preferences.rulerUnits = oldUnits;
  }}
}}

function hideExistingVestGroups(doc) {{
  for (var i = 0; i < doc.layerSets.length; i++) {{
    if (String(doc.layerSets[i].name).indexOf(PREFIX) === 0) doc.layerSets[i].visible = false;
  }}
}}

function renderVestBatch() {{
  var doc = openOrSelectDocument(PSD_TEMPLATE);
  app.activeDocument = doc;
  hideExistingVestGroups(doc);
  var errors = [];
  var created = [];
  for (var i = 0; i < ORDERS.length; i++) {{
    var order = ORDERS[i];
    var group = doc.layerSets.add();
    group.name = "VEST_ROW" + order.excelRow + "_" + safeLayerName(order.orderSeq);
    var layers = [];
    var orderedKeys = ["chest", "back", "waist"];
    for (var p = 0; p < orderedKeys.length; p++) {{
      var part = order.parts[orderedKeys[p]];
      if (part && cleanContent(part.text) !== "") {{
        layers.push(createTextLayer(doc, group, order, part, errors));
      }}
    }}
    layoutLayersLeftAlignedCenterBlock(doc, layers, 1.0);
    group.visible = i === ORDERS.length - 1;
    created.push(group.name);
  }}
  app.bringToFront();
  return {{created: created, errors: errors, activeGroup: created.length ? created[created.length - 1] : ""}};
}}

try {{
  var result = renderVestBatch();
  writeResult({{ok: true, created: result.created, errors: result.errors, activeGroup: result.activeGroup, count: ORDERS.length}});
}} catch (err) {{
  writeResult({{ok: false, error: String(err), count: ORDERS.length}});
  throw err;
}}
'''


def run_photoshop_generation(config):
    workbook = config.get("workbook") or str(Path(config.get("orderDir", "")) / "订单信息.xlsx")
    rows = config.get("rows") or []
    payload = orders_for_rows(workbook, config.get("startRow", 2), config.get("endRow", 0), rows)
    orders = [order for order in payload["orders"] if order.get("activeParts")]
    if not orders:
        raise ValueError("没有可发送到 Photoshop 的文字内容")

    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    result_path = GENERATED_DIR / f"vest-result-{stamp}.json"
    jsx_path = GENERATED_DIR / f"vest-run-{stamp}.jsx"
    jsx_path.write_text(build_vest_jsx(config.get("psdTemplate", ""), orders, result_path), "utf-8")
    vbs_path = write_photoshop_runner_vbs()
    proc = subprocess.run(
        ["cscript", "//nologo", str(vbs_path), str(jsx_path)],
        check=False,
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    result = {}
    if result_path.exists():
        try:
            result = json.loads(result_path.read_text("utf-8"))
        except Exception:
            result = {}
    ok = bool(result.get("ok")) and proc.returncode == 0
    return {
        "ok": ok,
        "exitCode": proc.returncode,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "jsxPath": str(jsx_path),
        "resultPath": str(result_path),
        "count": len(orders),
        "rows": [order["excelRow"] for order in orders],
        "photoshop": result,
    }


def default_workbook():
    workbook = DEFAULT_ORDER_DIR / "订单信息.xlsx"
    return str(workbook if workbook.exists() else "")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/defaults":
            return json_response(self, {"orderDir": str(DEFAULT_ORDER_DIR), "workbook": default_workbook(), "psdTemplate": "", "startRow": 2, "endRow": 0})
        if parsed.path == "/api/photoshop/status":
            qs = parse_qs(parsed.query)
            psd_template = unquote(qs.get("psdTemplate", [""])[0])
            launch = qs.get("launch", ["0"])[0] == "1"
            return json_response(self, probe_photoshop(psd_template, launch))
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
                workbook = data.get("workbook") or str(Path(data.get("orderDir", "")) / "订单信息.xlsx")
                payload = build_orders(workbook, data.get("startRow", 2), data.get("endRow", 0))
                return json_response(self, payload)
            if parsed.path == "/api/photoshop/status":
                return json_response(self, probe_photoshop(data.get("psdTemplate", ""), bool(data.get("launch"))))
            if parsed.path == "/api/run":
                return json_response(self, run_photoshop_generation(data))
        except Exception as exc:
            return json_response(self, {"error": str(exc)}, 500)
        return json_response(self, {"error": "not found"}, 404)


def main():
    port = int(os.environ.get("VEST_REVIEW_UI_PORT", "8777"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}"
    print(f"Vest Review UI: {url}")
    if os.environ.get("VEST_REVIEW_OPEN_BROWSER", "1") == "1":
        webbrowser.open(url)
    server.serve_forever()


if __name__ == "__main__":
    main()
