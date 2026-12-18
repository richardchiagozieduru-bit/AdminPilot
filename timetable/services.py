"""
Timetable services: flexible bell schedules, Excel template generation,
forgiving 3-step upload/preview/commit pipeline, live conflict detection,
single-slot editing, term copying, and Excel export.
"""

import re
from collections import defaultdict
from io import BytesIO

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from django.db import transaction
from django.utils import timezone

from academic.models import Class, ClassStatus
from accounts.models import User
from core.services import write_audit_log

from .models import PeriodSlot, Subject, TimetableEntry, TimetableImportBatch

DEFAULT_PERIODS = [
    {"order": 1, "label": "P1", "start_time": "8:00", "end_time": "8:40", "is_break": False},
    {"order": 2, "label": "P2", "start_time": "8:40", "end_time": "9:20", "is_break": False},
    {"order": 3, "label": "P3", "start_time": "9:20", "end_time": "10:00", "is_break": False},
    {"order": 4, "label": "P4", "start_time": "10:00", "end_time": "10:40", "is_break": False},
    {"order": 5, "label": "BREAK", "start_time": "10:40", "end_time": "11:10", "is_break": True},
    {"order": 6, "label": "P5", "start_time": "11:10", "end_time": "11:50", "is_break": False},
    {"order": 7, "label": "P6", "start_time": "11:50", "end_time": "12:30", "is_break": False},
    {"order": 8, "label": "P7", "start_time": "12:30", "end_time": "1:10", "is_break": False},
    {"order": 9, "label": "P8", "start_time": "1:10", "end_time": "1:50", "is_break": False},
]

DAY_NAMES = {
    "monday": TimetableEntry.DayOfWeek.MONDAY,
    "mon": TimetableEntry.DayOfWeek.MONDAY,
    "tuesday": TimetableEntry.DayOfWeek.TUESDAY,
    "tue": TimetableEntry.DayOfWeek.TUESDAY,
    "tues": TimetableEntry.DayOfWeek.TUESDAY,
    "wednesday": TimetableEntry.DayOfWeek.WEDNESDAY,
    "wed": TimetableEntry.DayOfWeek.WEDNESDAY,
    "thursday": TimetableEntry.DayOfWeek.THURSDAY,
    "thu": TimetableEntry.DayOfWeek.THURSDAY,
    "thur": TimetableEntry.DayOfWeek.THURSDAY,
    "thurs": TimetableEntry.DayOfWeek.THURSDAY,
    "friday": TimetableEntry.DayOfWeek.FRIDAY,
    "fri": TimetableEntry.DayOfWeek.FRIDAY,
    "saturday": TimetableEntry.DayOfWeek.SATURDAY,
    "sat": TimetableEntry.DayOfWeek.SATURDAY,
}

DAY_LABELS = dict(TimetableEntry.DayOfWeek.choices)

BREAK_KEYWORDS = ("break", "lunch", "recess", "snack")
ACTIVITY_KEYWORDS = (
    "sports",
    "sport",
    "extra lessons",
    "extra lesson",
    "extra",
    "assembly",
    "fellowship",
    "students' fellowship",
    "social gathering",
    "club",
    "clubs",
    "chapel",
    "devotion",
    "prep",
    "study",
)
SKIP_TOKENS = {"", "-", "—", "–", "n/a", "none", "school closed", "closed"}
TIME_RANGE_RE = re.compile(
    r"(\d{1,2}:\d{2}(?:\s*[ap]m)?)\s*[-–—to]+\s*(\d{1,2}:\d{2}(?:\s*[ap]m)?)",
    re.IGNORECASE,
)
LEADING_PREFIX_RE = re.compile(r"^[a-z0-9]{1,3}\.\s+", re.IGNORECASE)
INVALID_SHEET_CHARS_RE = re.compile(r"[:\\/?*\[\]]")


class TimetableImportError(Exception):
    """Raised when an uploaded timetable workbook cannot be parsed or committed."""


