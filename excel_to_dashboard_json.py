#!/usr/bin/env python3
"""Convert a validated HGH ICU monthly Excel workbook into dashboard JSON.

Designed for the ICU Monthly Report workflow used by the Somaliland HIS project.
The script:
  1. Auto-detects the patient-level ICU monthly data sheet.
  2. Validates required columns and clinician-confirmed diagnosis fields.
  3. Builds All / ICU / HDU dashboard datasets.
  4. Runs reconciliation QA before export.
  5. Writes a per-month JSON file.
  6. Updates one fixed-name combined JSON file so dashboard.js never needs
     a month-specific filename change.

Dependency:
    pip install openpyxl

Example (run from repository root):
    python scripts/excel_to_dashboard_json.py input/ICU_Report_Nov_2026.xlsx

Default outputs:
    data/monthly/2026-11.json
    data/icu_monthly_data_all.json
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean, median
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import openpyxl
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "ERROR: openpyxl is required. Install it with: pip install openpyxl"
    ) from exc


SCHEMA_VERSION = "2.0"
DASHBOARD_NAME = "HGH ICU Monthly Report Dashboard"
WARD_ORDER = ["ICU", "HDU"]
AGE_GROUP_ORDER = ["<18", "18–39", "40–59", "60–79", "80+"]
LOS_GROUP_ORDER = ["1 day", "2–3 days", "4–7 days", "8+ days"]
CATEGORY_ORDER = ["NCD", "Infectious", "Surgery", "Other"]
DISPOSITION_ORDER = [
    "Transfer to General Ward",
    "Death in ICU",
    "Still in Admission",
    "Transfer to Another Facility",
    "Discharge Home From ICU",
]

# Canonical header -> accepted aliases. Add aliases here if a future workbook
# changes only a column label but preserves the same meaning.
COLUMN_ALIASES = {
    "Health ID": ["Health ID", "HealthID"],
    "Inpatient ID": ["Inpatient ID", "inhospid", "Inhospid", "InpatientID"],
    "Ward": ["Ward"],
    "Admitted Date": ["Admitted Date", "Admit Date", "Admission Date"],
    "Age": ["Age"],
    "Sex": ["Sex", "Gender"],
    "Admitted From": ["Admitted From", "Admission Source", "Referral Place"],
    "Status": ["Status"],
    "Discharge Type": ["Discharge Type", "DischargeType"],
    "Discharge Date": ["Discharge Date", "Discharged Date"],
    "Duration (Days)": ["Duration (Days)", "Duration", "LOS", "LOS (Days)"],
    "Primary Diagnosis": ["Primary Diagnosis"],
    "Primary Diagnosis Category": ["Primary Diagnosis Category", "Category"],
    "Primary Diagnosis ICD-10 Chapter": [
        "Primary Diagnosis ICD-10 Chapter",
        "Primary Diagnosis ICD10 Chapter",
        "ICD-10 Chapter",
        "Subcategory",
    ],
    "Age Group": ["Age Group"],
    "Death Flag": ["Death Flag"],
    "Admission Source Display": ["Admission Source Display"],
    "Primary Diagnosis ICD-10 Short Label": [
        "Primary Diagnosis ICD-10 Short Label",
        "ICD-10 Short Label",
    ],
    "Discharge Outcome Display": ["Discharge Outcome Display", "Disposition"],
}

# Strictly required source fields. Helper/display fields can be derived.
REQUIRED_COLUMNS = [
    "Ward",
    "Admitted Date",
    "Age",
    "Sex",
    "Status",
    "Discharge Type",
    "Duration (Days)",
    "Primary Diagnosis",
    "Primary Diagnosis Category",
]

# Used when workbook helper formulas are absent or their cached values are not
# available. These short labels mirror the dashboard terminology.
ICD_LETTER_TO_SHORT_LABEL = {
    "A": "Infectious / Parasitic",
    "B": "Infectious / Parasitic",
    "C": "Neoplasms",
    "D": "Blood / Immune",
    "E": "Endocrine / Metabolic",
    "F": "Mental / Behavioural",
    "G": "Nervous System",
    "H": "Eye / Ear",
    "I": "Circulatory",
    "J": "Respiratory",
    "K": "Digestive",
    "L": "Skin",
    "M": "Musculoskeletal",
    "N": "Genitourinary",
    "O": "Pregnancy / Childbirth",
    "P": "Perinatal",
    "Q": "Congenital",
    "R": "Symptoms / Abnormal Findings",
    "S": "Injury / Poisoning",
    "T": "Injury / Poisoning",
    "V": "External Causes",
    "W": "External Causes",
    "X": "External Causes",
    "Y": "External Causes",
    "Z": "Health Status / Contact",
}


class ValidationError(Exception):
    """Raised when input data fail a safety/QA rule."""


@dataclass
class PatientRecord:
    ward: str
    admitted_date: date
    age: float
    sex: str
    admitted_from: str
    status: str
    discharge_type: str
    discharge_date: Optional[date]
    los_days: float
    primary_diagnosis: str
    diagnosis_category: str
    icd_chapter_full: str
    age_group: str
    death_flag: int
    admission_source: str
    icd_short_label: str
    disposition: str


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def as_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        # Excel serial date (openpyxl usually converts automatically, but keep
        # this fallback for unusual workbooks).
        try:
            return datetime(1899, 12, 30).date() + timedelta(days=int(value))
        except Exception:
            return None
    text = clean_text(value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number):
        return None
    return number


def round1(value: float) -> float:
    return round(float(value), 1)


def round2(value: float) -> float:
    return round(float(value), 2)


def age_group(age: float) -> str:
    if age < 18:
        return "<18"
    if age < 40:
        return "18–39"
    if age < 60:
        return "40–59"
    if age < 80:
        return "60–79"
    return "80+"


def los_group(los_days: float) -> str:
    if los_days <= 1:
        return "1 day"
    if los_days <= 3:
        return "2–3 days"
    if los_days <= 7:
        return "4–7 days"
    return "8+ days"


def normalize_sex(value: Any) -> str:
    text = clean_text(value).lower()
    if text in {"m", "male"}:
        return "Male"
    if text in {"f", "female"}:
        return "Female"
    return clean_text(value) or "Unknown"


def normalize_ward(value: Any) -> str:
    text = clean_text(value).upper()
    if text in {"ICU", "HDU"}:
        return text
    return text


def normalize_category(value: Any) -> str:
    text = clean_text(value)
    key = text.lower()
    mapping = {
        "ncd": "NCD",
        "infectious": "Infectious",
        "surgery": "Surgery",
        "other": "Other",
    }
    return mapping.get(key, text)


def derive_death_flag(discharge_type: Any, disposition: str = "") -> int:
    dtype = clean_text(discharge_type).upper()
    if dtype in {"DTH", "DEATH", "DEAD", "DIED"}:
        return 1
    if clean_text(disposition).lower() == "death in icu":
        return 1
    return 0


def derive_disposition(status: Any, discharge_type: Any) -> str:
    status_text = clean_text(status).lower()
    dtype = clean_text(discharge_type).upper()
    if status_text in {"admitted", "in admission", "current", "active"} and not dtype:
        return "Still in Admission"
    mapping = {
        "TW": "Transfer to General Ward",
        "DTH": "Death in ICU",
        "DEATH": "Death in ICU",
        "DEAD": "Death in ICU",
        "DIED": "Death in ICU",
        "DH": "Discharge Home From ICU",
        "TF": "Transfer to Another Facility",
    }
    if dtype in mapping:
        return mapping[dtype]
    if status_text in {"admitted", "in admission", "current", "active"}:
        return "Still in Admission"
    return clean_text(discharge_type) or "Unknown"


def derive_admission_source(raw_value: Any) -> str:
    text = re.sub(r"\s+", " ", clean_text(raw_value)).strip()
    if not text:
        return "Source Not Captured"
    low = text.lower()
    if low in {"icu", "hdu"}:
        # These values describe an internal critical-care location rather than
        # the source before ICU/HDU admission in the validated workbook logic.
        return "Source Not Captured"
    if low in {"operation theater", "operation theatre", "operating theater", "operating theatre"}:
        return "Operation Theater"
    return text


def extract_icd_code(primary_diagnosis: str) -> str:
    match = re.search(r"\b([A-TV-Z][0-9][0-9A-Z](?:\.[0-9A-Z]+)?)\b", primary_diagnosis.upper())
    return match.group(1) if match else ""


def derive_icd_short_label(primary_diagnosis: str) -> str:
    code = extract_icd_code(primary_diagnosis)
    if not code:
        return "Unknown"
    return ICD_LETTER_TO_SHORT_LABEL.get(code[0], "Unknown")


def find_header_row_and_mapping(ws) -> Tuple[int, Dict[str, int]]:
    """Find a row containing the ICU data headers and map canonical names to cols."""
    max_scan = min(ws.max_row, 30)
    alias_to_canonical: Dict[str, str] = {}
    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            alias_to_canonical[alias.strip().lower()] = canonical

    best: Tuple[int, Dict[str, int]] = (0, {})
    for r in range(1, max_scan + 1):
        mapping: Dict[str, int] = {}
        for c in range(1, ws.max_column + 1):
            value = clean_text(ws.cell(r, c).value)
            if not value:
                continue
            canonical = alias_to_canonical.get(value.lower())
            if canonical and canonical not in mapping:
                mapping[canonical] = c
        if len(mapping) > len(best[1]):
            best = (r, mapping)
    return best


def detect_data_sheet(workbook) -> Tuple[str, int, Dict[str, int]]:
    candidates = []
    for ws in workbook.worksheets:
        header_row, mapping = find_header_row_and_mapping(ws)
        score = sum(1 for col in REQUIRED_COLUMNS if col in mapping)
        candidates.append((score, len(mapping), ws.title, header_row, mapping))
    candidates.sort(reverse=True)
    if not candidates or candidates[0][0] < len(REQUIRED_COLUMNS):
        details = ", ".join(f"{name}: {score}/{len(REQUIRED_COLUMNS)} required" for score, _, name, _, _ in candidates[:5])
        raise ValidationError(
            "Could not find a patient-level ICU data sheet containing all required columns. "
            f"Best matches: {details}"
        )
    _, _, sheet_name, header_row, mapping = candidates[0]
    return sheet_name, header_row, mapping


def row_value(ws, row: int, mapping: Dict[str, int], canonical: str) -> Any:
    col = mapping.get(canonical)
    return ws.cell(row, col).value if col else None


def load_records(path: Path, sheet_override: Optional[str] = None) -> Tuple[List[PatientRecord], str]:
    # data_only=True uses cached Excel formula results. Helper fields are derived
    # below when those caches are blank, so the script remains robust.
    wb = openpyxl.load_workbook(path, data_only=True, read_only=False)

    if sheet_override:
        if sheet_override not in wb.sheetnames:
            raise ValidationError(
                f"Sheet '{sheet_override}' not found. Available sheets: {', '.join(wb.sheetnames)}"
            )
        ws = wb[sheet_override]
        header_row, mapping = find_header_row_and_mapping(ws)
        missing = [c for c in REQUIRED_COLUMNS if c not in mapping]
        if missing:
            raise ValidationError(f"Missing required columns in '{sheet_override}': {', '.join(missing)}")
        sheet_name = sheet_override
    else:
        sheet_name, header_row, mapping = detect_data_sheet(wb)
        ws = wb[sheet_name]

    missing = [c for c in REQUIRED_COLUMNS if c not in mapping]
    if missing:
        raise ValidationError(f"Missing required columns: {', '.join(missing)}")

    records: List[PatientRecord] = []
    errors: List[str] = []

    for r in range(header_row + 1, ws.max_row + 1):
        # A true patient row must at least have an admission date or Ward. This
        # avoids counting formula-filled template rows below the data.
        admitted_raw = row_value(ws, r, mapping, "Admitted Date")
        ward_raw = row_value(ws, r, mapping, "Ward")
        if admitted_raw in (None, "") and ward_raw in (None, ""):
            continue

        ward = normalize_ward(ward_raw)
        admitted = as_date(admitted_raw)
        age = as_float(row_value(ws, r, mapping, "Age"))
        los = as_float(row_value(ws, r, mapping, "Duration (Days)"))
        primary_dx = clean_text(row_value(ws, r, mapping, "Primary Diagnosis"))
        category = normalize_category(row_value(ws, r, mapping, "Primary Diagnosis Category"))

        row_errors = []
        if ward not in WARD_ORDER:
            row_errors.append(f"Ward='{ward or '<blank>'}'")
        if admitted is None:
            row_errors.append("invalid Admitted Date")
        if age is None:
            row_errors.append("missing/invalid Age")
        if los is None or los < 0:
            row_errors.append("missing/invalid Duration (Days)")
        if not primary_dx:
            row_errors.append("missing Primary Diagnosis")
        if category not in CATEGORY_ORDER:
            row_errors.append(f"Primary Diagnosis Category='{category or '<blank>'}'")
        if row_errors:
            errors.append(f"Excel row {r}: " + "; ".join(row_errors))
            continue

        helper_age_group = clean_text(row_value(ws, r, mapping, "Age Group"))
        helper_disposition = clean_text(row_value(ws, r, mapping, "Discharge Outcome Display"))
        helper_source = clean_text(row_value(ws, r, mapping, "Admission Source Display"))
        helper_icd_short = clean_text(row_value(ws, r, mapping, "Primary Diagnosis ICD-10 Short Label"))
        helper_icd_full = clean_text(row_value(ws, r, mapping, "Primary Diagnosis ICD-10 Chapter"))
        helper_death = as_float(row_value(ws, r, mapping, "Death Flag"))

        status = clean_text(row_value(ws, r, mapping, "Status"))
        discharge_type = clean_text(row_value(ws, r, mapping, "Discharge Type"))
        disposition = helper_disposition or derive_disposition(status, discharge_type)
        death = int(helper_death) if helper_death in (0, 1) else derive_death_flag(discharge_type, disposition)

        records.append(
            PatientRecord(
                ward=ward,
                admitted_date=admitted,
                age=float(age),
                sex=normalize_sex(row_value(ws, r, mapping, "Sex")),
                admitted_from=clean_text(row_value(ws, r, mapping, "Admitted From")),
                status=status,
                discharge_type=discharge_type,
                discharge_date=as_date(row_value(ws, r, mapping, "Discharge Date")),
                los_days=float(los),
                primary_diagnosis=primary_dx,
                diagnosis_category=category,
                icd_chapter_full=helper_icd_full,
                age_group=helper_age_group or age_group(float(age)),
                death_flag=death,
                admission_source=helper_source or derive_admission_source(row_value(ws, r, mapping, "Admitted From")),
                icd_short_label=helper_icd_short or derive_icd_short_label(primary_dx),
                disposition=disposition,
            )
        )

    if errors:
        preview = "\n".join(errors[:20])
        extra = f"\n... and {len(errors) - 20} more row error(s)." if len(errors) > 20 else ""
        raise ValidationError(
            "Input workbook contains invalid patient rows. Fix these before export:\n"
            + preview
            + extra
        )
    if not records:
        raise ValidationError("No valid ICU/HDU patient rows were found.")

    return records, sheet_name


def infer_reporting_period(records: Sequence[PatientRecord]) -> Tuple[str, str, date, date]:
    months = sorted({(r.admitted_date.year, r.admitted_date.month) for r in records})
    if len(months) != 1:
        labels = [f"{y:04d}-{m:02d}" for y, m in months]
        raise ValidationError(
            "Workbook contains admissions from more than one reporting month: " + ", ".join(labels)
        )
    year, month = months[0]
    period = f"{year:04d}-{month:02d}"
    label = f"{calendar.month_name[month]} {year}"
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    return period, label, start, end


def distribution(
    values: Iterable[str],
    denominator: int,
    preferred_order: Optional[Sequence[str]] = None,
    include_zero_preferred: bool = True,
) -> List[Dict[str, Any]]:
    counts = Counter(values)
    labels: List[str] = []
    if preferred_order:
        labels.extend([x for x in preferred_order if include_zero_preferred or counts.get(x, 0) > 0])
        labels.extend(sorted(k for k in counts if k not in preferred_order))
    else:
        labels = sorted(counts)
    return [
        {
            "label": label,
            "count": int(counts.get(label, 0)),
            "percentage": round1((counts.get(label, 0) / denominator * 100) if denominator else 0),
        }
        for label in labels
    ]


def ranked_counts(values: Iterable[str]) -> List[Dict[str, Any]]:
    counts = Counter(v for v in values if clean_text(v))
    return [
        {"label": label, "count": int(count)}
        for label, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    ]


def date_series(records: Sequence[PatientRecord], start: date, end: date) -> List[Dict[str, Any]]:
    counts = Counter(r.admitted_date for r in records)
    out = []
    current = start
    while current <= end:
        out.append({"date": current.isoformat(), "count": int(counts.get(current, 0))})
        current += timedelta(days=1)
    return out


def numeric_summary(values: Sequence[float]) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    return round2(mean(values)), float(median(values))


def is_currently_admitted(record: PatientRecord) -> bool:
    return record.disposition == "Still in Admission" or clean_text(record.status).lower() in {
        "admitted",
        "in admission",
        "current",
        "active",
    }


def build_dataset(
    records: Sequence[PatientRecord],
    all_records: Sequence[PatientRecord],
    report_start: date,
    report_end: date,
    case_prefix: str,
) -> Dict[str, Any]:
    n = len(records)
    deaths = [r for r in records if r.death_flag == 1]
    ages = [r.age for r in records]
    los_values = [r.los_days for r in records]
    mean_age, median_age = numeric_summary(ages)
    mean_los, median_los = numeric_summary(los_values)
    currently_admitted = sum(1 for r in records if is_currently_admitted(r))

    mortality_by_ward = []
    los_by_ward = []
    selected_wards = [w for w in WARD_ORDER if any(r.ward == w for r in records)]
    for ward in selected_wards:
        wr = [r for r in records if r.ward == ward]
        wd = sum(r.death_flag for r in wr)
        wlos = [r.los_days for r in wr]
        w_mean_los, w_median_los = numeric_summary(wlos)
        mortality_by_ward.append(
            {
                "label": ward,
                "admissions": len(wr),
                "deaths": int(wd),
                "mortalityRate": round1(wd / len(wr) * 100) if wr else 0.0,
            }
        )
        los_by_ward.append(
            {"label": ward, "meanLos": w_mean_los, "medianLos": w_median_los}
        )

    patient_profile = {
        "summary": {
            "totalAdmissions": n,
            "meanAge": mean_age,
            "medianAge": median_age,
            "meanLosDays": mean_los,
            "medianLosDays": median_los,
        },
        "ageGroupDistribution": distribution(
            (r.age_group for r in records), n, AGE_GROUP_ORDER, include_zero_preferred=False
        ),
        "sexDistribution": distribution(
            (r.sex for r in records), n, ["Male", "Female"], include_zero_preferred=False
        ),
        "wardDistribution": distribution(
            (r.ward for r in records), n, WARD_ORDER, include_zero_preferred=False
        ),
        "losDistribution": distribution(
            (los_group(r.los_days) for r in records), n, LOS_GROUP_ORDER, include_zero_preferred=True
        ),
    }

    clinical_profile = {
        "admissionSource": distribution((r.admission_source for r in records), n),
        "disposition": distribution(
            (r.disposition for r in records), n, DISPOSITION_ORDER, include_zero_preferred=False
        ),
        "diagnosisCategory": distribution(
            (r.diagnosis_category for r in records), n, CATEGORY_ORDER, include_zero_preferred=False
        ),
        "icdChapter": distribution((r.icd_short_label for r in records), n),
        "primaryDiagnosisCounts": ranked_counts(r.primary_diagnosis for r in records),
    }

    dn = len(deaths)
    death_ages = [r.age for r in deaths]
    death_los = [r.los_days for r in deaths]
    d_mean_age, d_median_age = numeric_summary(death_ages)
    d_mean_los, d_median_los = numeric_summary(death_los)

    # IDs are deliberately synthetic: no Health ID or inpatient ID is exported.
    death_cases = []
    for idx, r in enumerate(deaths, start=1):
        death_cases.append(
            {
                "caseId": f"{case_prefix}-D{idx:03d}",
                "ageGroup": r.age_group,
                "sex": r.sex,
                "ward": r.ward,
                "admissionSource": r.admission_source,
                "diagnosisCategory": r.diagnosis_category,
                "icdChapter": r.icd_short_label,
                "losDays": int(r.los_days) if float(r.los_days).is_integer() else round2(r.los_days),
                "disposition": r.disposition,
            }
        )

    mortality_review = {
        "summary": {
            "deathCases": dn,
            "mortalityRate": round1(dn / n * 100) if n else 0.0,
            "meanAge": d_mean_age,
            "medianAge": d_median_age,
            "meanLosDays": d_mean_los,
            "medianLosDays": d_median_los,
        },
        "diagnosisCategory": distribution(
            (r.diagnosis_category for r in deaths), dn, CATEGORY_ORDER, include_zero_preferred=True
        ),
        "icdChapter": distribution((r.icd_short_label for r in deaths), dn),
        "losDistribution": distribution(
            (los_group(r.los_days) for r in deaths), dn, LOS_GROUP_ORDER, include_zero_preferred=True
        ),
        "admissionSource": distribution((r.admission_source for r in deaths), dn),
        "primaryDiagnosisCounts": ranked_counts(r.primary_diagnosis for r in deaths),
        "deathCases": death_cases,
    }

    return {
        "overview": {
            "totalAdmissions": n,
            "deaths": dn,
            "mortalityRate": round1(dn / n * 100) if n else 0.0,
            "meanAge": mean_age,
            "medianAge": median_age,
            "meanLosDays": mean_los,
            "medianLosDays": median_los,
            "currentlyAdmitted": currently_admitted,
            "discharged": n - currently_admitted,
        },
        "overviewCharts": {
            "mortalityByWard": mortality_by_ward,
            "admissionsOverTime": date_series(records, report_start, report_end),
            "losByWard": los_by_ward,
        },
        "patientProfile": patient_profile,
        "clinicalProfile": clinical_profile,
        "mortalityReview": mortality_review,
    }


def sum_counts(items: Sequence[Dict[str, Any]]) -> int:
    return sum(int(x.get("count", 0)) for x in items)


def qa_dataset(name: str, dataset: Dict[str, Any]) -> List[Tuple[str, bool, int, int]]:
    expected = int(dataset["overview"]["totalAdmissions"])
    deaths = int(dataset["overview"]["deaths"])
    checks = [
        ("Age distribution", sum_counts(dataset["patientProfile"]["ageGroupDistribution"]), expected),
        ("Sex distribution", sum_counts(dataset["patientProfile"]["sexDistribution"]), expected),
        ("Ward distribution", sum_counts(dataset["patientProfile"]["wardDistribution"]), expected),
        ("LOS distribution", sum_counts(dataset["patientProfile"]["losDistribution"]), expected),
        ("Admission source", sum_counts(dataset["clinicalProfile"]["admissionSource"]), expected),
        ("Disposition", sum_counts(dataset["clinicalProfile"]["disposition"]), expected),
        ("Diagnosis category", sum_counts(dataset["clinicalProfile"]["diagnosisCategory"]), expected),
        ("ICD chapter", sum_counts(dataset["clinicalProfile"]["icdChapter"]), expected),
        ("Mortality diagnosis category", sum_counts(dataset["mortalityReview"]["diagnosisCategory"]), deaths),
        ("Mortality ICD chapter", sum_counts(dataset["mortalityReview"]["icdChapter"]), deaths),
        ("Mortality LOS distribution", sum_counts(dataset["mortalityReview"]["losDistribution"]), deaths),
        ("Mortality admission source", sum_counts(dataset["mortalityReview"]["admissionSource"]), deaths),
        ("Death case detail rows", len(dataset["mortalityReview"]["deathCases"]), deaths),
    ]
    return [(f"{name}: {label}", actual == target, actual, target) for label, actual, target in checks]


def run_qa(period_obj: Dict[str, Any]) -> List[Tuple[str, bool, int, int]]:
    checks: List[Tuple[str, bool, int, int]] = []
    for scope in ("All", "ICU", "HDU"):
        checks.extend(qa_dataset(scope, period_obj["datasets"][scope]))

    # Cross-scope reconciliation.
    all_n = period_obj["datasets"]["All"]["overview"]["totalAdmissions"]
    icu_n = period_obj["datasets"]["ICU"]["overview"]["totalAdmissions"]
    hdu_n = period_obj["datasets"]["HDU"]["overview"]["totalAdmissions"]
    all_d = period_obj["datasets"]["All"]["overview"]["deaths"]
    icu_d = period_obj["datasets"]["ICU"]["overview"]["deaths"]
    hdu_d = period_obj["datasets"]["HDU"]["overview"]["deaths"]
    checks.extend(
        [
            ("Cross-scope: ICU + HDU admissions", icu_n + hdu_n == all_n, icu_n + hdu_n, all_n),
            ("Cross-scope: ICU + HDU deaths", icu_d + hdu_d == all_d, icu_d + hdu_d, all_d),
        ]
    )
    return checks


def make_period_object(records: Sequence[PatientRecord], source_name: str) -> Tuple[str, Dict[str, Any]]:
    period, label, report_start, report_end = infer_reporting_period(records)
    month_abbr = calendar.month_abbr[report_start.month].upper()

    datasets = {}
    datasets["All"] = build_dataset(records, records, report_start, report_end, month_abbr)
    for ward in WARD_ORDER:
        wr = [r for r in records if r.ward == ward]
        datasets[ward] = build_dataset(wr, records, report_start, report_end, month_abbr)

    period_obj = {
        "metadata": {
            "dashboard": DASHBOARD_NAME,
            "sourceWorkbook": source_name,
            "reportingPeriod": period,
            "periodLabel": label,
            "reportStart": report_start.isoformat(),
            "reportCutoff": report_end.isoformat(),
            "dataThrough": report_end.isoformat(),
            "cohortLabel": f"{label} ICU/HDU Admission Cohort",
            "cohortDefinition": (
                f"Patients admitted to ICU/HDU during {label}; outcomes are followed "
                "through the same inpatient admission episode."
            ),
            "unitOfAnalysis": "Inpatient admission episode",
            "mockData": False,
            "privacy": {
                "containsPatientNames": False,
                "containsMobileNumbers": False,
                "containsHealthIds": False,
                "containsInpatientIds": False,
                "deathCaseDetailsAreSynthetic": False,
                "deathCaseIdsAreSynthetic": True,
                "note": (
                    "Aggregate values and de-identified death-case attributes are derived "
                    "from the validated monthly workbook. Synthetic case IDs are used; "
                    "direct patient identifiers are excluded."
                ),
            },
        },
        "datasets": datasets,
    }
    return period, period_obj


def blank_combined() -> Dict[str, Any]:
    return {
        "metadata": {
            "dashboard": DASHBOARD_NAME,
            "schemaVersion": SCHEMA_VERSION,
            "defaultReportingPeriod": "",
            "availableReportingPeriods": [],
            "privacy": {
                "containsPatientNames": False,
                "containsMobileNumbers": False,
                "containsHealthIds": False,
                "containsInpatientIds": False,
            },
        },
        "filters": {
            "month": {"default": "", "options": []},
            "ward": {"default": "All", "options": ["All", "ICU", "HDU"]},
        },
        "periods": {},
    }


def update_combined(combined_path: Path, period: str, period_obj: Dict[str, Any]) -> Dict[str, Any]:
    if combined_path.exists():
        with combined_path.open("r", encoding="utf-8") as f:
            combined = json.load(f)
        if not isinstance(combined, dict) or "periods" not in combined:
            raise ValidationError(
                f"Existing combined JSON is not compatible with schema {SCHEMA_VERSION}: {combined_path}"
            )
    else:
        combined = blank_combined()

    combined.setdefault("periods", {})[period] = period_obj
    periods = sorted(combined["periods"].keys())
    default_period = periods[-1]

    combined.setdefault("metadata", {})["dashboard"] = DASHBOARD_NAME
    combined["metadata"]["schemaVersion"] = SCHEMA_VERSION
    combined["metadata"]["defaultReportingPeriod"] = default_period
    combined["metadata"]["availableReportingPeriods"] = periods
    combined["metadata"]["privacy"] = {
        "containsPatientNames": False,
        "containsMobileNumbers": False,
        "containsHealthIds": False,
        "containsInpatientIds": False,
    }

    combined.setdefault("filters", {})["month"] = {
        "default": default_period,
        "options": [
            {
                "value": p,
                "label": combined["periods"][p].get("metadata", {}).get("periodLabel", p),
            }
            for p in periods
        ],
    }
    combined["filters"]["ward"] = {"default": "All", "options": ["All", "ICU", "HDU"]}
    return combined


def write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)


def print_qa(checks: Sequence[Tuple[str, bool, int, int]]) -> bool:
    print("\n=== QA SUMMARY ===")
    passed = True
    for label, ok, actual, expected in checks:
        passed = passed and ok
        symbol = "PASS" if ok else "FAIL"
        print(f"[{symbol}] {label}: {actual} (expected {expected})")
    print("==================")
    print("QA PASSED" if passed else "QA FAILED")
    return passed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert a validated ICU monthly Excel workbook into prototype dashboard JSON."
    )
    parser.add_argument("workbook", type=Path, help="Validated monthly ICU .xlsx workbook")
    parser.add_argument(
        "--sheet",
        default=None,
        help="Patient-level data sheet name. Default: auto-detect by required headers.",
    )
    parser.add_argument(
        "--monthly-dir",
        type=Path,
        default=Path("data/monthly"),
        help="Directory for per-month JSON files (default: data/monthly)",
    )
    parser.add_argument(
        "--combined",
        type=Path,
        default=Path("data/icu_monthly_data_all.json"),
        help="Fixed combined JSON path (default: data/icu_monthly_data_all.json)",
    )
    parser.add_argument(
        "--no-combine",
        action="store_true",
        help="Write only the monthly JSON; do not create/update the combined JSON.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    workbook = args.workbook.expanduser().resolve()
    if not workbook.exists():
        print(f"ERROR: Workbook not found: {workbook}", file=sys.stderr)
        return 2
    if workbook.suffix.lower() not in {".xlsx", ".xlsm"}:
        print("ERROR: Input must be an .xlsx or .xlsm workbook.", file=sys.stderr)
        return 2

    try:
        records, sheet_name = load_records(workbook, args.sheet)
        period, period_obj = make_period_object(records, workbook.name)
        checks = run_qa(period_obj)
        if not print_qa(checks):
            raise ValidationError("Reconciliation QA failed. No JSON files were written.")

        monthly_path = args.monthly_dir / f"{period}.json"
        write_json(monthly_path, period_obj)

        combined_path: Optional[Path] = None
        if not args.no_combine:
            combined_path = args.combined
            combined = update_combined(combined_path, period, period_obj)
            write_json(combined_path, combined)

        ov = period_obj["datasets"]["All"]["overview"]
        print("\n=== EXPORT COMPLETE ===")
        print(f"Source workbook : {workbook}")
        print(f"Data sheet      : {sheet_name}")
        print(f"Reporting period: {period_obj['metadata']['periodLabel']} ({period})")
        print(f"Admissions      : {ov['totalAdmissions']}")
        print(f"Deaths          : {ov['deaths']}")
        print(f"Mortality rate  : {ov['mortalityRate']}%")
        print(f"Monthly JSON    : {monthly_path.resolve()}")
        if combined_path:
            print(f"Combined JSON   : {combined_path.resolve()}")
        print("=======================")
        return 0

    except ValidationError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"\nUNEXPECTED ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
