"""
QA Factory Logbook — ระบบจดบันทึกงานประกันคุณภาพ (Quality Assurance) ในโรงงาน
Single-file Flask app  ·  SQLite  ·  Tailwind CSS (CDN)

โมดูล
  1. ปัญหาในไลน์ผลิต (Line Problem)
  2. บันทึก NC Product
  3. ติดตาม NC Product (NC Tracking + บันทึกการติดตาม)
  4. Customer Complaint
  5. ตรวจสอบสินค้า (In-process / Final / OQC) พร้อมคำนวณ Sampling อัตโนมัติ
  6. รับเข้าวัตถุดิบ (IQC) พร้อมคำนวณ Sampling อัตโนมัติ
  7. Supplier Complaint (SCAR)
  8. Sampling Plan (แผนการสุ่มตัวอย่าง) + เครื่องคำนวณ AQL ตาม ISO 2859-1 / ANSI Z1.4

วิธีรัน
  pip install flask
  python app.py            -> เปิด http://127.0.0.1:5000
  python app.py --seed     -> ใส่ข้อมูลตัวอย่างแล้วรัน
"""
import csv
import io
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta

from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, url_for)
from jinja2 import DictLoader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("QA_DB", os.path.join(BASE_DIR, "qa_factory.db"))

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "qa-logbook-change-me")

# =============================================================================
# Sampling Plan — ISO 2859-1 / ANSI Z1.4  (Single sampling, Normal inspection)
# =============================================================================
LEVELS = ["S-1", "S-2", "S-3", "S-4", "I", "II", "III"]
AQLS = ["0.010", "0.015", "0.025", "0.040", "0.065", "0.10", "0.15", "0.25", "0.40",
        "0.65", "1.0", "1.5", "2.5", "4.0", "6.5", "10", "15", "25", "40", "65",
        "100", "150", "250", "400", "650", "1000"]
CODE_LETTERS = "ABCDEFGHJKLMNPQR"
SAMPLE_SIZES = [2, 3, 5, 8, 13, 20, 32, 50, 80, 125, 200, 315, 500, 800, 1250, 2000]
LOT_RANGES = [(2, 8), (9, 15), (16, 25), (26, 50), (51, 90), (91, 150), (151, 280),
              (281, 500), (501, 1200), (1201, 3200), (3201, 10000), (10001, 35000),
              (35001, 150000), (150001, 500000), (500001, None)]
# Table I : sample size code letters  (columns = S-1 S-2 S-3 S-4 I II III)
LETTER_TABLE = ["AAAAAAB", "AAAAABC", "AABBBCD", "ABBCCDE", "BBCCCEF", "BBCDDFG",
                "BCDEEGH", "BCDEFHJ", "CCEFGJK", "CDEGHKL", "CDFGJLM", "CDFHKMN",
                "DEGJLNP", "DEGJMPQ", "DEHKNQR"]
# Table II-A follows a diagonal pattern: cell depends on (row index + AQL index)
_AC_RE = {14: (0, 1), 17: (1, 2), 18: (2, 3), 19: (3, 4), 20: (5, 6), 21: (7, 8),
          22: (10, 11), 23: (14, 15), 24: (21, 22), 25: (30, 31), 26: (44, 45)}


def _cell(r, c):
    """Return (Ac, Re) or 'up' / 'down' for code-letter row r and AQL column c."""
    k = r + c
    if k in _AC_RE and not (k >= 25 and r > 4):
        return _AC_RE[k]
    cell = "down" if (k <= 13 or k == 16) else "up"
    if cell == "up" and r == 0:
        return "down"
    if cell == "down" and r == len(CODE_LETTERS) - 1:
        return (1, 2)
    return cell


def sampling_plan(lot_size, level="II", aql="1.0"):
    try:
        lot = int(float(str(lot_size).replace(",", "")))
    except (TypeError, ValueError):
        return {"error": "กรุณาระบุขนาดล็อต (Lot size) เป็นตัวเลข"}
    if lot < 2:
        return {"error": "ขนาดล็อตต้องมีอย่างน้อย 2 หน่วย"}
    if level not in LEVELS:
        level = "II"
    if aql not in AQLS:
        return {"error": "ค่า AQL ไม่ถูกต้อง"}
    i = next(i for i, (lo, hi) in enumerate(LOT_RANGES) if hi is None or lot <= hi)
    letter = LETTER_TABLE[i][LEVELS.index(level)]
    r, c = CODE_LETTERS.index(letter), AQLS.index(aql)
    cell = _cell(r, c)
    for _ in range(40):
        if isinstance(cell, tuple):
            break
        r = r + 1 if cell == "down" else r - 1
        cell = _cell(r, c)
    ac, re_ = cell
    n = SAMPLE_SIZES[r]
    full = n >= lot
    return {"lot_size": lot, "level": level, "aql": aql, "code_letter": letter,
            "plan_letter": CODE_LETTERS[r], "table_sample_size": n,
            "sample_size": lot if full else n, "ac": ac, "re": re_, "full_inspection": full}


def plan_table(level, aqls):
    """Lot-range table for a saved sampling plan. aqls = [(label, aql), ...]"""
    rows = []
    for lo, hi in LOT_RANGES:
        lot = hi or lo
        cells = []
        for label, a in aqls:
            p = sampling_plan(lot, level, a) if a else None
            cells.append(p)
        rows.append({"range": f"{lo:,} – {hi:,}" if hi else f"{lo:,} ขึ้นไป",
                     "letter": LETTER_TABLE[LOT_RANGES.index((lo, hi))][LEVELS.index(level)],
                     "cells": cells})
    return rows


# =============================================================================
# Module definitions (generic CRUD engine)
# =============================================================================
def F(name, label, type="text", options=None, required=False, full=False, col=False,
      help=None, blank=None, default=None, badge=False):
    if type == "aql":
        options = AQLS
    elif type == "level":
        options = LEVELS
    opts = list(options or [])
    if blank is not None:
        opts = [""] + opts
    return {"name": name, "label": label, "type": type, "options": opts, "required": required,
            "full": full or type == "textarea", "col": col, "help": help, "blank": blank,
            "default": default, "badge": badge}


SEV = ["Low", "Medium", "High", "Critical"]
MODULES = {}


def module(key, **kw):
    kw["key"] = key
    MODULES[key] = kw


module("line-issues", table="line_issues", prefix="LP", icon="⚠️",
       title="ปัญหาในไลน์ผลิต", desc="บันทึกปัญหาคุณภาพ/กระบวนการที่เกิดขึ้นในไลน์ผลิต พร้อมสาเหตุและมาตรการแก้ไข",
       date_field="issue_date", status_field="status", closed=["Closed"], due_field="due_date",
       subject="description", resp="responsible", followups=True,
       actions=[("🚫 เปิด NC Product จากปัญหานี้", "nc", {"product_name": "product", "lot_no": "lot_no",
                 "qty_nc": "qty_affected", "source": "=In-process", "description": "description"}, None)],
       fields=[
           F("issue_date", "วันที่พบปัญหา", "date", required=True, col=True),
           F("shift", "กะ", "select", ["A", "B", "C", "Day", "Night"], blank="-- เลือกกะ --"),
           F("line", "ไลน์ผลิต", required=True, col=True),
           F("process", "กระบวนการ / เครื่องจักร"),
           F("product", "ผลิตภัณฑ์", col=True),
           F("lot_no", "Lot No."),
           F("category", "ประเภทปัญหา (5M1E)", "select",
             ["Man (คน)", "Machine (เครื่องจักร)", "Material (วัตถุดิบ)", "Method (วิธีการ)",
              "Measurement (การวัด)", "Environment (สภาพแวดล้อม)"], blank="-- เลือก --", col=True),
           F("severity", "ระดับความรุนแรง", "select", SEV, default="Medium", col=True, badge=True),
           F("description", "รายละเอียดปัญหา", "textarea", required=True, col=True),
           F("qty_affected", "จำนวนชิ้นงานที่ได้รับผลกระทบ", "number"),
           F("downtime_min", "Downtime (นาที)", "number"),
           F("immediate_action", "การแก้ไขเบื้องต้น (Containment)", "textarea"),
           F("root_cause", "สาเหตุที่แท้จริง (Root Cause)", "textarea"),
           F("corrective_action", "มาตรการแก้ไข / ป้องกันการเกิดซ้ำ", "textarea"),
           F("responsible", "ผู้รับผิดชอบ", col=True),
           F("due_date", "กำหนดแล้วเสร็จ", "date", col=True),
           F("status", "สถานะ", "select", ["Open", "In Progress", "Closed"], col=True, badge=True),
           F("reporter", "ผู้แจ้ง / ผู้บันทึก"),
       ])

module("nc", table="nc_products", prefix="NC", icon="🚫",
       title="NC Product", desc="บันทึกผลิตภัณฑ์ไม่เป็นไปตามข้อกำหนด (Nonconforming Product) การกักกันและการตัดสินใจ",
       date_field="found_date", status_field="status", closed=["Closed"], due_field="due_date",
       subject="defect_type", resp="responsible_dept", followups=True,
       actions=[("🏭 ออก Supplier Complaint (SCAR)", "scar", {"material": "product_name", "lot_no": "lot_no",
                 "qty_affected": "qty_nc", "problem": "description", "ref_doc": "doc_no"}, None)],
       fields=[
           F("found_date", "วันที่พบ", "date", required=True, col=True),
           F("source", "พบที่ / แหล่งที่มา", "select",
             ["Incoming", "In-process", "Final Inspection", "Outgoing", "Customer Return", "Warehouse"], col=True),
           F("product_code", "รหัสสินค้า"),
           F("product_name", "ชื่อสินค้า / ชิ้นงาน", required=True, col=True),
           F("lot_no", "Lot No.", col=True),
           F("qty_nc", "จำนวน NC", "number", required=True, col=True),
           F("unit", "หน่วย", default="pcs"),
           F("defect_type", "ลักษณะข้อบกพร่อง", required=True, col=True),
           F("description", "รายละเอียด", "textarea"),
           F("hold_location", "พื้นที่กักกัน (Hold Area / Tag No.)"),
           F("disposition", "การตัดสินใจ (Disposition)", "select",
             ["Pending", "Rework", "Repair", "Sort / Screening", "Use as is (UAI)", "Downgrade",
              "Scrap", "Return to Supplier"], col=True),
           F("disposition_by", "ผู้อนุมัติการตัดสินใจ (MRB)"),
           F("responsible_dept", "หน่วยงานรับผิดชอบ", col=True),
           F("root_cause", "สาเหตุ (Root Cause)", "textarea"),
           F("corrective_action", "การแก้ไขและป้องกัน (CAPA)", "textarea"),
           F("cost", "ค่าความเสียหาย (บาท)", "number"),
           F("due_date", "กำหนดแล้วเสร็จ", "date", col=True),
           F("status", "สถานะ", "select", ["Open", "Hold", "Under Disposition", "In Progress", "Verified", "Closed"],
             col=True, badge=True),
           F("reporter", "ผู้แจ้ง / ผู้บันทึก"),
       ])

module("complaints", table="complaints", prefix="CC", icon="📣",
       title="Customer Complaint", desc="บันทึกข้อร้องเรียนจากลูกค้า การสอบสวน และการตอบกลับ",
       date_field="received_date", status_field="status", closed=["Closed", "Invalid"], due_field="due_date",
       subject="detail", resp="responsible", followups=True,
       actions=[("🚫 เปิด NC Product (สินค้าคืน)", "nc", {"product_name": "product", "lot_no": "lot_no",
                 "qty_nc": "qty_complained", "source": "=Customer Return", "description": "detail",
                 "defect_type": "category"}, None)],
       fields=[
           F("received_date", "วันที่รับเรื่อง", "date", required=True, col=True),
           F("customer", "ลูกค้า", required=True, col=True),
           F("channel", "ช่องทาง", "select", ["Email", "Phone", "Visit", "Line / Chat", "Official Letter", "Other"]),
           F("customer_ref", "เลขที่อ้างอิงของลูกค้า"),
           F("product", "ผลิตภัณฑ์", required=True, col=True),
           F("lot_no", "Lot No."),
           F("qty_complained", "จำนวนที่ร้องเรียน", "number"),
           F("category", "หมวดปัญหา", "select",
             ["Quality", "Delivery", "Packaging", "Documentation", "Foreign Matter", "Service", "Other"], col=True),
           F("severity", "ระดับความรุนแรง", "select", SEV, default="Medium", col=True, badge=True),
           F("detail", "รายละเอียดข้อร้องเรียน", "textarea", required=True, col=True),
           F("containment", "การกักกัน / แก้ไขเบื้องต้น", "textarea"),
           F("root_cause", "สาเหตุ (Root Cause)", "textarea"),
           F("corrective_action", "การแก้ไข (Corrective Action)", "textarea"),
           F("preventive_action", "การป้องกัน (Preventive Action)", "textarea"),
           F("responsible", "ผู้รับผิดชอบ", col=True),
           F("due_date", "กำหนดตอบกลับลูกค้า", "date", col=True),
           F("reply_date", "วันที่ตอบกลับจริง", "date"),
           F("cost", "ค่าใช้จ่าย / ค่าชดเชย (บาท)", "number"),
           F("status", "สถานะ", "select", ["Open", "Investigating", "Replied", "Closed", "Invalid"],
             col=True, badge=True),
       ])