def _normalize_key(value):
    text = (value or "").strip()
    text = LEADING_PREFIX_RE.sub("", text)
    text = text.lower()
    text = re.sub(r"[-_]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _safe_sheet_title(raw_name, used_titles):
    cleaned = INVALID_SHEET_CHARS_RE.sub(" ", (raw_name or "Class")).strip()
    base = (cleaned or "Class")[:31]
    candidate = base
    suffix = 2
    while candidate.lower() in used_titles:
        tail = f" ({suffix})"
        candidate = f"{base[:31 - len(tail)]}{tail}"
        suffix += 1
    used_titles.add(candidate.lower())
    return candidate


def _parse_period_header(raw_header, fallback_order):
    text = str(raw_header or "").strip()
    if not text:
        return None
    time_match = TIME_RANGE_RE.search(text)
    start_time = ""
    end_time = ""
    label_part = text
    if time_match:
        start_time = re.sub(r"\s+", "", time_match.group(1))
        end_time = re.sub(r"\s+", "", time_match.group(2))
        label_part = (text[: time_match.start()] + " " + text[time_match.end() :]).strip()
    label = re.sub(r"[\s\n\r()]+", " ", label_part).strip(" -–—:/")
    if not label:
        label = f"P{fallback_order}"
    label = label[:60]
    is_break = any(kw in label.lower() for kw in BREAK_KEYWORDS)
    return {
        "order": fallback_order,
        "label": label,
        "start_time": start_time[:20],
        "end_time": end_time[:20],
        "is_break": is_break,
    }


def _parse_day_label(raw_day):
    token = _normalize_key(str(raw_day or ""))
    if not token:
        return None
    first_word = token.split()[0]
    return DAY_NAMES.get(token) if token in DAY_NAMES else DAY_NAMES.get(first_word)


def _parse_cell_value(raw_value, is_break_col=False):
    if is_break_col or raw_value is None:
        return None
    text = str(raw_value).strip()
    if not text:
        return None
    lower = text.lower()
    if lower in SKIP_TOKENS or "school closed" in lower:
        return None
    if lower == "break" or lower.startswith("break\n") or lower.startswith("break "):
        return None
    if lower in ("free", "free period", "free slot"):
        return {
            "entry_type": TimetableEntry.EntryType.FREE,
            "subject_name": "",
            "custom_label": "Free",
            "teacher_name": "",
            "room_name": "",
        }

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first_line = lines[0]
    first_lower = first_line.lower()

    if any(
        first_lower == kw or first_lower.startswith(f"{kw} ") or first_lower.startswith(f"{kw}(")
        for kw in ACTIVITY_KEYWORDS
    ):
        clean_label = re.sub(r"\s+", " ", " ".join(lines)).strip()[:120]
        return {
            "entry_type": TimetableEntry.EntryType.ACTIVITY,
            "subject_name": "",
            "custom_label": clean_label,
            "teacher_name": "",
            "room_name": "",
        }

    subject_name = ""
    teacher_name = ""
    room_name = ""
    if len(lines) >= 2:
        subject_name = lines[0]
        teacher_name = lines[1]
        if len(lines) >= 3:
            room_name = lines[2]
    else:
        single = lines[0]
        parts = None
        for sep in (" / ", " | ", " - "):
            if sep in single:
                parts = [p.strip() for p in single.split(sep) if p.strip()]
                break
        if parts:
            subject_name = parts[0]
            if len(parts) >= 2:
                teacher_name = parts[1]
            if len(parts) >= 3:
                room_name = parts[2]
        else:
            subject_name = single

    subject_name = subject_name.strip()[:100]
    if not subject_name:
        return None
    return {
        "entry_type": TimetableEntry.EntryType.LESSON,
        "subject_name": subject_name,
        "custom_label": "",
        "teacher_name": teacher_name.strip()[:120],
        "room_name": room_name.strip()[:80],
    }


def _build_teacher_matcher(institution_id):
    users = list(
        User.objects.filter(institution_id=institution_id, is_active=True).only(
            "id", "full_name", "email"
        )
    )
    by_full = {}
    by_email = {}
    by_first = defaultdict(list)
    by_last = defaultdict(list)
    for u in users:
        full_norm = _normalize_key(u.full_name)
        if full_norm:
            by_full[full_norm] = u
            parts = full_norm.split()
            by_first[parts[0]].append(u)
            by_last[parts[-1]].append(u)
        if u.email:
            by_email[u.email.strip().lower()] = u

    def match(raw_name):
        if not raw_name:
            return None
        cleaned = re.sub(r"^(mr|mrs|ms|miss|dr|prof)\.?\s+", "", raw_name.strip(), flags=re.IGNORECASE)
        norm = _normalize_key(cleaned)
        if norm in by_email:
            return by_email[norm]
        if norm in by_full:
            return by_full[norm]
        # Unique first-name or last-name match (e.g. "Rachel" or "Sharon")
        first_hits = by_first.get(norm, [])
        if len(first_hits) == 1:
            return first_hits[0]
        last_hits = by_last.get(norm, [])
        if len(last_hits) == 1:
            return last_hits[0]
        return None

    return match


def ensure_default_periods(institution_id, session, term):
    existing = list(
        PeriodSlot.objects.filter(
            institution_id=institution_id, session=session, term=term
        ).order_by("order", "id")
    )
    if existing:
        return existing
    created = []
    for spec in DEFAULT_PERIODS:
        created.append(
            PeriodSlot.objects.create(
                institution_id=institution_id,
                session=session,
                term=term,
                **spec,
            )
        )
    return created


def detect_timetable_conflicts(entries):
    """Detect teacher & room double-bookings across serialized or dict entries.

    A teacher or room appearing in 2+ classes at the same (day, period) with the
    *same subject* is treated as a valid merged/shared session rather than a
    collision.
    """
    by_teacher = defaultdict(list)
    by_room = defaultdict(list)

    for item in entries:
        if item.get("entry_type") != TimetableEntry.EntryType.LESSON:
            continue
        day = item["day_of_week"]
        period_key = item["period_order"]
        period_label = item.get("period_label") or f"P{period_key}"
        teacher_id = item.get("teacher_id")
        teacher_name = (item.get("teacher_name") or "").strip()
        teacher_key = (
            f"id:{teacher_id}"
            if teacher_id
            else (f"name:{_normalize_key(teacher_name)}" if teacher_name else "")
        )
        if teacher_key:
            by_teacher[(day, period_key, period_label, teacher_key)].append(item)

        room_name = (item.get("room_name") or "").strip()
        if room_name:
            by_room[(day, period_key, period_label, _normalize_key(room_name))].append(
                item
            )

    conflicts = []
    merged_sessions = []

    for (day, _p_order, p_label, _t_key), group in sorted(by_teacher.items()):
        class_ids = {g["class_id"] for g in group}
        if len(class_ids) <= 1:
            continue
        subjects = {_normalize_key(g.get("subject_name", "")) for g in group}
        display_teacher = group[0].get("teacher_display") or group[0].get("teacher_name")
        class_names = sorted({g["class_name"] for g in group})
        if len(subjects) == 1:
            merged_sessions.append(
                {
                    "type": "merged",
                    "day_label": DAY_LABELS.get(day, str(day)),
                    "period_label": p_label,
                    "teacher": display_teacher,
                    "subject": group[0].get("subject_name", ""),
                    "classes": class_names,
                }
            )
        else:
            conflicts.append(
                {
                    "type": "teacher",
                    "day_label": DAY_LABELS.get(day, str(day)),
                    "period_label": p_label,
                    "who": display_teacher,
                    "detail": ", ".join(
                        f"{g['class_name']} ({g.get('subject_name', '')})" for g in group
                    ),
                }
            )

    for (day, _p_order, p_label, _r_key), group in sorted(by_room.items()):
        class_ids = {g["class_id"] for g in group}
        if len(class_ids) <= 1:
            continue
        subjects = {_normalize_key(g.get("subject_name", "")) for g in group}
        if len(subjects) > 1:
            conflicts.append(
                {
                    "type": "room",
                    "day_label": DAY_LABELS.get(day, str(day)),
                    "period_label": p_label,
                    "who": group[0].get("room_name", ""),
                    "detail": ", ".join(
                        f"{g['class_name']} ({g.get('subject_name', '')})" for g in group
                    ),
                }
            )

    return conflicts, merged_sessions


def get_term_conflicts(institution_id, session, term):
    qs = (
        TimetableEntry.objects.filter(
            institution_id=institution_id,
            session=session,
            term=term,
        )
        .select_related("klass", "period_slot", "subject", "teacher")
    )
    items = [
        {
            "entry_type": e.entry_type,
            "day_of_week": e.day_of_week,
            "period_order": e.period_slot.order,
            "period_label": e.period_slot.label,
            "class_id": e.klass_id,
            "class_name": e.klass.name,
            "subject_name": e.subject.name if e.subject_id else "",
            "teacher_id": e.teacher_id,
            "teacher_name": e.teacher_name,
            "teacher_display": e.display_teacher,
            "room_name": e.room_name,
        }
        for e in qs
    ]
    return detect_timetable_conflicts(items)


def _find_header_row(ws):
    for row_idx in range(1, min(ws.max_row + 1, 12)):
        first_cell = str(ws.cell(row_idx, 1).value or "").strip().lower()
        if first_cell in ("day", "days", "weekday"):
            return row_idx
    return None


def _style_header_cell(cell, fill_hex="1E3A8A", font_color="FFFFFF"):
    cell.font = Font(bold=True, color=font_color, size=10)
    cell.fill = PatternFill(start_color=fill_hex, end_color=fill_hex, fill_type="solid")
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def build_timetable_template(institution, session=None, term=None):
    """Build a flexible .xlsx template with ONE worksheet per active class."""
    classes = list(
        Class.objects.filter(
            institution_id=institution.pk, status=ClassStatus.ACTIVE
        ).order_by("order", "name")
    )
    periods = []
    existing_map = {}
    if session and term:
        periods = list(
            PeriodSlot.objects.filter(
                institution_id=institution.pk, session=session, term=term
            ).order_by("order", "id")
        )
        entries = TimetableEntry.objects.filter(
            institution_id=institution.pk, session=session, term=term
        ).select_related("subject", "teacher", "period_slot")
        for e in entries:
            existing_map[(e.klass_id, e.day_of_week, e.period_slot_id)] = e

    period_specs = (
        [
            {
                "id": p.pk,
                "order": p.order,
                "label": p.label,
                "start_time": p.start_time,
                "end_time": p.end_time,
                "is_break": p.is_break,
            }
            for p in periods
        ]
        if periods
        else [dict(spec, id=None) for spec in DEFAULT_PERIODS]
    )

    wb = openpyxl.Workbook()
    # Remove default sheet; we add one worksheet per active class.
    default_ws = wb.active
    used_titles = set()

    for klass in classes:
        title = _safe_sheet_title(klass.name, used_titles)
        ws = wb.create_sheet(title=title)
        total_cols = 1 + len(period_specs)

        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
        c1 = ws.cell(1, 1, f"{institution.name} — {klass.name} Timetable")
        c1.font = Font(bold=True, size=13, color="1E293B")
        c1.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[1].height = 24

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
        c2 = ws.cell(
            2,
            1,
            "Tip: You may edit period names/times, add or remove period columns/breaks, or add Saturday. "
            "Write 'Subject / Teacher' (or Subject on line 1, Teacher on line 2), or just 'Subject'. Use 'Free' or leave blank for free slots.",
        )
        c2.font = Font(italic=True, size=9, color="475569")
        c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.row_dimensions[2].height = 28

        day_hdr = ws.cell(3, 1, "DAY")
        _style_header_cell(day_hdr, "0F172A")
        ws.column_dimensions["A"].width = 14
        ws.row_dimensions[3].height = 30

        for idx, spec in enumerate(period_specs, start=2):
            time_str = (
                f"{spec['start_time']}-{spec['end_time']}"
                if spec["start_time"] and spec["end_time"]
                else (spec["start_time"] or spec["end_time"])
            )
            header_text = f"{spec['label']}\n{time_str}" if time_str else spec["label"]
            cell = ws.cell(3, idx, header_text)
            _style_header_cell(cell, "B45309" if spec["is_break"] else "1E3A8A")
            ws.column_dimensions[get_column_letter(idx)].width = 18

        for row_offset, day_val in enumerate(range(5)):  # Mon-Fri by default
            row_idx = 4 + row_offset
            ws.row_dimensions[row_idx].height = 34
            day_cell = ws.cell(row_idx, 1, DAY_LABELS[day_val])
            day_cell.font = Font(bold=True, size=10)
            day_cell.alignment = Alignment(horizontal="center", vertical="center")
            day_cell.fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

            for idx, spec in enumerate(period_specs, start=2):
                cell = ws.cell(row_idx, idx)
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                if spec["is_break"]:
                    cell.value = "BREAK"
                    cell.font = Font(bold=True, color="92400E", size=9)
                    cell.fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
                elif spec["id"] is not None:
                    existing = existing_map.get((klass.pk, day_val, spec["id"]))
                    if existing:
                        if existing.entry_type == TimetableEntry.EntryType.LESSON:
                            teacher_txt = existing.display_teacher
                            cell.value = (
                                f"{existing.subject.name}\n{teacher_txt}"
                                if teacher_txt
                                else existing.subject.name
                            )
                        elif existing.entry_type == TimetableEntry.EntryType.ACTIVITY:
                            cell.value = existing.custom_label
                        else:
                            cell.value = "Free"

    if len(wb.sheetnames) > 1:
        wb.remove(default_ws)
    return wb


def stage_timetable_upload(
    *,
    institution_id,
    session,
    term,
    uploaded_file,
    uploaded_by,
    replace_mode=TimetableImportBatch.ReplaceMode.MATCHED_CLASSES,
):
    """Parse an uploaded .xlsx into a staged TimetableImportBatch for review."""
    try:
        wb = openpyxl.load_workbook(uploaded_file, data_only=True)
    except Exception as exc:
        raise TimetableImportError(
            "Could not read this file as an Excel (.xlsx) workbook."
        ) from exc

    active_classes = list(
        Class.objects.filter(
            institution_id=institution_id, status=ClassStatus.ACTIVE
        ).order_by("order", "name")
    )
    class_by_key = {_normalize_key(c.name): c for c in active_classes}
    existing_subjects = {
        _normalize_key(s.name): s.name
        for s in Subject.objects.filter(institution_id=institution_id)
    }
    match_teacher = _build_teacher_matcher(institution_id)

    matched_sheets = []
    skipped_sheets = []
    canonical_periods = []
    period_key_to_order = {}
    staged_entries = []
    new_subject_names = {}
    matched_teacher_count = 0
    unmatched_teacher_names = set()

    for sheet_name in wb.sheetnames:
        norm_sheet = _normalize_key(sheet_name)
        klass = class_by_key.get(norm_sheet)
        if klass is None:
            skipped_sheets.append(
                {"sheet_name": sheet_name, "reason": "No matching active class"}
            )
            continue

        ws = wb[sheet_name]
        header_row = _find_header_row(ws)
        if header_row is None:
            skipped_sheets.append(
                {"sheet_name": sheet_name, "reason": "Missing DAY header row"}
            )
            continue

        sheet_periods = []
        for col_idx in range(2, ws.max_column + 1):
            raw_hdr = ws.cell(header_row, col_idx).value
            if raw_hdr is None or not str(raw_hdr).strip():
                continue
            parsed_hdr = _parse_period_header(raw_hdr, len(sheet_periods) + 1)
            if not parsed_hdr:
                continue
            p_key = (
                _normalize_key(parsed_hdr["label"]),
                parsed_hdr["start_time"],
                parsed_hdr["end_time"],
            )
            if p_key not in period_key_to_order:
                order = len(canonical_periods) + 1
                period_key_to_order[p_key] = order
                canonical_periods.append(dict(parsed_hdr, order=order))
            sheet_periods.append((col_idx, period_key_to_order[p_key], parsed_hdr))

        if not sheet_periods:
            skipped_sheets.append(
                {"sheet_name": sheet_name, "reason": "No period columns found"}
            )
            continue

        sheet_entry_count = 0
        for row_idx in range(header_row + 1, ws.max_row + 1):
            day_val = _parse_day_label(ws.cell(row_idx, 1).value)
            if day_val is None:
                continue
            for col_idx, p_order, parsed_hdr in sheet_periods:
                parsed_cell = _parse_cell_value(
                    ws.cell(row_idx, col_idx).value,
                    is_break_col=parsed_hdr["is_break"],
                )
                if not parsed_cell:
                    continue

                subject_name = parsed_cell["subject_name"]
                if subject_name:
                    s_key = _normalize_key(subject_name)
                    if s_key not in existing_subjects and s_key not in new_subject_names:
                        new_subject_names[s_key] = subject_name

                teacher_obj = None
                teacher_name = parsed_cell["teacher_name"]
                if teacher_name:
                    teacher_obj = match_teacher(teacher_name)
                    if teacher_obj is not None:
                        matched_teacher_count += 1
                    else:
                        unmatched_teacher_names.add(teacher_name)

                staged_entries.append(
                    {
                        "class_id": klass.pk,
                        "class_name": klass.name,
                        "day_of_week": int(day_val),
                        "day_label": DAY_LABELS[day_val],
                        "period_order": p_order,
                        "period_label": parsed_hdr["label"],
                        "entry_type": parsed_cell["entry_type"],
                        "subject_name": subject_name,
                        "custom_label": parsed_cell["custom_label"],
                        "teacher_id": teacher_obj.pk if teacher_obj else None,
                        "teacher_name": teacher_name,
                        "teacher_display": teacher_obj.full_name if teacher_obj else teacher_name,
                        "room_name": parsed_cell["room_name"],
                    }
                )
                sheet_entry_count += 1

        matched_sheets.append(
            {
                "sheet_name": sheet_name,
                "class_id": klass.pk,
                "class_name": klass.name,
                "entry_count": sheet_entry_count,
            }
        )

    if not matched_sheets:
        raise TimetableImportError(
            "No worksheet names matched any active class in your school. "
            "Download the template or rename your tabs to match your class names."
        )

    conflicts, merged_sessions = detect_timetable_conflicts(staged_entries)
    payload = {
        "matched_sheets": matched_sheets,
        "skipped_sheets": skipped_sheets,
        "periods": canonical_periods,
        "entries": staged_entries,
        "new_subjects": sorted(new_subject_names.values()),
        "matched_teacher_count": matched_teacher_count,
        "unmatched_teacher_names": sorted(unmatched_teacher_names),
        "conflicts": conflicts,
        "merged_sessions": merged_sessions,
    }

    batch = TimetableImportBatch.objects.create(
        institution_id=institution_id,
        session=session,
        term=term,
        uploaded_by=uploaded_by,
        original_filename=(getattr(uploaded_file, "name", "") or "timetable.xlsx")[:255],
        status=TimetableImportBatch.Status.STAGED,
        replace_mode=replace_mode,
        parsed_payload=payload,
    )
    return batch


@transaction.atomic
def commit_timetable_import(batch, actor, ip_address=None):
    """Persist a staged TimetableImportBatch atomically."""
    batch = TimetableImportBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status != TimetableImportBatch.Status.STAGED:
        raise TimetableImportError(
            f"This import batch is already {batch.get_status_display().lower()}."
        )

    payload = batch.parsed_payload or {}
    institution_id = batch.institution_id
    session = batch.session
    term = batch.term

    # 1. Upsert Subjects
    subject_map = {
        _normalize_key(s.name): s
        for s in Subject.objects.filter(institution_id=institution_id)
    }
    for entry in payload.get("entries", []):
        subj_name = (entry.get("subject_name") or "").strip()
        if not subj_name:
            continue
        key = _normalize_key(subj_name)
        if key not in subject_map:
            subj = Subject.objects.create(
                institution_id=institution_id,
                name=subj_name[:100],
                code=re.sub(r"[^A-Z0-9]", "", subj_name.upper())[:10],
            )
            subject_map[key] = subj

    # 2. Sync PeriodSlots for (institution, session, term)
    existing_periods = {
        p.order: p
        for p in PeriodSlot.objects.filter(
            institution_id=institution_id, session=session, term=term
        )
    }
    period_map = {}
    for p_spec in payload.get("periods", []):
        order = int(p_spec["order"])
        if order in existing_periods:
            slot = existing_periods[order]
            slot.label = p_spec["label"][:60]
            slot.start_time = p_spec.get("start_time", "")[:20]
            slot.end_time = p_spec.get("end_time", "")[:20]
            slot.is_break = bool(p_spec.get("is_break", False))
            slot.save(update_fields=["label", "start_time", "end_time", "is_break"])
        else:
            slot = PeriodSlot.objects.create(
                institution_id=institution_id,
                session=session,
                term=term,
                order=order,
                label=p_spec["label"][:60],
                start_time=p_spec.get("start_time", "")[:20],
                end_time=p_spec.get("end_time", "")[:20],
                is_break=bool(p_spec.get("is_break", False)),
            )
        period_map[order] = slot

    # 3. Clear old entries according to replace_mode
    matched_class_ids = [s["class_id"] for s in payload.get("matched_sheets", [])]
    if batch.replace_mode == TimetableImportBatch.ReplaceMode.FULL_TERM:
        TimetableEntry.objects.filter(
            institution_id=institution_id, session=session, term=term
        ).delete()
    else:
        TimetableEntry.objects.filter(
            institution_id=institution_id,
            session=session,
            term=term,
            klass_id__in=matched_class_ids,
        ).delete()

    # 4. Create new TimetableEntry rows
    valid_class_ids = set(
        Class.objects.filter(
            institution_id=institution_id, pk__in=matched_class_ids
        ).values_list("id", flat=True)
    )
    valid_user_ids = set(
        User.objects.filter(institution_id=institution_id).values_list("id", flat=True)
    )

    to_create = []
    seen_keys = set()
    for e in payload.get("entries", []):
        class_id = e["class_id"]
        p_slot = period_map.get(int(e["period_order"]))
        if class_id not in valid_class_ids or p_slot is None:
            continue
        uniq_key = (class_id, int(e["day_of_week"]), p_slot.pk)
        if uniq_key in seen_keys:
            continue
        seen_keys.add(uniq_key)

        subj_name = (e.get("subject_name") or "").strip()
        subj = subject_map.get(_normalize_key(subj_name)) if subj_name else None
        teacher_id = e.get("teacher_id")
        if teacher_id not in valid_user_ids:
            teacher_id = None

        to_create.append(
            TimetableEntry(
                institution_id=institution_id,
                session=session,
                term=term,
                klass_id=class_id,
                day_of_week=int(e["day_of_week"]),
                period_slot=p_slot,
                entry_type=e["entry_type"],
                subject=subj,
                custom_label=(e.get("custom_label") or "")[:120],
                teacher_id=teacher_id,
                teacher_name=(e.get("teacher_name") or "")[:120],
                room_name=(e.get("room_name") or "")[:80],
            )
        )

    TimetableEntry.objects.bulk_create(to_create)

    batch.status = TimetableImportBatch.Status.COMMITTED
    batch.committed_at = timezone.now()
    batch.save(update_fields=["status", "committed_at"])

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="timetable.imported",
        summary=(
            f"Imported timetable '{batch.original_filename}' for {term.name} "
            f"({len(matched_class_ids)} classes, {len(to_create)} slots)"
        ),
        target_type="TimetableImportBatch",
        target_id=str(batch.pk),
        detail={
            "term": term.name,
            "session": session.name,
            "classes": len(matched_class_ids),
            "entries": len(to_create),
            "replace_mode": batch.replace_mode,
        },
        ip_address=ip_address,
    )
    return len(to_create)


