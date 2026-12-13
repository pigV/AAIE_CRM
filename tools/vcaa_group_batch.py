"""Stage only the approved 2026 SSCAI groups inside a caller-managed transaction."""
import hashlib
from io import BytesIO
import json
from pathlib import Path

from academic_groups import SOURCE, bind_upload

SHA = "4186834f3707906057fff4443ec240e94c53e6878c921e241b53bad552d6966a"
URL = "https://www.vcaa.vic.edu.au/sites/default/files/2026-12/2026_Senior_Secondary_Completion_Achievement_Information_Comms_02.xlsx"
SCHOOLS = {819: "Haileybury", 848: "St Margaret's Berwick Grammar"}
GROUPS = (
    (228, 819, "boys", "Haileybury College", "男生组", "gender", "KEYSBOROUGH"),
    (229, 819, "girls", "Haileybury Girls College", "女生组", "gender", "KEYSBOROUGH"),
    (227, 819, "pangea", "Haileybury - Pangea Campus", "Pangea 在线校区", "campus", "KEYSBOROUGH"),
    (519, 848, "girls", "St Margaret's School", "女生组", "gender", "BERWICK"),
    (71, 848, "boys", "Berwick Grammar School", "男生组", "gender", "OFFICER"),
)


def extract(path):
    from openpyxl import load_workbook
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA:
        raise ValueError("2026 SSCAI 文件校验失败")
    book = load_workbook(BytesIO(data), read_only=True, data_only=True)
    try:
        rows = list(book["2026 SSCAI"].values)
        headers = next(r for r in rows if r[0] == "School" and r[2] == "Locality")
        return {n: dict(zip(headers, rows[n-1], strict=True)) for n, *_ in GROUPS}
    finally:
        book.close()


def stage(conn, path, stamp, user_id):
    if not conn.in_transaction:
        raise RuntimeError("Requires an explicit transaction")
    records = extract(path)
    for sid, school in SCHOOLS.items():
        if not conn.execute("SELECT id FROM schools WHERE id=? AND school_name=? AND state='VIC' AND deleted_at IS NULL",
                            (sid, school)).fetchone():
            raise ValueError("学校身份已变化")
    note = "2026 SSCAI grouped results | internal reference | SHA256 " + SHA
    prior = conn.execute("SELECT id FROM school_ranking_imports WHERE source_name=? AND notes=?", (SOURCE, note)).fetchall()
    if prior:
        if len(prior) != 1 or conn.execute("""SELECT count(distinct group_id) FROM school_ranking_import_rows
                  WHERE import_id=?""", (prior[0][0],)).fetchone()[0] != len(GROUPS):
            raise ValueError("已有分组批次不完整")
        return prior[0][0]

    def add(table, **fields):
        slots = ",".join("?" for _ in fields)
        return conn.execute(f"INSERT INTO {table}({','.join(fields)}) VALUES({slots})", tuple(fields.values())).lastrowid

    history = conn.execute("""SELECT a.id,a.import_row_id,a.school_name_raw,a.data_year,a.school_id,
                             r.raw_row_json,r.suggested_school_id,r.school_name_raw
                             FROM school_academic_rankings a JOIN school_ranking_import_rows r ON r.id=a.import_row_id
                             WHERE a.school_id IN (819,848) AND a.source_name=?""", (SOURCE,)).fetchall()
    if len(history) != 5 or any((h[2], h[3], h[4], h[6], h[7]) !=
            ("Haileybury Girls College", "2025", 819, 819, "Haileybury Girls College") for h in history):
        raise ValueError("历史版本与已核对的五条记录不一致")
    common = dict(state="VIC", data_year="2026", source_name=SOURCE)
    number = conn.execute("""SELECT COALESCE(MAX(version_number),0)+1 FROM academic_results_versions
                            WHERE state='VIC' AND data_year='2026' AND source_name=?""", (SOURCE,)).fetchone()[0]
    version = dict(version_number=number, version_key=f"academic_results_vic_2026_v{number}")
    if conn.execute("SELECT 1 FROM school_ranking_imports WHERE version_key=?", (version["version_key"],)).fetchone():
        raise ValueError("批次版本已存在")
    params = dict(**common, **version, source_url=URL, source_type="official_academic_results",
                  update_policy="save_as_new_version", updated_at=stamp)
    info = json.dumps(dict(sha256=SHA, total_rows=5, matched_rows=5, schools=2, historical_links=5))
    job = add("data_update_jobs", **params, job_type="academic_results", status="Review required",
              started_at=stamp, triggered_by=user_id, source_period="2026", records_found=5,
              needs_manual_confirmation_count=5, preview_json=info, created_at=stamp, uploaded_file_reference=str(path))
    batch = add("school_ranking_imports", **params, ranking_system="VCE", data_update_job_id=job,
                original_filename=Path(path).name, stored_file_path=str(path), total_rows=5, matched_rows=5,
                import_status="Needs Review", review_status="Needs Review", report_json=info,
                imported_by=user_id, imported_at=stamp, notes=note)
    add("academic_results_versions", **common, **version, update_job_id=job, import_id=batch, status="Review required",
        is_verified=0, created_at=stamp, updated_at=stamp, notes=note)
    for order, (n, sid, code, name, label, kind, locality) in enumerate(GROUPS):
        gid = add("school_academic_groups", school_id=sid, source_name=SOURCE, group_code=code,
                  official_name=name, display_name=label, group_type=kind, locality=locality, display_order=order)
        if sid == 819 and code == "girls":
            for h in history:
                raw = json.loads(h[5])
                if raw.get("School") != name or raw.get("Locality") != locality:
                    raise ValueError("历史分组与地区不一致")
                conn.execute("UPDATE school_academic_rankings SET group_id=? WHERE id=?", (gid, h[0]))
                conn.execute("UPDATE school_ranking_import_rows SET group_id=? WHERE id=?", (gid, h[1]))
        row = {"raw": records[n]}
        if not bind_upload({name: dict(id=gid, official_name=name, locality=locality)}, row):
            raise ValueError("分组原始行不符")
        raw = row.pop("raw")
        add("school_ranking_import_rows", **row, import_id=batch, row_number=n, suggested_school_id=sid,
            suggested_school_name=SCHOOLS[sid], confidence_score=1.0, match_status="Matched",
            ranking_system="VCE", state="VIC", data_year="2026", raw_row_json=json.dumps(raw, ensure_ascii=False),
            review_status="Needs Review", created_at=stamp, updated_at=stamp, notes=label)
    add("audit_logs", user_id=user_id, action_type="academic_results_import_staged", module_name="school_library",
        module_key="school_library", record_id=str(batch), new_value=info, status="success", created_at=stamp)
    return batch