module("inspections", table="inspections", prefix="QC", icon="🔍",
       title="ตรวจสอบสินค้า", desc="บันทึกผลการตรวจสอบสินค้า (In-process / Final / OQC) คำนวณจำนวนสุ่มและเกณฑ์ Ac/Re อัตโนมัติ",
       date_field="insp_date", status_field="result", subject="product", sampling=True,
       pass_fail=("Pass", "Fail"),
       actions=[("🚫 เปิด NC Product จากผลตรวจนี้", "nc", {"product_name": "product", "lot_no": "lot_no",
                 "qty_nc": "defects_found", "source": "=Final Inspection", "description": "defect_detail"},
                 ("result", ["Fail", "Hold"]))],
       fields=[
           F("insp_date", "วันที่ตรวจ", "date", required=True, col=True),
           F("insp_type", "ประเภทการตรวจ", "select",
             ["In-process", "Final", "Outgoing (OQC)", "Patrol", "First Article"], col=True),
           F("product", "ผลิตภัณฑ์", required=True, col=True),
           F("lot_no", "Lot No.", col=True),
           F("lot_size", "ขนาดล็อต (Lot size)", "number", required=True, col=True),
           F("insp_level", "ระดับการตรวจ (Inspection Level)", "level", default="II"),
           F("aql", "AQL", "aql", default="1.0"),
           F("sample_size", "จำนวนตัวอย่าง (n)", "readonly", col=True),
           F("ac", "Ac (ยอมรับ ≤)", "readonly"),
           F("re", "Re (ปฏิเสธ ≥)", "readonly"),
           F("defects_found", "จำนวนของเสียที่พบ", "number", col=True),
           F("result", "ผลการตรวจ", "select", ["Pass", "Fail", "Hold"], blank="(ตัดสินอัตโนมัติจาก Ac/Re)",
             col=True, badge=True),
           F("defect_detail", "รายละเอียดข้อบกพร่อง", "textarea"),
           F("inspector", "ผู้ตรวจ", col=True),
           F("note", "หมายเหตุ", "textarea"),
       ])

module("incoming", table="incoming", prefix="IQC", icon="📦",
       title="รับเข้าวัตถุดิบ (IQC)", desc="บันทึกการรับเข้าและตรวจสอบวัตถุดิบ/ชิ้นส่วนจาก Supplier พร้อมแผนสุ่มตัวอย่าง",
       date_field="receive_date", status_field="result", subject="material_name", sampling=True,
       pass_fail=("Accept", "Reject"),
       actions=[("🏭 ออก Supplier Complaint (SCAR)", "scar", {"supplier": "supplier", "material": "material_name",
                 "lot_no": "lot_no", "qty_affected": "lot_size", "problem": "defect_detail", "ref_doc": "doc_no"},
                 ("result", ["Reject", "Conditional Accept"])),
                ("🚫 เปิด NC Product", "nc", {"product_name": "material_name", "product_code": "material_code",
                 "lot_no": "lot_no", "source": "=Incoming", "description": "defect_detail"},
                 ("result", ["Reject", "Conditional Accept"]))],
       fields=[
           F("receive_date", "วันที่รับเข้า", "date", required=True, col=True),
           F("supplier", "Supplier", required=True, col=True),
           F("material_code", "รหัสวัตถุดิบ"),
           F("material_name", "ชื่อวัตถุดิบ / ชิ้นส่วน", required=True, col=True),
           F("po_no", "PO No."),
           F("invoice_no", "Invoice / DO No."),
           F("lot_no", "Lot No.", col=True),
           F("lot_size", "จำนวนรับเข้า (Lot size)", "number", required=True, col=True),
           F("unit", "หน่วย", default="pcs"),
           F("coa", "COA / ใบรับรองคุณภาพ", "select", ["Yes", "No", "N/A"]),
           F("insp_level", "ระดับการตรวจ (Inspection Level)", "level", default="II"),
           F("aql", "AQL", "aql", default="1.0"),
           F("sample_size", "จำนวนตัวอย่าง (n)", "readonly", col=True),
           F("ac", "Ac (ยอมรับ ≤)", "readonly"),
           F("re", "Re (ปฏิเสธ ≥)", "readonly"),
           F("defects_found", "จำนวนของเสียที่พบ", "number", col=True),
           F("result", "ผลการตรวจรับ", "select", ["Accept", "Reject", "Conditional Accept"],
             blank="(ตัดสินอัตโนมัติจาก Ac/Re)", col=True, badge=True),
           F("defect_detail", "รายละเอียดข้อบกพร่อง", "textarea"),
           F("inspector", "ผู้ตรวจรับ", col=True),
           F("note", "หมายเหตุ", "textarea"),
       ])

module("scar", table="supplier_complaints", prefix="SCAR", icon="🏭",
       title="Supplier Complaint (SCAR)", desc="แจ้งปัญหาคุณภาพไปยัง Supplier และติดตามการตอบกลับ / ทวนสอบ",
       date_field="issue_date", status_field="status", closed=["Closed", "Cancelled"], due_field="response_due",
       subject="problem", resp="supplier", followups=True,
       fields=[
           F("issue_date", "วันที่ออก SCAR", "date", required=True, col=True),
           F("supplier", "Supplier", required=True, col=True),
           F("ref_doc", "อ้างอิงเอกสาร (IQC / NC No.)"),
           F("material", "วัตถุดิบ / ชิ้นส่วน", required=True, col=True),
           F("lot_no", "Lot No."),
           F("qty_affected", "จำนวนที่มีปัญหา", "number"),
           F("severity", "ระดับความรุนแรง", "select", SEV, default="Medium", col=True, badge=True),
           F("problem", "รายละเอียดปัญหา", "textarea", required=True, col=True),
           F("request_action", "สิ่งที่ร้องขอ", "select",
             ["8D Report", "Corrective Action Report", "Replacement", "Credit Note", "Sorting at Supplier"]),
           F("response_due", "กำหนดให้ Supplier ตอบกลับ", "date", col=True),
           F("response_date", "วันที่ Supplier ตอบกลับ", "date"),
           F("supplier_root_cause", "สาเหตุ (จาก Supplier)", "textarea"),
           F("supplier_action", "มาตรการแก้ไข (จาก Supplier)", "textarea"),
           F("verification", "ผลการทวนสอบประสิทธิผล", "textarea"),
           F("status", "สถานะ", "select", ["Issued", "Waiting Reply", "Under Verification", "Closed", "Cancelled"],
             col=True, badge=True),
           F("issuer", "ผู้ออก SCAR"),
       ])

module("sampling-plans", table="sampling_plans", prefix="SP", icon="🎯",
       title="Sampling Plan", desc="ทะเบียนแผนการสุ่มตัวอย่าง (Inspection Level / AQL) แยกตามสินค้า-วัตถุดิบ",
       date_field="effective_date", status_field="stage", subject="name",
       fields=[
           F("name", "ชื่อแผนการสุ่ม", required=True, col=True),
           F("applies_to", "ใช้กับ (สินค้า / วัตถุดิบ / Supplier)", required=True, col=True),
           F("stage", "ขั้นตอนการตรวจ", "select", ["Incoming", "In-process", "Final", "Outgoing"], col=True, badge=True),
           F("insp_level", "Inspection Level", "level", default="II", col=True),
           F("aql_critical", "AQL Critical", "aql", blank="ไม่ใช้ / Ac=0 ทุกกรณี", col=True),
           F("aql_major", "AQL Major", "aql", default="1.0", col=True),
           F("aql_minor", "AQL Minor", "aql", blank="ไม่ใช้", default="2.5", col=True),
           F("check_items", "หัวข้อ / วิธีการตรวจ", "textarea"),
           F("effective_date", "วันที่มีผลบังคับใช้", "date"),
           F("revision", "Revision"),
           F("approved_by", "ผู้อนุมัติ"),
           F("note", "หมายเหตุ", "textarea"),
       ])

STATUS_COLORS = {
    "bg-red-100 text-red-700 ring-1 ring-red-200": ["Open", "Issued", "Fail", "Reject", "High"],
    "bg-orange-100 text-orange-700 ring-1 ring-orange-200": ["Hold", "Waiting Reply", "Pending"],
    "bg-amber-100 text-amber-800 ring-1 ring-amber-200": ["In Progress", "Investigating", "Under Disposition",
                                                         "Conditional Accept", "Medium"],
    "bg-sky-100 text-sky-700 ring-1 ring-sky-200": ["Verified", "Replied", "Under Verification"],
    "bg-emerald-100 text-emerald-700 ring-1 ring-emerald-200": ["Closed", "Pass", "Accept"],
    "bg-red-600 text-white": ["Critical"],
    "bg-slate-100 text-slate-600 ring-1 ring-slate-200": ["Low", "Invalid", "Cancelled"],
    "bg-indigo-100 text-indigo-700 ring-1 ring-indigo-200": ["Incoming", "In-process", "Final", "Outgoing"],
}
_STATUS_MAP = {v: cls for cls, vals in STATUS_COLORS.items() for v in vals}
NC_STEPS = ["Open", "Hold", "Under Disposition", "In Progress", "Verified", "Closed"]
TH_MONTHS = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]


def status_class(v):
    return _STATUS_MAP.get(v, "bg-slate-100 text-slate-700 ring-1 ring-slate-200")


def th_date(s):
    try:
        d = datetime.strptime(str(s)[:10], "%Y-%m-%d")
        return f"{d.day} {TH_MONTHS[d.month - 1]} {d.year + 543}"
    except ValueError:
        return s or ""


def nf(v):
    if v is None or v == "":
        return ""
    try:
        n = float(v)
        return f"{int(n):,}" if n.is_integer() else f"{n:,.2f}"
    except (TypeError, ValueError):
        return v


app.jinja_env.globals.update(status_class=status_class, AQLS=AQLS, LEVELS=LEVELS)
app.jinja_env.filters.update(nf=nf, thdate=th_date)

# =============================================================================
# Database
# =============================================================================


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    con = sqlite3.connect(DB_PATH)
    for mod in MODULES.values():
        coltype = lambda f: "NUMERIC" if f["type"] in ("number", "readonly") else "TEXT"
        cols = ", ".join(f"{f['name']} {coltype(f)}" for f in mod["fields"])
        con.execute(f"CREATE TABLE IF NOT EXISTS {mod['table']} (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    f"doc_no TEXT UNIQUE, created_at TEXT, updated_at TEXT, {cols})")
        existing = {r[1] for r in con.execute(f"PRAGMA table_info({mod['table']})")}
        for f in mod["fields"]:  # simple auto-migration when new fields are added
            if f["name"] not in existing:
                con.execute(f"ALTER TABLE {mod['table']} ADD COLUMN {f['name']} {coltype(f)}")
    con.execute("CREATE TABLE IF NOT EXISTS followups (id INTEGER PRIMARY KEY AUTOINCREMENT, module TEXT, "
                "record_id INTEGER, fu_date TEXT, action TEXT, by_whom TEXT, status_after TEXT, created_at TEXT)")
    con.execute("CREATE INDEX IF NOT EXISTS ix_followups ON followups(module, record_id)")
    con.commit()
    con.close()


def get_mod(key):
    mod = MODULES.get(key)
    if not mod:
        abort(404)
    return mod


def get_rec(mod, rid):
    row = get_db().execute(f"SELECT * FROM {mod['table']} WHERE id=?", (rid,)).fetchone()
    if not row:
        abort(404)
    return dict(row)


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def next_doc_no(mod, db):
    prefix = f"{mod['prefix']}-{date.today():%y%m}-"
    row = db.execute(f"SELECT doc_no FROM {mod['table']} WHERE doc_no LIKE ? ORDER BY doc_no DESC LIMIT 1",
                     (prefix + "%",)).fetchone()
    n = int(row[0].rsplit("-", 1)[1]) + 1 if row else 1
    return f"{prefix}{n:04d}"