@transaction.atomic
def save_single_slot(
    *,
    institution_id,
    session,
    term,
    klass,
    day_of_week,
    period_slot,
    entry_type,
    subject=None,
    new_subject_name="",
    custom_label="",
    teacher=None,
    teacher_name="",
    room_name="",
    notes="",
    actor=None,
    ip_address=None,
):
    if entry_type == TimetableEntry.EntryType.LESSON and not subject and new_subject_name:
        cleaned = new_subject_name.strip()[:100]
        subject = (
            Subject.objects.filter(
                institution_id=institution_id, name__iexact=cleaned
            ).first()
        )
        if subject is None:
            subject = Subject.objects.create(
                institution_id=institution_id,
                name=cleaned,
                code=re.sub(r"[^A-Z0-9]", "", cleaned.upper())[:10],
            )

    defaults = {
        "entry_type": entry_type,
        "subject": subject if entry_type == TimetableEntry.EntryType.LESSON else None,
        "custom_label": (
            custom_label.strip()[:120]
            if entry_type == TimetableEntry.EntryType.ACTIVITY
            else ("Free" if entry_type == TimetableEntry.EntryType.FREE else "")
        ),
        "teacher": teacher if entry_type == TimetableEntry.EntryType.LESSON else None,
        "teacher_name": (
            (teacher.full_name if teacher else teacher_name.strip())[:120]
            if entry_type == TimetableEntry.EntryType.LESSON
            else ""
        ),
        "room_name": room_name.strip()[:80],
        "notes": notes.strip()[:255],
    }

    entry, _created = TimetableEntry.objects.update_or_create(
        institution_id=institution_id,
        session=session,
        term=term,
        klass=klass,
        day_of_week=day_of_week,
        period_slot=period_slot,
        defaults=defaults,
    )
    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="timetable.slot_updated",
        summary=(
            f"Updated {klass.name} {DAY_LABELS.get(day_of_week)} {period_slot.label} "
            f"to {entry.display_title}"
        ),
        target_type="TimetableEntry",
        target_id=str(entry.pk),
        ip_address=ip_address,
    )
    return entry


