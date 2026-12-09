"""Pure-Python reader for OHM_Modules.xlsx (no Django imports, so it can be tested on its own).

Source-of-truth rules
  * Module Overview  -> modules (name, phase, complexity, tech stack)
  * Feature List     -> master list of features; owns priority / complexity / status
  * Detail sheets    -> enrich the same (module, feature_id) with notes, group,
                        regulations and tech/integration, and supply a cleaner name
  * Integration Map  -> integrations
"""
import re
from openpyxl import load_workbook

FEATURE_ID_RE = re.compile(r"^[A-Z]{2,5}-\d{1,3}$")

# detail sheet title keyword -> module number
DETAIL_SHEETS = {
    "CRM Module": 14,
    "Compliance Module": 15,
    "Payment Tracking": 19,
    "Attendance Mgmt": 17,
    "Payroll Mgmt": 18,
    "Employee Health Mgmt": 21,
    "Medicine Tracking": 22,
}

NAME_HEADERS = {"feature description", "feature name", "feature"}
NOTES_HEADERS = {"sub-features / notes", "description / sub-features", "clinical notes"}
REG_HEADERS = {"regulation(s) covered"}
TECH_HEADERS = {"tech / tool", "tech / integration", "integration / api", "regulatory / standard"}


def _s(v):
    if v is None:
        return ""
    return str(v).strip()


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _clean_group(text):
    return re.sub(r"^[\s▸★]+", "", text).strip()


def _find_sheet(wb, keyword):
    for ws in wb.worksheets:
        if keyword.lower() in ws.title.lower():
            return ws
    raise KeyError(f"Sheet containing '{keyword}' not found; sheets: {wb.sheetnames}")


def parse_modules(wb):
    ws = _find_sheet(wb, "Module Overview")
    out = []
    for row in ws.iter_rows(values_only=True):
        no = _int(row[1]) if len(row) > 1 else None
        if no is None or not _s(row[2]):
            continue
        name = _s(row[2])
        out.append({
            "module_no": no,
            "name": name.replace("★", "").strip(),
            "is_new": "★" in name,
            "complexity": _s(row[7]),
            "tech_stack": _s(row[8]),
            "phase": _int(_s(row[9]).replace("Phase", "")),
        })
    return out


def parse_master_features(wb):
    ws = _find_sheet(wb, "Feature List")
    out = []
    order = 0
    for row in ws.iter_rows(values_only=True):
        mod_no = _int(row[1]) if len(row) > 1 else None
        desc = _s(row[3]) if len(row) > 3 else ""
        if mod_no is None or not desc:
            continue  # title, header and "MODULE n:" banner rows
        order += 1
        out.append({
            "module_no": mod_no,
            "feature_id": _s(row[4]) or None,   # one row in the sheet has no ID
            "name": desc,
            "priority": _s(row[5]),
            "complexity": _s(row[6]),
            "status": _s(row[7]) or "Planned",
            "tech_integration": _s(row[8]) if len(row) > 8 else "",
            "sort_order": order,
        })
    return out


def parse_detail_sheet(ws):
    """Returns {feature_id: {...}} for one detail sheet, tracking the section banner rows."""
    header = None
    cols = {}
    group = ""
    out = {}
    for row in ws.iter_rows(values_only=True):
        cells = [_s(c) for c in row]
        if header is None:
            if "Feature ID" in cells:
                header = [c.lower() for c in cells]
                fid = header.index("feature id")
                cols = {"fid": fid}
                for i, h in enumerate(header):
                    if h in NAME_HEADERS: cols["name"] = i
                    elif h in NOTES_HEADERS: cols["notes"] = i
                    elif h in REG_HEADERS: cols["reg"] = i
                    elif h in TECH_HEADERS: cols["tech"] = i
                    elif h == "priority": cols["priority"] = i
                    elif h == "complexity": cols["complexity"] = i
                    elif h == "status": cols["status"] = i
            continue
        fid = cells[cols["fid"]]
        if not FEATURE_ID_RE.match(fid):
            first = next((c for c in cells if c), "")
            if first and not first.isdigit():
                group = _clean_group(first)  # section banner such as "▸ WELLNESS & PREVENTIVE HEALTH"
            continue
        get = lambda k: cells[cols[k]] if k in cols else ""
        out[fid] = {
            "group": group,
            "name": get("name"),
            "notes": get("notes"),
            "regulations": get("reg"),
            "tech_integration": get("tech"),
        }
    return out


def parse_integrations(wb):
    ws = _find_sheet(wb, "Integration Map")
    out = []
    for row in ws.iter_rows(values_only=True):
        no = _int(row[0])
        if no is None or not _s(row[1]):
            continue
        out.append({
            "sort_order": no,
            "name": _s(row[1]),
            "integration_type": _s(row[2]),
            "purpose": _s(row[3]),
            "used_in": _s(row[4]),
            "protocol": _s(row[5]),
            "status": _s(row[6]) or "Planned",
        })
    return out


def load_modules_workbook(path):
    wb = load_workbook(path, read_only=True, data_only=True)
    modules = parse_modules(wb)
    features = parse_master_features(wb)

    details = {}
    for keyword, mod_no in DETAIL_SHEETS.items():
        for fid, d in parse_detail_sheet(_find_sheet(wb, keyword)).items():
            details[(mod_no, fid)] = d

    unmatched = set(details)
    for f in features:
        d = details.get((f["module_no"], f["feature_id"]))
        f.update({"group": "", "notes": "", "regulations": ""})
        if d:
            unmatched.discard((f["module_no"], f["feature_id"]))
            f["group"], f["notes"], f["regulations"] = d["group"], d["notes"], d["regulations"]
            f["name"] = d["name"] or f["name"]
            f["tech_integration"] = d["tech_integration"] or f["tech_integration"]

    return {
        "modules": modules,
        "features": features,
        "integrations": parse_integrations(wb),
        "detail_rows_without_master": sorted(unmatched),
    }