def is_open(mod, rec):
    return bool(mod.get("closed")) and (rec.get(mod["status_field"]) or "") not in mod["closed"]


def is_overdue(mod, rec):
    due = mod.get("due_field") and rec.get(mod["due_field"])
    return bool(due) and is_open(mod, rec) and due < date.today().isoformat()


def apply_sampling(mod, data):
    if data.get("lot_size") in (None, "") or isinstance(data.get("lot_size"), str):
        return []
    p = sampling_plan(data["lot_size"], data.get("insp_level") or "II", data.get("aql") or "1.0")
    if "error" in p:
        return [p["error"]]
    data.update(sample_size=p["sample_size"], ac=p["ac"], re=p["re"])
    d = data.get("defects_found")
    if isinstance(d, (int, float)) and not data.get("result"):
        ok, ng = mod["pass_fail"]
        data["result"] = ok if d <= p["ac"] else ng
    return []


def parse_form(mod, form):
    data, errors = {}, []
    for f in mod["fields"]:
        if f["type"] == "readonly":
            continue
        v = (form.get(f["name"]) or "").strip()
        if f["type"] == "number" and v:
            try:
                n = float(v.replace(",", ""))
                v = int(n) if n.is_integer() else n
            except ValueError:
                errors.append(f"“{f['label']}” ต้องเป็นตัวเลข")
        if f["required"] and v == "":
            errors.append(f"กรุณากรอก “{f['label']}”")
        data[f["name"]] = None if v == "" else v
    if mod.get("sampling") and not errors:
        errors += apply_sampling(mod, data)
    return data, errors