@transaction.atomic
def clear_single_slot(
    *, institution_id, session, term, klass, day_of_week, period_slot, actor=None, ip_address=None
):
    deleted, _ = TimetableEntry.objects.filter(
        institution_id=institution_id,
        session=session,
        term=term,
        klass=klass,
        day_of_week=day_of_week,
        period_slot=period_slot,
    ).delete()
    if deleted:
        write_audit_log(
            institution_id=institution_id,
            actor=actor,
            action="timetable.slot_cleared",
            summary=f"Cleared {klass.name} {DAY_LABELS.get(day_of_week)} {period_slot.label}",
            target_type="Class",
            target_id=str(klass.pk),
            ip_address=ip_address,
        )
    return deleted


@transaction.atomic
def copy_timetable_to_term(*, institution_id, source_term, target_term, actor=None, ip_address=None):
    source_periods = list(
        PeriodSlot.objects.filter(
            institution_id=institution_id,
            session=source_term.session,
            term=source_term,
        ).order_by("order", "id")
    )
    if not source_periods:
        raise TimetableImportError("The source term has no timetable periods to copy.")

    TimetableEntry.objects.filter(
        institution_id=institution_id,
        session=target_term.session,
        term=target_term,
    ).delete()
    PeriodSlot.objects.filter(
        institution_id=institution_id,
        session=target_term.session,
        term=target_term,
    ).delete()

    period_remap = {}
    for p in source_periods:
        new_p = PeriodSlot.objects.create(
            institution_id=institution_id,
            session=target_term.session,
            term=target_term,
            order=p.order,
            label=p.label,
            start_time=p.start_time,
            end_time=p.end_time,
            is_break=p.is_break,
        )
        period_remap[p.pk] = new_p

    source_entries = TimetableEntry.objects.filter(
        institution_id=institution_id,
        session=source_term.session,
        term=source_term,
    )
    new_entries = [
        TimetableEntry(
            institution_id=institution_id,
            session=target_term.session,
            term=target_term,
            klass_id=e.klass_id,
            day_of_week=e.day_of_week,
            period_slot=period_remap[e.period_slot_id],
            entry_type=e.entry_type,
            subject_id=e.subject_id,
            custom_label=e.custom_label,
            teacher_id=e.teacher_id,
            teacher_name=e.teacher_name,
            room_name=e.room_name,
            notes=e.notes,
        )
        for e in source_entries
    ]
    TimetableEntry.objects.bulk_create(new_entries)

    write_audit_log(
        institution_id=institution_id,
        actor=actor,
        action="timetable.copied",
        summary=f"Copied timetable from {source_term.name} to {target_term.name} ({len(new_entries)} slots)",
        target_type="Term",
        target_id=str(target_term.pk),
        ip_address=ip_address,
    )
    return len(new_entries)


def export_timetable_workbook(institution, session, term):
    """Export live Master + Per-Class worksheets cleanly as .xlsx bytes."""
    classes = list(
        Class.objects.filter(
            institution_id=institution.pk, status=ClassStatus.ACTIVE
        ).order_by("order", "name")
    )
    periods = list(
        PeriodSlot.objects.filter(
            institution_id=institution.pk, session=session, term=term
        ).order_by("order", "id")
    )
    entries = list(
        TimetableEntry.objects.filter(
            institution_id=institution.pk, session=session, term=term
        ).select_related("klass", "period_slot", "subject", "teacher")
    )
    entry_map = {(e.klass_id, e.day_of_week, e.period_slot_id): e for e in entries}
    active_days = sorted({e.day_of_week for e in entries}) or list(range(5))

    wb = openpyxl.Workbook()
    ws_master = wb.active
    ws_master.title = "Master Timetable"
    used_titles = {"master timetable"}

    total_cols = 2 + len(classes)
    ws_master.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    t_cell = ws_master.cell(
        1, 1, f"{institution.name} — Master Timetable ({session.name} · {term.name})"
    )
    t_cell.font = Font(bold=True, size=13)
    ws_master.row_dimensions[1].height = 24

    _style_header_cell(ws_master.cell(3, 1, "DAY"), "0F172A")
    _style_header_cell(ws_master.cell(3, 2, "PERIOD"), "0F172A")
    ws_master.column_dimensions["A"].width = 13
    ws_master.column_dimensions["B"].width = 18
    for idx, klass in enumerate(classes, start=3):
        _style_header_cell(ws_master.cell(3, idx, klass.name), "1E3A8A")
        ws_master.column_dimensions[get_column_letter(idx)].width = 20

    row_idx = 4
    for day in active_days:
        for p in periods:
            ws_master.cell(row_idx, 1, DAY_LABELS[day]).font = Font(bold=True, size=10)
            p_text = f"{p.label}\n{p.time_range}" if p.time_range else p.label
            ws_master.cell(row_idx, 2, p_text).alignment = Alignment(wrap_text=True, vertical="center")
            ws_master.row_dimensions[row_idx].height = 30
            for idx, klass in enumerate(classes, start=3):
                c = ws_master.cell(row_idx, idx)
                c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                if p.is_break:
                    c.value = "BREAK"
                    c.fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
                else:
                    e = entry_map.get((klass.pk, day, p.pk))
                    if e:
                        if e.entry_type == TimetableEntry.EntryType.LESSON:
                            teacher_txt = e.display_teacher
                            c.value = (
                                f"{e.subject.name}\n{teacher_txt}"
                                if teacher_txt
                                else e.subject.name
                            )
                        else:
                            c.value = e.display_title
            row_idx += 1

    # One worksheet per active class
    for klass in classes:
        ws = wb.create_sheet(title=_safe_sheet_title(klass.name, used_titles))
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=1 + len(periods))
        ws.cell(1, 1, f"{institution.name} — {klass.name} ({session.name} · {term.name})").font = Font(bold=True, size=12)
        _style_header_cell(ws.cell(3, 1, "DAY"), "0F172A")
        ws.column_dimensions["A"].width = 14
        for idx, p in enumerate(periods, start=2):
            hdr = f"{p.label}\n{p.time_range}" if p.time_range else p.label
            _style_header_cell(ws.cell(3, idx, hdr), "B45309" if p.is_break else "1E3A8A")
            ws.column_dimensions[get_column_letter(idx)].width = 18

        for r_off, day in enumerate(active_days):
            r = 4 + r_off
            ws.row_dimensions[r].height = 32
            ws.cell(r, 1, DAY_LABELS[day]).font = Font(bold=True, size=10)
            for idx, p in enumerate(periods, start=2):
                c = ws.cell(r, idx)
                c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                if p.is_break:
                    c.value = "BREAK"
                    c.fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
                else:
                    e = entry_map.get((klass.pk, day, p.pk))
                    if e:
                        if e.entry_type == TimetableEntry.EntryType.LESSON:
                            teacher_txt = e.display_teacher
                            c.value = (
                                f"{e.subject.name}\n{teacher_txt}"
                                if teacher_txt
                                else e.subject.name
                            )
                        else:
                            c.value = e.display_title

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