def insert_record(mod, data):
    db = get_db()
    data = dict(data)
    if mod.get("sampling"):
        apply_sampling(mod, data)
    data["doc_no"] = next_doc_no(mod, db)
    data["created_at"] = data["updated_at"] = now_str()
    cols = list(data)
    cur = db.execute(f"INSERT INTO {mod['table']} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     [data[c] for c in cols])
    db.commit()
    return cur.lastrowid


def default_values(mod):
    vals = {}
    for f in mod["fields"]:
        if f["default"] is not None:
            vals[f["name"]] = f["default"]
        elif f["type"] == "date" and f["required"]:
            vals[f["name"]] = date.today().isoformat()
        elif f["type"] == "select" and f["options"] and f["blank"] is None:
            vals[f["name"]] = f["options"][0]
    return vals


def build_where(mod, args):
    where, params = [], []
    q = (args.get("q") or "").strip()
    if q:
        cols = ["doc_no"] + [f["name"] for f in mod["fields"] if f["type"] not in ("number", "readonly", "date")]
        where.append("(" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")")
        params += [f"%{q}%"] * len(cols)
    st, sf = args.get("status") or "", mod.get("status_field")
    if st and sf:
        closed = mod.get("closed") or []
        ph = ",".join("?" * len(closed))
        if st == "__open__" and closed:
            where.append(f"COALESCE({sf},'') NOT IN ({ph})")
            params += closed
        elif st == "__overdue__" and closed and mod.get("due_field"):
            where.append(f"COALESCE({sf},'') NOT IN ({ph}) AND COALESCE({mod['due_field']},'') <> '' "
                         f"AND {mod['due_field']} < ?")
            params += closed + [date.today().isoformat()]
        elif st == "__blank__":
            where.append(f"COALESCE({sf},'') = ''")
        else:
            where.append(f"{sf} = ?")
            params.append(st)
    df = mod.get("date_field")
    if df and args.get("dfrom"):
        where.append(f"{df} >= ?")
        params.append(args["dfrom"])
    if df and args.get("dto"):
        where.append(f"{df} <= ?")
        params.append(args["dto"])
    return (" WHERE " + " AND ".join(where)) if where else "", params


def saved_plans():
    rows = get_db().execute("SELECT id, doc_no, name, applies_to, insp_level, aql_major FROM sampling_plans "
                            "ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def status_field_def(mod):
    sf = mod.get("status_field")
    return next((f for f in mod["fields"] if f["name"] == sf), None)


# =============================================================================
# Templates (Jinja2 via DictLoader)
# =============================================================================
TEMPLATES = {}

TEMPLATES["macros.html"] = r"""
{% macro badge(v) -%}
{%- if v is not none and v != '' -%}
<span class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-semibold whitespace-nowrap {{ status_class(v) }}">{{ v }}</span>
{%- endif -%}
{%- endmacro %}

{% macro val(f, v, short=false) -%}
{%- if v is none or v == '' -%}<span class="text-slate-300">–</span>
{%- elif f.badge -%}{{ badge(v) }}
{%- elif f.type in ('number', 'readonly') -%}{{ v|nf }}
{%- elif f.type == 'date' -%}{{ v|thdate }}
{%- elif f.type == 'textarea' and short -%}{{ v|truncate(60) }}
{%- else -%}{{ v }}
{%- endif -%}
{%- endmacro %}
"""

TEMPLATES["base.html"] = r"""<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}QA Logbook{% endblock %} · QA Factory Logbook</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Sarabun:wght@400;500;600;700&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<script>
  tailwind.config = { theme: { extend: { fontFamily: { sans: ['Sarabun', 'ui-sans-serif', 'system-ui'] } } } };
</script>
<style type="text/tailwindcss">
  .card { @apply bg-white rounded-xl border border-slate-200 shadow-sm; }
  .inp { @apply w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500 focus:border-indigo-500; }
  .lbl { @apply block text-sm font-medium text-slate-700 mb-1; }
  .btn-primary { @apply inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-semibold bg-indigo-600 text-white hover:bg-indigo-700 shadow-sm transition; }
  .btn-secondary { @apply inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-medium bg-white text-slate-700 border border-slate-300 hover:bg-slate-50 transition; }
  .btn-danger { @apply inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-sm font-medium bg-white text-red-600 border border-red-200 hover:bg-red-50 transition; }
  .th { @apply px-3 py-2.5 text-left text-xs font-semibold text-slate-500 whitespace-nowrap; }
  .td { @apply px-3 py-2.5 text-sm whitespace-nowrap; }
</style>
{% block head %}{% endblock %}
</head>
<body class="bg-slate-100 text-slate-800 font-sans antialiased">
<div class="min-h-screen flex">
  <aside class="w-64 bg-slate-900 text-slate-300 flex-shrink-0 hidden lg:flex flex-col print:hidden">
    <a href="{{ url_for('dashboard') }}" class="px-5 py-5 flex items-center gap-3 border-b border-slate-800">
      <div class="w-10 h-10 rounded-xl bg-indigo-500 flex items-center justify-center text-white text-xl font-bold">QA</div>
      <div><div class="text-white font-bold leading-tight">QA Factory Logbook</div>
      <div class="text-xs text-slate-400">ระบบบันทึกงานประกันคุณภาพ</div></div>
    </a>
    <nav class="flex-1 overflow-y-auto px-3 py-4 space-y-5">
      {% for group, items in nav %}
      <div>
        <div class="px-2 mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">{{ group }}</div>
        {% for it in items %}
        <a href="{{ it.url }}" class="flex items-center gap-2.5 px-3 py-2 rounded-lg text-sm transition
           {{ 'bg-indigo-600 text-white font-semibold' if it.active else 'hover:bg-slate-800 hover:text-white' }}">
          <span class="w-5 text-center">{{ it.icon }}</span><span class="flex-1">{{ it.label }}</span>
          {% if it.count %}<span class="text-[11px] px-1.5 rounded-full {{ 'bg-white/20' if it.active else 'bg-red-500/80 text-white' }}">{{ it.count }}</span>{% endif %}
        </a>
        {% endfor %}
      </div>
      {% endfor %}
    </nav>
    <div class="px-5 py-3 text-[11px] text-slate-500 border-t border-slate-800">Flask · SQLite · Tailwind</div>
  </aside>

  <div class="flex-1 min-w-0 flex flex-col">
    <header class="lg:hidden bg-slate-900 text-white px-4 py-3 flex items-center gap-3 print:hidden">
      <span class="font-bold">QA Logbook</span>
      <select onchange="location.href=this.value" class="flex-1 rounded bg-slate-800 border-slate-700 text-sm px-2 py-1.5">
        {% for group, items in nav %}<optgroup label="{{ group }}">{% for it in items %}
        <option value="{{ it.url }}" {{ 'selected' if it.active }}>{{ it.label }}</option>{% endfor %}</optgroup>{% endfor %}
      </select>
    </header>
    <main class="p-4 md:p-8 max-w-[1500px] w-full">
      {% with msgs = get_flashed_messages(with_categories=true) %}
        {% for cat, msg in msgs %}
        <div class="mb-4 rounded-lg px-4 py-3 text-sm border print:hidden
          {{ 'bg-red-50 border-red-200 text-red-700' if cat == 'error' else 'bg-emerald-50 border-emerald-200 text-emerald-800' }}">{{ msg }}</div>
        {% endfor %}
      {% endwith %}
      {% block content %}{% endblock %}
    </main>
  </div>
</div>
{% block scripts %}{% endblock %}
</body>
</html>
"""

TEMPLATES["dashboard.html"] = r"""{% extends "base.html" %}{% import "macros.html" as m %}
{% block title %}แดชบอร์ด{% endblock %}
{% block content %}
<div class="flex flex-wrap items-end justify-between gap-3 mb-6">
  <div>
    <h1 class="text-2xl font-bold">แดชบอร์ดงานประกันคุณภาพ</h1>
    <p class="text-slate-500 text-sm">ข้อมูล ณ วันที่ {{ today|thdate }}</p>
  </div>
  <div class="flex flex-wrap gap-2">
    <a href="{{ url_for('mod_new', key='line-issues') }}" class="btn-secondary">⚠️ แจ้งปัญหาไลน์ผลิต</a>
    <a href="{{ url_for('mod_new', key='nc') }}" class="btn-secondary">🚫 บันทึก NC</a>
    <a href="{{ url_for('mod_new', key='incoming') }}" class="btn-secondary">📦 รับเข้าวัตถุดิบ</a>
    <a href="{{ url_for('mod_new', key='inspections') }}" class="btn-primary">🔍 บันทึกผลตรวจ</a>
  </div>
</div>

<div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4 mb-6">
  {% for c in cards %}
  <a href="{{ c.url }}" class="card p-5 hover:shadow-md hover:border-indigo-300 transition block">
    <div class="flex items-center justify-between">
      <span class="text-sm font-medium text-slate-500">{{ c.title }}</span><span class="text-2xl">{{ c.icon }}</span>
    </div>
    <div class="mt-2 flex items-baseline gap-2">
      <span class="text-3xl font-bold">{{ c.open }}</span>
      <span class="text-sm text-slate-400">ค้างดำเนินการ · ทั้งหมด {{ c.total }}</span>
    </div>
    <div class="mt-2 text-sm {{ 'text-red-600 font-semibold' if c.overdue else 'text-emerald-600' }}">
      {% if c.overdue %}⏰ เกินกำหนด {{ c.overdue }} รายการ{% else %}✓ ไม่มีรายการเกินกำหนด{% endif %}
    </div>
  </a>
  {% endfor %}
</div>

<div class="grid grid-cols-1 lg:grid-cols-3 gap-4 mb-6">
  <div class="card p-5 lg:col-span-2">
    <h2 class="font-semibold mb-3">แนวโน้มรายการที่เปิดใหม่ 6 เดือนล่าสุด</h2>
    <canvas id="trend" height="120"></canvas>
  </div>
  <div class="space-y-4">
    {% for s in rates %}
    <a href="{{ s.url }}" class="card p-5 block hover:shadow-md transition">
      <div class="flex justify-between text-sm"><span class="font-medium text-slate-500">{{ s.title }} (เดือนนี้)</span><span>{{ s.icon }}</span></div>
      {% if s.total %}
      <div class="mt-1 text-3xl font-bold {{ 'text-emerald-600' if s.rate >= 95 else ('text-amber-600' if s.rate >= 85 else 'text-red-600') }}">{{ '%.1f'|format(s.rate) }}%</div>
      <div class="mt-2 h-2 rounded-full bg-slate-100 overflow-hidden"><div class="h-full bg-emerald-500" style="width: {{ s.rate }}%"></div></div>
      <div class="mt-2 text-xs text-slate-500">{{ s.label_ok }} {{ s.ok }} / ตรวจทั้งหมด {{ s.total }} ล็อต</div>
      {% else %}<div class="mt-2 text-sm text-slate-400">ยังไม่มีข้อมูลการตรวจในเดือนนี้</div>{% endif %}
    </a>
    {% endfor %}
    <a href="{{ url_for('nc_tracking') }}" class="card p-5 block hover:shadow-md transition">
      <div class="flex justify-between text-sm"><span class="font-medium text-slate-500">NC Product ที่ยังไม่ปิด</span><span>📌</span></div>
      <div class="mt-1 text-3xl font-bold">{{ nc_qty|nf or 0 }} <span class="text-sm font-normal text-slate-400">หน่วย</span></div>
      <div class="mt-1 text-xs text-slate-500">ค่าความเสียหายสะสม (ยังไม่ปิด) {{ nc_cost|nf or 0 }} บาท</div>
    </a>
  </div>
</div>

<div class="grid grid-cols-1 xl:grid-cols-2 gap-4">
  <div class="card overflow-hidden">
    <div class="px-5 py-4 border-b flex items-center justify-between">
      <h2 class="font-semibold">⏰ รายการเกินกำหนด</h2><span class="text-xs text-slate-400">{{ overdue|length }} รายการ</span>
    </div>
    <div class="overflow-x-auto">
    <table class="min-w-full divide-y divide-slate-100">
      <thead class="bg-slate-50"><tr><th class="th">เลขที่</th><th class="th">ประเภท</th><th class="th">เรื่อง</th><th class="th">ผู้รับผิดชอบ</th><th class="th">กำหนด</th><th class="th">เกิน</th></tr></thead>
      <tbody class="divide-y divide-slate-100">
      {% for o in overdue %}
      <tr class="hover:bg-red-50/50">
        <td class="td font-mono"><a class="text-indigo-700 font-semibold hover:underline" href="{{ o.url }}">{{ o.doc_no }}</a></td>
        <td class="td">{{ o.module }}</td>
        <td class="td max-w-[220px] truncate">{{ o.subject }}</td>
        <td class="td">{{ o.resp or '-' }}</td>
        <td class="td">{{ o.due|thdate }}</td>
        <td class="td text-red-600 font-semibold">{{ o.days }} วัน</td>
      </tr>
      {% else %}<tr><td colspan="6" class="text-center text-sm text-slate-400 py-8">🎉 ไม่มีรายการเกินกำหนด</td></tr>{% endfor %}
      </tbody>
    </table>
    </div>
  </div>
  <div class="card overflow-hidden">
    <div class="px-5 py-4 border-b"><h2 class="font-semibold">🕘 บันทึกล่าสุด</h2></div>
    <ul class="divide-y divide-slate-100">
      {% for r in recent %}
      <li><a href="{{ r.url }}" class="flex items-center gap-3 px-5 py-3 hover:bg-slate-50">
        <span class="text-xl">{{ r.icon }}</span>
        <div class="flex-1 min-w-0">
          <div class="text-sm"><span class="font-mono font-semibold text-indigo-700">{{ r.doc_no }}</span> <span class="text-slate-400">· {{ r.module }}</span></div>
          <div class="text-sm text-slate-600 truncate">{{ r.subject }}</div>
        </div>
        <div class="text-right">{{ m.badge(r.status) }}<div class="text-[11px] text-slate-400 mt-1">{{ r.created_at }}</div></div>
      </a></li>
      {% else %}<li class="px-5 py-8 text-center text-sm text-slate-400">ยังไม่มีข้อมูล — เริ่มบันทึกได้จากเมนูด้านซ้าย</li>{% endfor %}
    </ul>
  </div>
</div>
{% endblock %}
{% block scripts %}
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<script>
  const chartData = {{ chart|tojson }};
  new Chart(document.getElementById('trend'), {
    type: 'bar',
    data: chartData,
    options: { responsive: true, plugins: { legend: { position: 'bottom' } },
               scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } }
  });
</script>
{% endblock %}
"""

TEMPLATES["list.html"] = r"""{% extends "base.html" %}{% import "macros.html" as m %}
{% block title %}{{ mod.title }}{% endblock %}
{% block content %}
<div class="flex flex-wrap items-end justify-between gap-3 mb-5">
  <div>
    <h1 class="text-2xl font-bold flex items-center gap-2"><span>{{ mod.icon }}</span>{{ mod.title }}</h1>
    <p class="text-slate-500 text-sm">{{ mod.desc }}</p>
  </div>
  <div class="flex gap-2">
    {% if mod.key == 'nc' %}<a href="{{ url_for('nc_tracking') }}" class="btn-secondary">📌 หน้าติดตาม NC</a>{% endif %}
    {% if mod.key == 'sampling-plans' %}<a href="{{ url_for('sampling_calc') }}" class="btn-secondary">🧮 คำนวณ AQL</a>{% endif %}
    <a href="{{ export_url }}" class="btn-secondary">⬇ Export CSV</a>
    <a href="{{ url_for('mod_new', key=mod.key) }}" class="btn-primary">＋ เพิ่มรายการ</a>
  </div>
</div>

<form method="get" class="card p-4 mb-4 grid grid-cols-1 md:grid-cols-6 gap-3 items-end print:hidden">
  <div class="md:col-span-2"><label class="lbl">ค้นหา</label>
    <input name="q" value="{{ args.get('q', '') }}" class="inp" placeholder="เลขที่เอกสาร, สินค้า, Lot, รายละเอียด..."></div>
  {% if status_opts %}
  <div><label class="lbl">{{ status_label }}</label>
    <select name="status" class="inp"><option value="">ทั้งหมด</option>
      {% for v, l in status_opts %}<option value="{{ v }}" {{ 'selected' if args.get('status') == v }}>{{ l }}</option>{% endfor %}
    </select></div>
  {% endif %}
  {% if mod.date_field %}
  <div><label class="lbl">ตั้งแต่วันที่</label><input type="date" name="dfrom" value="{{ args.get('dfrom', '') }}" class="inp"></div>
  <div><label class="lbl">ถึงวันที่</label><input type="date" name="dto" value="{{ args.get('dto', '') }}" class="inp"></div>
  {% endif %}
  <div class="flex gap-2"><button class="btn-primary flex-1 justify-center">กรอง</button>
    <a href="{{ url_for('mod_list', key=mod.key) }}" class="btn-secondary">ล้าง</a></div>
</form>

<div class="card overflow-hidden">
  <div class="overflow-x-auto">
  <table class="min-w-full divide-y divide-slate-200">
    <thead class="bg-slate-50"><tr>
      <th class="th">เลขที่เอกสาร</th>
      {% for f in cols %}<th class="th">{{ f.label }}</th>{% endfor %}
    </tr></thead>
    <tbody class="divide-y divide-slate-100">
      {% for r in rows %}
      <tr class="cursor-pointer {{ 'bg-red-50/70 hover:bg-red-50' if r.is_overdue else 'hover:bg-indigo-50/50' }}"
          onclick="location.href='{{ url_for('mod_view', key=mod.key, rid=r.id) }}'">
        <td class="td font-mono font-semibold text-indigo-700">{{ r.doc_no }}
          {% if r.is_overdue %}<span class="ml-1 font-sans text-[10px] px-1.5 py-0.5 rounded bg-red-600 text-white">เกินกำหนด</span>{% endif %}</td>
        {% for f in cols %}<td class="td {{ 'max-w-[280px] truncate' if f.type == 'textarea' }}">{{ m.val(f, r[f.name], true) }}</td>{% endfor %}
      </tr>
      {% else %}
      <tr><td colspan="{{ cols|length + 1 }}" class="text-center text-slate-400 py-12">
        ไม่พบข้อมูล — <a href="{{ url_for('mod_new', key=mod.key) }}" class="text-indigo-600 hover:underline">เพิ่มรายการแรก</a></td></tr>
      {% endfor %}
    </tbody>
  </table>
  </div>
  <div class="px-4 py-3 border-t bg-slate-50 flex items-center justify-between text-sm text-slate-500">
    <span>ทั้งหมด {{ total|nf or 0 }} รายการ · หน้า {{ page }} / {{ pages }}</span>
    <div class="flex gap-2">
      {% if prev_url %}<a href="{{ prev_url }}" class="btn-secondary !py-1">← ก่อนหน้า</a>{% endif %}
      {% if next_url %}<a href="{{ next_url }}" class="btn-secondary !py-1">ถัดไป →</a>{% endif %}
    </div>
  </div>
</div>
{% endblock %}
"""

TEMPLATES["form.html"] = r"""{% extends "base.html" %}{% import "macros.html" as m %}
{% block title %}{{ 'แก้ไข' if rec else 'เพิ่ม' }} {{ mod.title }}{% endblock %}
{% block content %}
<div class="max-w-5xl">
  <a href="{{ url_for('mod_view', key=mod.key, rid=rec.id) if rec else url_for('mod_list', key=mod.key) }}"
     class="text-sm text-slate-500 hover:text-indigo-600">← กลับ</a>
  <h1 class="text-2xl font-bold mt-1 mb-5 flex items-center gap-2">
    <span>{{ mod.icon }}</span>{{ 'แก้ไข' if rec else 'เพิ่ม' }} {{ mod.title }}
    {% if rec %}<span class="font-mono text-lg text-slate-400">{{ rec.doc_no }}</span>{% endif %}
  </h1>

  {% if errors %}
  <div class="mb-4 rounded-lg bg-red-50 border border-red-200 text-red-700 px-4 py-3 text-sm">
    <div class="font-semibold mb-1">กรุณาตรวจสอบข้อมูล</div>
    <ul class="list-disc ml-5">{% for e in errors %}<li>{{ e }}</li>{% endfor %}</ul>
  </div>
  {% endif %}

  <form method="post" class="card p-6" autocomplete="off">
    {% if mod.sampling %}
    <div class="mb-6 rounded-lg bg-indigo-50 border border-indigo-200 p-4 grid md:grid-cols-3 gap-3 items-end">
      <div class="md:col-span-2">
        <label class="lbl">ดึงค่าจาก Sampling Plan ที่บันทึกไว้ (ไม่บังคับ)</label>
        <select id="planPicker" class="inp">
          <option value="">— เลือกแผนการสุ่ม —</option>
          {% for p in plans %}<option data-level="{{ p.insp_level }}" data-aql="{{ p.aql_major }}">{{ p.doc_no }} · {{ p.name }} ({{ p.applies_to }}) — Level {{ p.insp_level }}, AQL {{ p.aql_major }}</option>{% endfor %}
        </select>
      </div>
      <a href="{{ url_for('sampling_calc') }}" target="_blank" class="text-sm text-indigo-700 hover:underline">🧮 เปิดตาราง AQL อ้างอิง ↗</a>
    </div>
    {% endif %}

    <div class="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-4">
    {% for f in mod.fields %}
      {% set v = values.get(f.name) %}
      <div class="{{ 'md:col-span-2' if f.full }}">
        <label class="lbl" for="f_{{ f.name }}">{{ f.label }}{% if f.required %} <span class="text-red-500">*</span>{% endif %}</label>
        {% if f.type == 'textarea' %}
          <textarea id="f_{{ f.name }}" name="{{ f.name }}" rows="3" class="inp" {{ 'required' if f.required }}>{{ v if v is not none else '' }}</textarea>
        {% elif f.options %}
          <select id="f_{{ f.name }}" name="{{ f.name }}" class="inp" {{ 'required' if f.required }}>
            {% for o in f.options %}
            <option value="{{ o }}" {{ 'selected' if (v if v is not none else '')|string == o }}>{{ o if o else f.blank }}</option>
            {% endfor %}
          </select>
        {% elif f.type == 'readonly' %}
          <input id="f_{{ f.name }}" value="{{ v if v is not none else '' }}" readonly tabindex="-1"
                 class="inp bg-slate-100 font-semibold text-indigo-700 cursor-not-allowed" placeholder="คำนวณอัตโนมัติ">
        {% else %}
          <input id="f_{{ f.name }}" name="{{ f.name }}" value="{{ v if v is not none else '' }}" class="inp"
                 type="{{ 'date' if f.type == 'date' else ('number' if f.type == 'number' else 'text') }}"
                 {{ 'step=any min=0' if f.type == 'number' }} {{ 'required' if f.required }}>
        {% endif %}
        {% if f.help %}<p class="text-xs text-slate-500 mt-1">{{ f.help }}</p>{% endif %}
      </div>
      {% if mod.sampling and f.name == 're' %}
      <div id="samplingBox" class="md:col-span-2 rounded-lg border border-dashed border-indigo-300 bg-indigo-50/50 px-4 py-3 text-sm text-indigo-900">
        กรอก Lot size, Inspection Level และ AQL เพื่อคำนวณจำนวนตัวอย่างและเกณฑ์ Ac/Re
      </div>
      {% endif %}
    {% endfor %}
    </div>

    <div class="mt-6 pt-5 border-t flex gap-2">
      <button class="btn-primary">💾 บันทึก</button>
      <a href="{{ url_for('mod_view', key=mod.key, rid=rec.id) if rec else url_for('mod_list', key=mod.key) }}" class="btn-secondary">ยกเลิก</a>
    </div>
  </form>
</div>
{% endblock %}
{% block scripts %}
{% if mod.sampling %}
<script>
(function () {
  const $ = id => document.getElementById(id);
  const lot = $('f_lot_size'), lvl = $('f_insp_level'), aql = $('f_aql'), def = $('f_defects_found'), res = $('f_result');
  const box = $('samplingBox');
  const [OK, NG] = {{ mod.pass_fail|list|tojson }};
  async function calc(fromUser) {
    if (!lot.value) { ['f_sample_size', 'f_ac', 'f_re'].forEach(i => $(i).value = ''); return; }
    const url = `{{ url_for('api_sampling') }}?lot=${encodeURIComponent(lot.value)}&level=${encodeURIComponent(lvl.value)}&aql=${encodeURIComponent(aql.value)}`;
    const d = await (await fetch(url)).json();
    if (d.error) { box.innerHTML = '⚠️ ' + d.error; return; }
    $('f_sample_size').value = d.sample_size; $('f_ac').value = d.ac; $('f_re').value = d.re;
    let html = `Code letter <b>${d.code_letter}</b>` +
      (d.plan_letter !== d.code_letter ? ` → ใช้แผนของตัวอักษร <b>${d.plan_letter}</b> ตามลูกศรในตาราง` : '') +
      ` · สุ่มตรวจ <b>${d.sample_size.toLocaleString()}</b> ชิ้น` +
      (d.full_inspection ? ' <span class="text-amber-700">(ตรวจ 100% เพราะจำนวนตัวอย่าง ≥ ขนาดล็อต)</span>' : '') +
      ` · ยอมรับเมื่อพบของเสีย ≤ <b>${d.ac}</b> · ปฏิเสธเมื่อ ≥ <b>${d.re}</b>`;
    if (def.value !== '') {
      const pass = Number(def.value) <= d.ac;
      html += `<div class="mt-1 font-semibold ${pass ? 'text-emerald-700' : 'text-red-700'}">ผลที่คำนวณได้: ${pass ? '✅ ' + OK : '❌ ' + NG} (พบ ${def.value} ชิ้น)</div>`;
      if (fromUser) res.value = pass ? OK : NG;
    }
    box.innerHTML = html;
  }
  [lot, lvl, aql, def].forEach(el => { el.addEventListener('input', () => calc(true)); el.addEventListener('change', () => calc(true)); });
  const picker = $('planPicker');
  picker && picker.addEventListener('change', () => {
    const o = picker.selectedOptions[0];
    if (o && o.dataset.level) { lvl.value = o.dataset.level; aql.value = o.dataset.aql; calc(true); }
  });
  calc(false);
})();
</script>
{% endif %}
{% endblock %}
"""

TEMPLATES["view.html"] = r"""{% extends "base.html" %}{% import "macros.html" as m %}
{% block title %}{{ rec.doc_no }} · {{ mod.title }}{% endblock %}
{% block content %}
<a href="{{ url_for('mod_list', key=mod.key) }}" class="text-sm text-slate-500 hover:text-indigo-600 print:hidden">← {{ mod.title }}</a>
<div class="flex flex-wrap items-start justify-between gap-3 mt-1 mb-5">
  <div>
    <div class="text-sm text-slate-500">{{ mod.icon }} {{ mod.title }}</div>
    <h1 class="text-2xl font-bold font-mono flex items-center gap-3">{{ rec.doc_no }}
      {% if mod.status_field %}<span class="font-sans">{{ m.badge(rec[mod.status_field]) }}</span>{% endif %}
      {% if is_overdue %}<span class="font-sans text-xs px-2 py-0.5 rounded-full bg-red-600 text-white">⏰ เกินกำหนด</span>{% endif %}
    </h1>
    <div class="text-xs text-slate-400 mt-1">สร้างเมื่อ {{ rec.created_at }} · แก้ไขล่าสุด {{ rec.updated_at }}</div>
  </div>
  <div class="flex flex-wrap gap-2 print:hidden">
    {% for label, url in actions %}<a href="{{ url }}" class="btn-secondary">{{ label }}</a>{% endfor %}
    <button onclick="window.print()" class="btn-secondary">🖨 พิมพ์</button>
    <a href="{{ url_for('mod_edit', key=mod.key, rid=rec.id) }}" class="btn-primary">✏️ แก้ไข</a>
    <form method="post" action="{{ url_for('mod_delete', key=mod.key, rid=rec.id) }}" onsubmit="return confirm('ยืนยันการลบ {{ rec.doc_no }} ? (ลบแล้วกู้คืนไม่ได้)')">
      <button class="btn-danger">🗑 ลบ</button>
    </form>
  </div>
</div>

{% if mod.sampling and rec.sample_size is not none %}
<div class="grid grid-cols-2 md:grid-cols-5 gap-3 mb-4">
  {% for label, value in [('Lot size', rec.lot_size|nf), ('Level / AQL', (rec.insp_level or '-') ~ ' / ' ~ (rec.aql or '-')),
                           ('จำนวนตัวอย่าง (n)', rec.sample_size|nf), ('Ac / Re', (rec.ac|nf) ~ ' / ' ~ (rec.re|nf)),
                           ('ของเสียที่พบ', rec.defects_found|nf if rec.defects_found is not none else '-')] %}
  <div class="card p-4"><div class="text-xs text-slate-500">{{ label }}</div><div class="text-xl font-bold mt-1">{{ value }}</div></div>
  {% endfor %}
</div>
{% endif %}

<div class="card p-6 mb-6">
  <dl class="grid grid-cols-1 md:grid-cols-2 gap-x-8 gap-y-4">
    {% for f in mod.fields %}
    <div class="{{ 'md:col-span-2' if f.full }} border-b border-slate-100 pb-3">
      <dt class="text-xs font-medium text-slate-500">{{ f.label }}</dt>
      <dd class="mt-1 text-sm {{ 'whitespace-pre-line' if f.type == 'textarea' }}">{{ m.val(f, rec[f.name]) }}</dd>
    </div>
    {% endfor %}
  </dl>
</div>

{% if ptable %}
<div class="card overflow-hidden mb-6">
  <div class="px-5 py-4 border-b">
    <h2 class="font-semibold">🎯 ตารางแผนการสุ่มตามขนาดล็อต</h2>
    <p class="text-xs text-slate-500">Single sampling · Normal inspection · Level {{ rec.insp_level }} — แสดงเป็น n (Ac/Re)</p>
  </div>
  <div class="overflow-x-auto">
  <table class="min-w-full divide-y divide-slate-100 text-sm">
    <thead class="bg-slate-50"><tr><th class="th">ขนาดล็อต</th><th class="th">Code</th>
      {% for label, a in plan_aqls %}<th class="th">{{ label }}{% if a %} (AQL {{ a }}){% endif %}</th>{% endfor %}</tr></thead>
    <tbody class="divide-y divide-slate-100">
      {% for row in ptable %}
      <tr class="hover:bg-slate-50"><td class="td">{{ row.range }}</td><td class="td font-mono font-semibold">{{ row.letter }}</td>
        {% for p in row.cells %}<td class="td">{% if p %}<b>{{ p.table_sample_size|nf }}</b> <span class="text-slate-500">({{ p.ac }}/{{ p.re }})</span>{% else %}<span class="text-slate-400">n = เท่ากับ Major, Ac 0</span>{% endif %}</td>{% endfor %}
      </tr>
      {% endfor %}
    </tbody>
  </table>
  </div>
</div>
{% endif %}

{% if mod.followups %}
<div class="card p-6">
  <h2 class="font-semibold text-lg mb-4">📌 บันทึกการติดตาม ({{ followups|length }})</h2>
  <form method="post" action="{{ url_for('add_followup', key=mod.key, rid=rec.id) }}" class="grid md:grid-cols-4 gap-3 mb-6 p-4 rounded-lg bg-slate-50 border print:hidden">
    <div><label class="lbl">วันที่</label><input type="date" name="fu_date" value="{{ today }}" class="inp" required></div>
    <div><label class="lbl">ผู้ดำเนินการ / ผู้ติดตาม</label><input name="by_whom" class="inp"></div>
    <div class="md:col-span-2"><label class="lbl">อัปเดตสถานะเป็น</label>
      <select name="status_after" class="inp"><option value="">— ไม่เปลี่ยนสถานะ —</option>
        {% for o in status_options %}<option value="{{ o }}">{{ o }}</option>{% endfor %}</select></div>
    <div class="md:col-span-4"><label class="lbl">รายละเอียดการดำเนินการ / ความคืบหน้า <span class="text-red-500">*</span></label>
      <textarea name="action" rows="2" class="inp" required placeholder="เช่น คัดแยกเสร็จ 120 ชิ้น, ส่ง Rework, Supplier ตอบ 8D แล้ว..."></textarea></div>
    <div class="md:col-span-4"><button class="btn-primary">＋ เพิ่มบันทึกการติดตาม</button></div>
  </form>
  <ol class="relative border-l-2 border-indigo-200 ml-2 space-y-5">
    {% for fu in followups %}
    <li class="ml-6">
      <span class="absolute -left-[9px] mt-1 w-4 h-4 rounded-full bg-indigo-500 ring-4 ring-white"></span>
      <div class="text-xs text-slate-500 flex flex-wrap items-center gap-2">
        <span class="font-semibold text-slate-700">{{ fu.fu_date|thdate }}</span>· {{ fu.by_whom or 'ไม่ระบุผู้ดำเนินการ' }}
        {% if fu.status_after %}<span>→</span>{{ m.badge(fu.status_after) }}{% endif %}
      </div>
      <div class="text-sm mt-1 whitespace-pre-line">{{ fu.action }}</div>
    </li>
    {% else %}
    <li class="ml-6 text-sm text-slate-400">ยังไม่มีบันทึกการติดตาม</li>
    {% endfor %}
  </ol>
</div>
{% endif %}
{% endblock %}
"""

TEMPLATES["nc_tracking.html"] = r"""{% extends "base.html" %}{% import "macros.html" as m %}
{% block title %}ติดตาม NC Product{% endblock %}
{% block content %}
<div class="flex flex-wrap items-end justify-between gap-3 mb-5">
  <div>
    <h1 class="text-2xl font-bold">📌 ติดตาม NC Product</h1>
    <p class="text-slate-500 text-sm">สถานะการกักกัน การตัดสินใจ และความคืบหน้าของ NC แต่ละรายการ</p>
  </div>
  <div class="flex gap-2">
    <a href="{{ url_for('nc_tracking', show='all' if not show_all else None) }}" class="btn-secondary">
      {{ 'แสดงเฉพาะที่ยังไม่ปิด' if show_all else 'แสดงทั้งหมด (รวมที่ปิดแล้ว)' }}</a>
    <a href="{{ url_for('mod_new', key='nc') }}" class="btn-primary">＋ บันทึก NC</a>
  </div>
</div>

<div class="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-5">
  <div class="card p-4"><div class="text-xs text-slate-500">NC ที่ยังไม่ปิด</div><div class="text-3xl font-bold mt-1">{{ summary.open }}</div></div>
  <div class="card p-4"><div class="text-xs text-slate-500">เกินกำหนด</div><div class="text-3xl font-bold mt-1 {{ 'text-red-600' if summary.overdue }}">{{ summary.overdue }}</div></div>
  <div class="card p-4"><div class="text-xs text-slate-500">จำนวนชิ้นงานที่ค้าง</div><div class="text-3xl font-bold mt-1">{{ summary.qty|nf or 0 }}</div></div>
  <div class="card p-4"><div class="text-xs text-slate-500">อายุเฉลี่ย (วัน)</div><div class="text-3xl font-bold mt-1">{{ summary.avg_age }}</div></div>
</div>

{% if by_disp %}
<div class="card p-4 mb-5">
  <div class="text-sm font-semibold mb-3">แยกตามการตัดสินใจ (Disposition) — เฉพาะที่ยังไม่ปิด</div>
  <div class="flex flex-wrap gap-2">
    {% for d in by_disp %}
    <div class="rounded-lg border bg-slate-50 px-3 py-2 text-sm"><span class="font-semibold">{{ d.disposition or 'ไม่ระบุ' }}</span>
      <span class="text-slate-500">· {{ d.n }} รายการ · {{ d.qty|nf or 0 }} หน่วย</span></div>
    {% endfor %}
  </div>
</div>
{% endif %}

<div class="card overflow-hidden">
  <div class="overflow-x-auto">
  <table class="min-w-full divide-y divide-slate-200">
    <thead class="bg-slate-50"><tr>
      <th class="th">เลขที่</th><th class="th">วันที่พบ</th><th class="th">สินค้า / Lot</th><th class="th">ข้อบกพร่อง</th>
      <th class="th text-right">จำนวน</th><th class="th">Disposition</th><th class="th">ผู้รับผิดชอบ</th>
      <th class="th">กำหนด</th><th class="th">อายุ</th><th class="th">ความคืบหน้า</th><th class="th">ติดตามล่าสุด</th>
    </tr></thead>
    <tbody class="divide-y divide-slate-100">
      {% for r in rows %}
      <tr class="cursor-pointer {{ 'bg-red-50/70 hover:bg-red-50' if r.is_overdue else 'hover:bg-indigo-50/50' }}"
          onclick="location.href='{{ url_for('mod_view', key='nc', rid=r.id) }}'">
        <td class="td font-mono font-semibold text-indigo-700">{{ r.doc_no }}</td>
        <td class="td">{{ r.found_date|thdate }}</td>
        <td class="td"><div class="font-medium">{{ r.product_name }}</div><div class="text-xs text-slate-400">{{ r.lot_no or '-' }} · {{ r.source or '' }}</div></td>
        <td class="td max-w-[200px] truncate">{{ r.defect_type }}</td>
        <td class="td text-right">{{ r.qty_nc|nf }} {{ r.unit or '' }}</td>
        <td class="td">{{ r.disposition or '-' }}</td>
        <td class="td">{{ r.responsible_dept or '-' }}</td>
        <td class="td">{% if r.due_date %}{{ r.due_date|thdate }}{% if r.is_overdue %}<div class="text-[11px] text-red-600 font-semibold">เกิน {{ r.over_days }} วัน</div>{% endif %}{% else %}-{% endif %}</td>
        <td class="td">{{ r.age }} วัน</td>
        <td class="td min-w-[170px]">
          <div class="flex items-center gap-2">{{ m.badge(r.status) }}</div>
          <div class="mt-1.5 h-1.5 w-36 rounded-full bg-slate-100 overflow-hidden"><div class="h-full {{ 'bg-emerald-500' if r.progress == 100 else 'bg-indigo-500' }}" style="width: {{ r.progress }}%"></div></div>
        </td>
        <td class="td max-w-[240px]">
          {% if r.last_fu %}<div class="text-xs text-slate-400">{{ r.last_fu|thdate }} · {{ r.fu_count }} ครั้ง</div><div class="truncate text-sm">{{ r.last_action }}</div>
          {% else %}<span class="text-xs text-amber-600">ยังไม่มีการติดตาม</span>{% endif %}
        </td>
      </tr>
      {% else %}
      <tr><td colspan="11" class="text-center text-slate-400 py-12">🎉 ไม่มี NC ค้างอยู่</td></tr>
      {% endfor %}
    </tbody>
  </table>
  </div>
</div>
<p class="text-xs text-slate-400 mt-3">คลิกที่รายการเพื่อเพิ่มบันทึกการติดตามและอัปเดตสถานะ · ลำดับสถานะ: {{ steps|join(' → ') }}</p>
{% endblock %}
"""

TEMPLATES["sampling.html"] = r"""{% extends "base.html" %}{% import "macros.html" as m %}
{% block title %}คำนวณ Sampling (AQL){% endblock %}
{% block content %}
<h1 class="text-2xl font-bold">🧮 คำนวณ Sampling Plan (AQL)</h1>
<p class="text-slate-500 text-sm mb-5">อ้างอิง ISO 2859-1 / ANSI/ASQ Z1.4 · Single sampling · Normal inspection</p>

<div class="grid grid-cols-1 lg:grid-cols-3 gap-4 mb-6">
  <form method="get" class="card p-5 space-y-4">
    <div><label class="lbl">ขนาดล็อต (Lot size)</label><input name="lot" type="number" min="2" value="{{ lot or '' }}" class="inp" required autofocus></div>
    <div><label class="lbl">Inspection Level</label>
      <select name="level" class="inp">{% for l in LEVELS %}<option {{ 'selected' if l == level }}>{{ l }}</option>{% endfor %}</select>
      <p class="text-xs text-slate-500 mt-1">ทั่วไปใช้ Level II · S-1 ถึง S-4 ใช้กับการทดสอบแบบทำลาย/ค่าใช้จ่ายสูง</p></div>
    <div><label class="lbl">AQL</label>
      <select name="aql" class="inp">{% for a in AQLS %}<option {{ 'selected' if a == aql }}>{{ a }}</option>{% endfor %}</select></div>
    <button class="btn-primary w-full justify-center">คำนวณ</button>
  </form>

  <div class="card p-6 lg:col-span-2">
    {% if plan and not plan.error %}
    <div class="text-sm text-slate-500">ผลการคำนวณสำหรับล็อต {{ plan.lot_size|nf }} ชิ้น · Level {{ plan.level }} · AQL {{ plan.aql }}</div>
    <div class="grid grid-cols-2 md:grid-cols-4 gap-3 mt-4">
      <div class="rounded-xl bg-slate-50 border p-4"><div class="text-xs text-slate-500">Code Letter</div><div class="text-3xl font-bold">{{ plan.code_letter }}{% if plan.plan_letter != plan.code_letter %}<span class="text-lg text-slate-400"> → {{ plan.plan_letter }}</span>{% endif %}</div></div>
      <div class="rounded-xl bg-indigo-50 border border-indigo-200 p-4"><div class="text-xs text-indigo-700">จำนวนตัวอย่าง (n)</div><div class="text-3xl font-bold text-indigo-700">{{ plan.sample_size|nf }}</div></div>
      <div class="rounded-xl bg-emerald-50 border border-emerald-200 p-4"><div class="text-xs text-emerald-700">Ac (ยอมรับ ≤)</div><div class="text-3xl font-bold text-emerald-700">{{ plan.ac }}</div></div>
      <div class="rounded-xl bg-red-50 border border-red-200 p-4"><div class="text-xs text-red-700">Re (ปฏิเสธ ≥)</div><div class="text-3xl font-bold text-red-700">{{ plan.re }}</div></div>
    </div>
    <ul class="mt-4 text-sm text-slate-600 list-disc ml-5 space-y-1">
      <li>สุ่มตัวอย่าง <b>{{ plan.sample_size|nf }}</b> ชิ้น จากล็อต ถ้าพบของเสีย <b>≤ {{ plan.ac }}</b> ชิ้น → <span class="text-emerald-700 font-semibold">ยอมรับล็อต</span>, ถ้าพบ <b>≥ {{ plan.re }}</b> ชิ้น → <span class="text-red-700 font-semibold">ปฏิเสธล็อต</span></li>
      {% if plan.plan_letter != plan.code_letter %}<li>ตาราง Table II-A มีลูกศรชี้ไปยังแผนของตัวอักษร {{ plan.plan_letter }} (n = {{ plan.table_sample_size|nf }})</li>{% endif %}
      {% if plan.full_inspection %}<li class="text-amber-700">จำนวนตัวอย่างตามตาราง ({{ plan.table_sample_size|nf }}) ≥ ขนาดล็อต จึงต้องตรวจ 100%</li>{% endif %}
    </ul>
    {% elif plan and plan.error %}
    <div class="text-red-600">⚠️ {{ plan.error }}</div>
    {% else %}
    <div class="h-full flex flex-col items-center justify-center text-slate-400 py-10">
      <div class="text-5xl mb-2">🎯</div><div>กรอกขนาดล็อต เลือก Level และ AQL แล้วกด “คำนวณ”</div>
    </div>
    {% endif %}
  </div>
</div>

<div class="card overflow-hidden mb-6">
  <div class="px-5 py-4 border-b"><h2 class="font-semibold">Table I — Sample size code letters</h2></div>
  <div class="overflow-x-auto">
  <table class="min-w-full text-sm text-center">
    <thead class="bg-slate-50"><tr><th class="th text-left">ขนาดล็อต</th>{% for l in LEVELS %}<th class="th text-center {{ 'bg-indigo-100 text-indigo-700' if l == level }}">{{ l }}</th>{% endfor %}</tr></thead>
    <tbody class="divide-y divide-slate-100">
      {% for row in table1 %}
      <tr class="{{ 'bg-indigo-50' if row.hit }}"><td class="td text-left">{{ row.range }}</td>
        {% for ch in row.letters %}<td class="td text-center font-mono {{ 'bg-indigo-600 text-white font-bold rounded' if row.hit and LEVELS[loop.index0] == level }}">{{ ch }}</td>{% endfor %}</tr>
      {% endfor %}
    </tbody>
  </table>
  </div>
</div>

<div class="card overflow-hidden">
  <div class="px-5 py-4 border-b">
    <h2 class="font-semibold">Table II-A — Single sampling plans for normal inspection</h2>
    <p class="text-xs text-slate-500">ค่าในช่องคือ Ac Re · ↓ = ใช้แผนแรกที่อยู่ใต้ลูกศร · ↑ = ใช้แผนแรกที่อยู่เหนือลูกศร · AQL &gt; 10 ใช้กับหน่วยข้อบกพร่องต่อ 100 หน่วยเท่านั้น</p>
  </div>
  <div class="overflow-x-auto">
  <table class="text-[11px] text-center border-collapse">
    <thead class="bg-slate-50"><tr><th class="px-2 py-2 border">Code</th><th class="px-2 py-2 border">n</th>
      {% for a in AQLS %}<th class="px-1.5 py-2 border whitespace-nowrap {{ 'bg-indigo-100 text-indigo-700' if a == aql }}">{{ a }}</th>{% endfor %}</tr></thead>
    <tbody>
      {% for row in table2 %}
      <tr><td class="px-2 py-1 border font-mono font-bold">{{ row.letter }}</td><td class="px-2 py-1 border">{{ row.n|nf }}</td>
        {% for cell in row.cells %}
        <td class="px-1.5 py-1 border whitespace-nowrap
          {{ 'bg-emerald-500 text-white font-bold' if cell.final else ('bg-amber-200 font-bold' if cell.start else ('text-slate-400' if cell.arrow else '')) }}">{{ cell.text }}</td>
        {% endfor %}
      </tr>
      {% endfor %}
    </tbody>
  </table>
  </div>
  <div class="px-5 py-3 text-xs text-slate-500 border-t">
    {% if plan and not plan.error %}<span class="inline-block w-3 h-3 bg-amber-200 align-middle"></span> ช่องเริ่มต้น (Code letter {{ plan.code_letter }}) ·
    <span class="inline-block w-3 h-3 bg-emerald-500 align-middle"></span> แผนที่ใช้จริง ·{% endif %}
    โปรดทวนสอบกับมาตรฐานฉบับจริงก่อนนำไปใช้ในระบบคุณภาพ
  </div>
</div>
{% endblock %}
"""

app.jinja_loader = DictLoader(TEMPLATES)

# =============================================================================
# Navigation / context
# =============================================================================
NAV = [
    ("ภาพรวม", [("แดชบอร์ด", "dashboard", {}, "📊", None)]),
    ("ไลน์ผลิต", [("ปัญหาในไลน์ผลิต", "mod_list", {"key": "line-issues"}, "⚠️", "line-issues")]),
    ("NC Product", [("บันทึก NC Product", "mod_list", {"key": "nc"}, "🚫", None),
                    ("ติดตาม NC Product", "nc_tracking", {}, "📌", "nc")]),
    ("Complaint", [("Customer Complaint", "mod_list", {"key": "complaints"}, "📣", "complaints"),
                   ("Supplier Complaint (SCAR)", "mod_list", {"key": "scar"}, "🏭", "scar")]),
    ("การตรวจสอบ", [("ตรวจสอบสินค้า", "mod_list", {"key": "inspections"}, "🔍", None),
                   ("รับเข้าวัตถุดิบ (IQC)", "mod_list", {"key": "incoming"}, "📦", None)]),
    ("Sampling", [("Sampling Plan", "mod_list", {"key": "sampling-plans"}, "🎯", None),
                  ("คำนวณ AQL", "sampling_calc", {}, "🧮", None)]),
]


def open_count(mod):
    closed = mod["closed"]
    sql = f"SELECT COUNT(*) FROM {mod['table']} WHERE COALESCE({mod['status_field']},'') NOT IN ({','.join('?' * len(closed))})"
    return get_db().execute(sql, closed).fetchone()[0]


@app.context_processor
def inject_nav():
    path = request.path
    nav = []
    for group, items in NAV:
        entries = []
        for label, ep, kw, icon, count_key in items:
            url = url_for(ep, **kw)
            active = path == url or (url != "/" and path.startswith(url))
            count = open_count(MODULES[count_key]) if count_key else 0
            entries.append({"label": label, "url": url, "icon": icon, "active": active, "count": count})
        nav.append((group, entries))
    return {"nav": nav, "today": date.today().isoformat()}


# =============================================================================
# Routes
# =============================================================================
def months_back(n=6):
    y, mth = date.today().year, date.today().month
    out = []
    for _ in range(n):
        out.append((y, mth))
        mth -= 1
        if mth == 0:
            y, mth = y - 1, 12
    return out[::-1]


@app.route("/")
def dashboard():
    db = get_db()
    today = date.today().isoformat()
    cards, overdue = [], []
    for key in ["line-issues", "nc", "complaints", "scar"]:
        mod = MODULES[key]
        rows = [dict(r) for r in db.execute(f"SELECT * FROM {mod['table']}")]
        od = [r for r in rows if is_overdue(mod, r)]
        cards.append({"title": mod["title"], "icon": mod["icon"], "url": url_for("mod_list", key=key, status="__open__"),
                      "total": len(rows), "open": sum(is_open(mod, r) for r in rows), "overdue": len(od)})
        for r in od:
            due = r[mod["due_field"]]
            overdue.append({"doc_no": r["doc_no"], "module": mod["title"], "subject": r.get(mod["subject"]),
                            "resp": r.get(mod.get("resp")), "due": due,
                            "days": (date.today() - date.fromisoformat(due[:10])).days,
                            "url": url_for("mod_view", key=key, rid=r["id"])})
    overdue.sort(key=lambda o: -o["days"])

    # trend chart
    months = months_back(6)
    labels = [f"{TH_MONTHS[mm - 1]} {str(y + 543)[-2:]}" for y, mm in months]
    keys = [f"{y:04d}-{mm:02d}" for y, mm in months]
    colors = {"line-issues": "#f59e0b", "nc": "#ef4444", "complaints": "#6366f1", "scar": "#0ea5e9"}
    datasets = []
    for key, color in colors.items():
        mod = MODULES[key]
        df = mod["date_field"]
        counts = {r[0]: r[1] for r in db.execute(
            f"SELECT substr({df},1,7), COUNT(*) FROM {mod['table']} WHERE {df} >= ? GROUP BY 1", (keys[0] + "-01",))}
        datasets.append({"label": mod["title"], "data": [counts.get(k, 0) for k in keys],
                         "backgroundColor": color, "borderRadius": 4})

    # pass rates this month
    ym = date.today().strftime("%Y-%m")
    rates = []
    for key, label_ok in [("inspections", "ผ่าน"), ("incoming", "ยอมรับ")]:
        mod = MODULES[key]
        ok_val = mod["pass_fail"][0]
        total, ok = db.execute(
            f"SELECT COUNT(*), SUM(CASE WHEN result=? THEN 1 ELSE 0 END) FROM {mod['table']} "
            f"WHERE substr({mod['date_field']},1,7)=? AND COALESCE(result,'')<>''", (ok_val, ym)).fetchone()
        rates.append({"title": mod["title"], "icon": mod["icon"], "url": url_for("mod_list", key=key),
                      "total": total, "ok": ok or 0, "rate": (ok or 0) * 100 / total if total else 0,
                      "label_ok": label_ok})
    nc_qty, nc_cost = db.execute("SELECT SUM(qty_nc), SUM(cost) FROM nc_products WHERE COALESCE(status,'')<>'Closed'").fetchone()

    recent = []
    for key, mod in MODULES.items():
        for r in db.execute(f"SELECT * FROM {mod['table']} ORDER BY id DESC LIMIT 8"):
            r = dict(r)
            recent.append({"doc_no": r["doc_no"], "module": mod["title"], "icon": mod["icon"],
                           "subject": r.get(mod["subject"]), "status": r.get(mod.get("status_field")),
                           "created_at": r["created_at"], "url": url_for("mod_view", key=key, rid=r["id"])})
    recent.sort(key=lambda r: r["created_at"] or "", reverse=True)

    return render_template("dashboard.html", cards=cards, overdue=overdue[:15], recent=recent[:10], rates=rates,
                           chart={"labels": labels, "datasets": datasets}, nc_qty=nc_qty, nc_cost=nc_cost)


PER_PAGE = 25


@app.route("/m/<key>/")
def mod_list(key):
    mod = get_mod(key)
    db = get_db()
    where, params = build_where(mod, request.args)
    total = db.execute(f"SELECT COUNT(*) FROM {mod['table']}{where}", params).fetchone()[0]
    pages = max(1, -(-total // PER_PAGE))
    page = min(max(1, request.args.get("page", 1, type=int)), pages)
    rows = [dict(r) for r in db.execute(f"SELECT * FROM {mod['table']}{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                                        params + [PER_PAGE, (page - 1) * PER_PAGE])]
    for r in rows:
        r["is_overdue"] = is_overdue(mod, r)

    status_opts, sfd = [], status_field_def(mod)
    if sfd:
        if mod.get("closed"):
            status_opts.append(("__open__", "★ ยังไม่ปิดทั้งหมด"))
            if mod.get("due_field"):
                status_opts.append(("__overdue__", "⏰ เกินกำหนด"))
        status_opts += [(o, o) if o else ("__blank__", "(ยังไม่ระบุ)") for o in sfd["options"]]

    args = {k: v for k, v in request.args.items() if k != "page" and v}
    page_url = lambda p: url_for("mod_list", key=key, page=p, **args)
    return render_template("list.html", mod=mod, rows=rows, total=total, page=page, pages=pages,
                           cols=[f for f in mod["fields"] if f["col"]], args=args,
                           status_opts=status_opts, status_label=sfd["label"] if sfd else "",
                           prev_url=page_url(page - 1) if page > 1 else None,
                           next_url=page_url(page + 1) if page < pages else None,
                           export_url=url_for("mod_export", key=key, **args))


@app.route("/m/<key>/export.csv")
def mod_export(key):
    mod = get_mod(key)
    where, params = build_where(mod, request.args)
    rows = get_db().execute(f"SELECT * FROM {mod['table']}{where} ORDER BY id DESC", params).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["เลขที่เอกสาร"] + [f["label"] for f in mod["fields"]] + ["สร้างเมื่อ", "แก้ไขล่าสุด"])
    for r in rows:
        w.writerow([r["doc_no"]] + [r[f["name"]] if r[f["name"]] is not None else "" for f in mod["fields"]]
                   + [r["created_at"], r["updated_at"]])
    fname = f"{mod['table']}_{date.today():%Y%m%d}.csv"
    return Response("﻿" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={fname}"})


@app.route("/m/<key>/new", methods=["GET", "POST"])
def mod_new(key):
    mod = get_mod(key)
    errors = []
    if request.method == "POST":
        data, errors = parse_form(mod, request.form)
        if not errors:
            rid = insert_record(mod, data)
            flash("บันทึกข้อมูลเรียบร้อยแล้ว")
            return redirect(url_for("mod_view", key=key, rid=rid))
        values = data
    else:
        values = default_values(mod)
        names = {f["name"] for f in mod["fields"]}
        values.update({k: v for k, v in request.args.items() if k in names and v not in ("", "None")})
    return render_template("form.html", mod=mod, values=values, rec=None, errors=errors,
                           plans=saved_plans() if mod.get("sampling") else [])


@app.route("/m/<key>/<int:rid>")
def mod_view(key, rid):
    mod = get_mod(key)
    rec = get_rec(mod, rid)
    db = get_db()
    followups = []
    if mod.get("followups"):
        followups = [dict(r) for r in db.execute(
            "SELECT * FROM followups WHERE module=? AND record_id=? ORDER BY fu_date DESC, id DESC", (key, rid))]
    actions = []
    for label, target, mapping, cond in mod.get("actions", []):
        if cond and rec.get(cond[0]) not in cond[1]:
            continue
        params = {}
        for tf, src in mapping.items():
            v = src[1:] if src.startswith("=") else rec.get(src)
            if v not in (None, ""):
                params[tf] = v
        actions.append((label, url_for("mod_new", key=target, **params)))
    ptable, plan_aqls = None, []
    if key == "sampling-plans":
        plan_aqls = [("Critical", rec.get("aql_critical")), ("Major", rec.get("aql_major")),
                     ("Minor", rec.get("aql_minor"))]
        plan_aqls = [(lbl, a) for lbl, a in plan_aqls if a or lbl == "Critical"]
        ptable = plan_table(rec.get("insp_level") or "II", plan_aqls)
    sfd = status_field_def(mod)
    return render_template("view.html", mod=mod, rec=rec, followups=followups, actions=actions,
                           is_overdue=is_overdue(mod, rec), ptable=ptable, plan_aqls=plan_aqls,
                           status_options=[o for o in (sfd["options"] if sfd else []) if o])


@app.route("/m/<key>/<int:rid>/edit", methods=["GET", "POST"])
def mod_edit(key, rid):
    mod = get_mod(key)
    rec = get_rec(mod, rid)
    errors = []
    values = rec
    if request.method == "POST":
        data, errors = parse_form(mod, request.form)
        if not errors:
            data["updated_at"] = now_str()
            sets = ", ".join(f"{c}=?" for c in data)
            get_db().execute(f"UPDATE {mod['table']} SET {sets} WHERE id=?", list(data.values()) + [rid])
            get_db().commit()
            flash("แก้ไขข้อมูลเรียบร้อยแล้ว")
            return redirect(url_for("mod_view", key=key, rid=rid))
        values = {**rec, **data}
    return render_template("form.html", mod=mod, values=values, rec=rec, errors=errors,
                           plans=saved_plans() if mod.get("sampling") else [])


@app.post("/m/<key>/<int:rid>/delete")
def mod_delete(key, rid):
    mod = get_mod(key)
    rec = get_rec(mod, rid)
    db = get_db()
    db.execute(f"DELETE FROM {mod['table']} WHERE id=?", (rid,))
    db.execute("DELETE FROM followups WHERE module=? AND record_id=?", (key, rid))
    db.commit()
    flash(f"ลบ {rec['doc_no']} เรียบร้อยแล้ว")
    return redirect(url_for("mod_list", key=key))


@app.post("/m/<key>/<int:rid>/followup")
def add_followup(key, rid):
    mod = get_mod(key)
    get_rec(mod, rid)
    action = (request.form.get("action") or "").strip()
    if not action:
        flash("กรุณากรอกรายละเอียดการติดตาม", "error")
        return redirect(url_for("mod_view", key=key, rid=rid))
    status_after = (request.form.get("status_after") or "").strip() or None
    sfd = status_field_def(mod)
    if status_after and (not sfd or status_after not in sfd["options"]):
        status_after = None
    db = get_db()
    db.execute("INSERT INTO followups (module, record_id, fu_date, action, by_whom, status_after, created_at) "
               "VALUES (?,?,?,?,?,?,?)",
               (key, rid, request.form.get("fu_date") or date.today().isoformat(), action,
                (request.form.get("by_whom") or "").strip() or None, status_after, now_str()))
    if status_after:
        db.execute(f"UPDATE {mod['table']} SET {mod['status_field']}=?, updated_at=? WHERE id=?",
                   (status_after, now_str(), rid))
    db.commit()
    flash("เพิ่มบันทึกการติดตามแล้ว" + (f" · สถานะเปลี่ยนเป็น {status_after}" if status_after else ""))
    return redirect(url_for("mod_view", key=key, rid=rid))


@app.route("/nc-tracking")
def nc_tracking():
    mod = MODULES["nc"]
    show_all = request.args.get("show") == "all"
    db = get_db()
    sql = ("SELECT n.*, "
           "(SELECT COUNT(*) FROM followups f WHERE f.module='nc' AND f.record_id=n.id) AS fu_count, "
           "(SELECT MAX(fu_date) FROM followups f WHERE f.module='nc' AND f.record_id=n.id) AS last_fu, "
           "(SELECT action FROM followups f WHERE f.module='nc' AND f.record_id=n.id "
           " ORDER BY fu_date DESC, id DESC LIMIT 1) AS last_action "
           "FROM nc_products n" + ("" if show_all else " WHERE COALESCE(n.status,'')<>'Closed'") +
           " ORDER BY CASE WHEN n.status='Closed' THEN 1 ELSE 0 END, COALESCE(n.due_date,'9999'), n.found_date")
    today = date.today()
    rows = []
    for r in db.execute(sql):
        r = dict(r)
        r["is_overdue"] = is_overdue(mod, r)
        try:
            r["age"] = (today - date.fromisoformat(r["found_date"][:10])).days
        except (TypeError, ValueError):
            r["age"] = 0
        if r["is_overdue"]:
            r["over_days"] = (today - date.fromisoformat(r["due_date"][:10])).days
        st = r.get("status") or "Open"
        r["progress"] = round((NC_STEPS.index(st) + 1) * 100 / len(NC_STEPS)) if st in NC_STEPS else 10
        rows.append(r)
    open_rows = [r for r in rows if r.get("status") != "Closed"]
    summary = {"open": len(open_rows), "overdue": sum(r["is_overdue"] for r in open_rows),
               "qty": sum((r["qty_nc"] or 0) for r in open_rows),
               "avg_age": round(sum(r["age"] for r in open_rows) / len(open_rows), 1) if open_rows else 0}
    by_disp = [dict(r) for r in db.execute(
        "SELECT disposition, COUNT(*) AS n, SUM(qty_nc) AS qty FROM nc_products "
        "WHERE COALESCE(status,'')<>'Closed' GROUP BY disposition ORDER BY n DESC")]
    return render_template("nc_tracking.html", rows=rows, summary=summary, by_disp=by_disp,
                           show_all=show_all, steps=NC_STEPS)


@app.route("/sampling")
def sampling_calc():
    lot = request.args.get("lot", "").strip()
    level = request.args.get("level", "II")
    aql = request.args.get("aql", "1.0")
    level = level if level in LEVELS else "II"
    aql = aql if aql in AQLS else "1.0"
    plan = sampling_plan(lot, level, aql) if lot else None
    ok = plan and "error" not in plan

    table1 = []
    for i, (lo, hi) in enumerate(LOT_RANGES):
        hit = ok and lo <= plan["lot_size"] and (hi is None or plan["lot_size"] <= hi)
        table1.append({"range": f"{lo:,} – {hi:,}" if hi else f"{lo:,} ขึ้นไป",
                       "letters": list(LETTER_TABLE[i]), "hit": hit})
    table2 = []
    for r, letter in enumerate(CODE_LETTERS):
        cells = []
        for c, a in enumerate(AQLS):
            cell = _cell(r, c)
            arrow = not isinstance(cell, tuple)
            cells.append({"text": ("↓" if cell == "down" else "↑") if arrow else f"{cell[0]} {cell[1]}",
                          "arrow": arrow,
                          "start": ok and a == aql and letter == plan["code_letter"],
                          "final": ok and a == aql and letter == plan["plan_letter"]})
        table2.append({"letter": letter, "n": SAMPLE_SIZES[r], "cells": cells})
    return render_template("sampling.html", plan=plan, lot=lot, level=level, aql=aql, table1=table1, table2=table2)


@app.route("/api/sampling")
def api_sampling():
    return jsonify(sampling_plan(request.args.get("lot"), request.args.get("level", "II"),
                                 request.args.get("aql", "1.0")))


TEMPLATES["404.html"] = r"""{% extends "base.html" %}{% block title %}ไม่พบหน้า{% endblock %}
{% block content %}<div class="card p-12 text-center"><div class="text-5xl mb-3">🔎</div>
<h1 class="text-xl font-bold">ไม่พบหน้าหรือข้อมูลที่ต้องการ</h1>
<a href="{{ url_for('dashboard') }}" class="btn-primary mt-4">กลับแดชบอร์ด</a></div>{% endblock %}"""


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


# =============================================================================
# Demo data
# =============================================================================
def seed():
    db = get_db()
    if db.execute("SELECT COUNT(*) FROM nc_products").fetchone()[0]:
        print("มีข้อมูลอยู่แล้ว — ข้ามการใส่ข้อมูลตัวอย่าง")
        return
    d = lambda n: (date.today() - timedelta(days=n)).isoformat()
    ins = lambda key, **kw: insert_record(MODULES[key], kw)

    ins("sampling-plans", name="IQC ชิ้นส่วนพลาสติก", applies_to="Plastic parts ทุก Supplier", stage="Incoming",
        insp_level="II", aql_critical="0.065", aql_major="1.0", aql_minor="2.5",
        check_items="1. ตรวจขนาดตาม Drawing\n2. ตรวจสี / รอยขีดข่วน\n3. ตรวจ COA", effective_date=d(120),
        revision="02", approved_by="QA Manager")
    ins("sampling-plans", name="Final Inspection สินค้าสำเร็จรูป", applies_to="FG ทุกรุ่น", stage="Final",
        insp_level="II", aql_major="0.65", aql_minor="1.5", check_items="Appearance, Function test, Packaging, Label",
        effective_date=d(200), revision="05", approved_by="QA Manager")
    ins("sampling-plans", name="ทดสอบแรงดึง (Destructive)", applies_to="Wire harness", stage="In-process",
        insp_level="S-2", aql_major="1.5", check_items="Pull test ตาม WI-QA-012", effective_date=d(90))

    ins("line-issues", issue_date=d(2), shift="A", line="Line 3 - Injection", process="เครื่องฉีด #7",
        product="Cover Case CC-200", lot_no="L2412-031", category="Machine (เครื่องจักร)", severity="High",
        description="ชิ้นงานมีครีบ (Flash) บริเวณขอบ เกิดต่อเนื่องหลังเปลี่ยนแม่พิมพ์", qty_affected=350,
        downtime_min=45, immediate_action="หยุดเครื่อง คัดแยกชิ้นงานย้อนหลัง 2 ชม.", responsible="สมชาย (Production)",
        due_date=d(-3), status="In Progress", reporter="QC Line 3")
    ins("line-issues", issue_date=d(12), shift="B", line="Line 1 - Assembly", product="Motor M-15",
        category="Man (คน)", severity="Medium", description="พนักงานใหม่ประกอบสกรูไม่ครบ 1 ตัว",
        qty_affected=24, immediate_action="ตรวจ 100% งานของกะ B", root_cause="ขาดการ Training ตาม WI",
        corrective_action="ทำ OJT และเพิ่ม Poka-yoke นับสกรู", responsible="หัวหน้ากะ B", due_date=d(5),
        status="Open")
    ins("line-issues", issue_date=d(40), shift="A", line="Line 2 - Painting", product="Panel P-88",
        category="Environment (สภาพแวดล้อม)", severity="Low", description="ฝุ่นติดผิวสี ความชื้นห้องพ่นสูง",
        qty_affected=60, responsible="Maintenance", due_date=d(30), status="Closed",
        corrective_action="เปลี่ยนไส้กรองอากาศ และกำหนด PM ทุกเดือน")

    nc1 = ins("nc", found_date=d(9), source="In-process", product_code="CC-200", product_name="Cover Case CC-200",
              lot_no="L2412-018", qty_nc=180, unit="pcs", defect_type="Short shot", hold_location="Hold Area A / Tag 0412",
              disposition="Sort / Screening", responsible_dept="Production", cost=5400, due_date=d(1), status="In Progress",
              description="พบชิ้นงานฉีดไม่เต็มที่ตำแหน่ง Rib", reporter="QC")
    ins("nc", found_date=d(4), source="Incoming", product_code="RM-PP-01", product_name="เม็ดพลาสติก PP",
        lot_no="S-77812", qty_nc=500, unit="kg", defect_type="ความชื้นเกินสเปก", hold_location="Hold Area RM",
        disposition="Return to Supplier", responsible_dept="Purchasing / QA", due_date=d(-6), status="Hold")
    ins("nc", found_date=d(25), source="Final Inspection", product_name="Motor M-15", lot_no="L2411-102", qty_nc=12,
        unit="pcs", defect_type="เสียงดังผิดปกติ", disposition="Rework", responsible_dept="Production",
        due_date=d(15), status="Closed", cost=1200)
    ins("nc", found_date=d(60), source="Customer Return", product_name="Panel P-88", lot_no="L2410-055", qty_nc=40,
        unit="pcs", defect_type="สีเพี้ยน", disposition="Scrap", responsible_dept="Painting", status="Closed", cost=8000)

    db.execute("INSERT INTO followups (module, record_id, fu_date, action, by_whom, status_after, created_at) VALUES "
               "('nc', ?, ?, 'MRB ประชุม ตัดสินใจคัดแยก 100%', 'QA Manager', 'Under Disposition', ?),"
               "('nc', ?, ?, 'คัดแยกแล้ว 120/180 ชิ้น พบเสียเพิ่ม 15 ชิ้น', 'QC Sorting', 'In Progress', ?)",
               (nc1, d(8), now_str(), nc1, d(3), now_str()))

    ins("complaints", received_date=d(6), customer="ABC Electronics Co., Ltd.", channel="Email", customer_ref="QN-2024-889",
        product="Cover Case CC-200", lot_no="L2411-090", qty_complained=30, category="Quality", severity="High",
        detail="ลูกค้าพบรอยร้าวที่ตำแหน่งยึดสกรู 30 ชิ้นจาก 2,000 ชิ้น", containment="ตรวจ Stock คงคลัง 3 Lot",
        responsible="QA Engineer", due_date=d(-1), status="Investigating")
    ins("complaints", received_date=d(35), customer="XYZ Motor", channel="Phone", product="Motor M-15",
        category="Packaging", severity="Low", detail="กล่องบุบระหว่างขนส่ง", responsible="Logistics",
        due_date=d(28), reply_date=d(29), status="Closed", corrective_action="เพิ่มแผ่นกันกระแทก")

    ins("inspections", insp_date=d(1), insp_type="Final", product="Cover Case CC-200", lot_no="L2412-040",
        lot_size=1000, insp_level="II", aql="1.0", defects_found=1, inspector="QC A")
    ins("inspections", insp_date=d(0), insp_type="Outgoing (OQC)", product="Motor M-15", lot_no="L2412-041",
        lot_size=500, insp_level="II", aql="0.65", defects_found=2, defect_detail="เสียงดัง 2 ตัว", inspector="QC B")
    ins("inspections", insp_date=d(3), insp_type="In-process", product="Panel P-88", lot_no="L2412-022",
        lot_size=3000, insp_level="II", aql="2.5", defects_found=4, inspector="QC A")

    ins("incoming", receive_date=d(4), supplier="Thai Polymer Co.", material_code="RM-PP-01", material_name="เม็ดพลาสติก PP",
        po_no="PO-24-1180", lot_no="S-77812", lot_size=2500, unit="kg", coa="Yes", insp_level="S-3", aql="1.0",
        defects_found=3, defect_detail="ความชื้น 0.35% (สเปก ≤ 0.2%)", inspector="IQC")
    ins("incoming", receive_date=d(2), supplier="Siam Screw", material_code="SC-M4", material_name="สกรู M4x10",
        po_no="PO-24-1201", lot_no="SS-9921", lot_size=20000, unit="pcs", coa="Yes", insp_level="II", aql="0.65",
        defects_found=0, inspector="IQC")

    ins("scar", issue_date=d(3), supplier="Thai Polymer Co.", ref_doc="IQC-รับเข้า S-77812", material="เม็ดพลาสติก PP",
        lot_no="S-77812", qty_affected=2500, severity="High", problem="ความชื้นเกินสเปก ทำให้เกิด Silver streak",
        request_action="8D Report", response_due=d(-4), status="Waiting Reply", issuer="QA Engineer")
    print("ใส่ข้อมูลตัวอย่างเรียบร้อย")


init_db()

if __name__ == "__main__":
    if "--seed" in sys.argv:
        with app.app_context():
            seed()
    app.run(debug=True, host="127.0.0.1", port=5000)
