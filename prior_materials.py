"""First-engagement evidence. Never forward uploads to business record writers."""
from dataclasses import dataclass
from html import escape
import json
import mimetypes
from pathlib import Path
import re
from urllib.parse import quote
from uuid import uuid4

from business_changes.snapshots import read_scope
from nas import NasSafetyError, ensure_within
from security import now_iso
from ui import material_upload_row

# The original link is authoritative for parent submissions, including corrections.
INTENT_SQL = """CASE WHEN s.source_token='manual' THEN
 CASE WHEN json_valid(s.form_data_json) THEN json_extract(s.form_data_json,'$.manual_application_intent') END
 ELSE (SELECT CASE t.intake_type WHEN 'new_student_transfer' THEN 'transfer'
 WHEN 'new_student_progression' THEN 'progression' WHEN 'ordinary_new_application' THEN 'initial' END
 FROM parent_form_tokens t WHERE t.token=s.source_token AND t.student_id=s.student_id
 AND coalesce(t.submitted_at,'')<>'') END"""

TRANSFER_INTAKE_CONFIRMED = 'legacy_transfer_intake_confirmed'
TRANSFER_PENDING_LABEL = '转学申请 · 待签约'


def pending_transfer_engagement(conn, sid, cycle_id=None):
    for table, required in (
        ('students', {'source_token', 'form_data_json', 'deleted_at'}),
        ('parent_form_tokens', {'student_id', 'submitted_at', 'intake_type'}),
    ):
        if not required <= {col[1] for col in conn.execute(f'PRAGMA table_info({table})')}:
            return False
    owner = engagement(conn, sid)
    if not owner or not owner.current or owner.intent != 'transfer':
        return False
    if cycle_id is not None and owner.current_cycle_id != cycle_id:
        return False
    cycle = conn.execute("SELECT cycle_type,status FROM application_cycles WHERE id=?",
                         (owner.current_cycle_id,)).fetchone()
    return bool(cycle and cycle[0] == 'initial' and cycle[1] == 'active')


MODULES = {
    'offer': ('Offer', 'offer', '原学校 Offer（已有录取通知书）'),
    'coe': ('COE + OSHC', 'coe_oshc', '原有 CoE 及 OSHC'),
    'visa': ('Visa', 'visa', '现有签证（Existing Visa）'),
}
FIELDS = {
    'offer': {'school_name':'原学校', 'offer_date':'录取日期', 'course_name':'原课程',
              'course_start_date':'开课日期', 'course_end_date':'结束日期'},
    'coe': {'school_name':'原学校', 'coe_provider':'办学机构', 'coe_course':'课程名称',
            'coe_number':'CoE 编号','coe_start_date':'课程开始','coe_end_date':'课程结束',
            'oshc_company_name':'保险公司','oshc_policy_number':'保单号码',
            'oshc_commencement_date':'保险生效','oshc_expiry_date':'保险到期',
            'caaw_welfare_start_date':'CAAW 开始','caaw_welfare_end_date':'CAAW 结束',
            'coe_issued_date':'CoE 签发日期','oshc_policy_issue_date':'保单签发日期',
            'letter_language_course_name':'语言课程','letter_language_start_date':'语言课程开始',
            'letter_language_end_date':'语言课程结束','letter_main_course_name':'主课学校',
            'letter_main_start_date':'主课开始','letter_main_end_date':'主课结束',
            'letter_year_level':'年级','payment_reference':'收据编号',
            'receipt_date':'收据日期','receipt_amount':'收据金额'},
    'visa': {'visa_type':'签证类别','visa_grant_date':'签发日期','visa_expiry_date':'到期日期'},
}
COE_ARCHIVE_FIELD_TYPES = {
    'school_name': {'COE', 'COE_CAAW', 'CAAW'},
    'coe_course': {'COE'},
    'coe_provider': set(),
    'coe_number': set(),
    'coe_issued_date': set(),
    'oshc_policy_issue_date': set(),
}


def coe_archive_field_types(api, field):
    return COE_ARCHIVE_FIELD_TYPES.get(field, api.EXTRACTION_FIELD_DOCUMENT_TYPES.get(field, set()))


def visible_fields(api, module, kind):
    if module != 'coe':
        return FIELDS[module]
    return {field: label for field, label in FIELDS[module].items()
            if kind in coe_archive_field_types(api, field)}


@dataclass(frozen=True)
class Engagement:
    cycle: int
    intent: str
    current_cycle_id: int | None

    @property
    def current(self):
        return self.current_cycle_id is not None


def engagement(conn, sid, *, archive=False):
    rows = conn.execute(f"""SELECT c.id,c.cycle_type,c.outcome,{INTENT_SQL}
        FROM students s JOIN application_cycles c USING(student_id)
        WHERE s.student_id=? AND s.deleted_at IS NULL ORDER BY c.sequence_no,c.id""", (sid,)).fetchall()
    if not rows:
        return None
    first, kind, outcome, intent = rows[0]
    # An audited intake correction must not make earlier files inaccessible.
    if archive:
        saved = conn.execute('''SELECT intake FROM prior_materials WHERE student_id=?
            AND first_cycle_id=? ORDER BY id LIMIT 1''',(sid,first)).fetchone()
        if saved:
            return Engagement(first, saved[0], None)
    if not intent and kind in ('initial', 'transfer') and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_logs'"
    ).fetchone():
        confirmed = conn.execute("""SELECT 1 FROM audit_logs WHERE action_type=?
            AND module_name='application_cycles' AND record_id=? AND student_id=?
            AND json_valid(new_value) AND json_extract(new_value,'$.intake')='transfer' LIMIT 1""",
            (TRANSFER_INTAKE_CONFIRMED, str(first), str(sid))).fetchone()
        if confirmed:
            intent = 'transfer'
    if intent not in ('transfer','progression') or kind not in ('initial',intent):
        return None
    # Some case activations reuse the initial id. Others explicitly supersede it.
    current_cycle = first if len(rows) == 1 else None
    if (len(rows) == 2 and kind == 'initial' and outcome == 'superseded_by_' + intent
            and rows[1][1] == intent):
        current_cycle = rows[1][0]
    return Engagement(first, intent, current_cycle)


def material_engagements(conn, sid, *, include_archive=False):
    """Resolve original-material targets from the student's actual application rounds."""
    rounds = conn.execute("""
        SELECT c.id,c.sequence_no,c.cycle_type,c.outcome,
               CASE WHEN linked_case.case_type IN ('transfer','progression')
                    THEN linked_case.case_type END AS linked_type
          FROM application_cycles c
          JOIN students s ON s.student_id=c.student_id AND s.deleted_at IS NULL
          LEFT JOIN student_cases linked_case ON linked_case.id=c.source_student_case_id
               AND linked_case.student_id=c.student_id
         WHERE c.student_id=? ORDER BY c.sequence_no,c.id
    """, (sid,)).fetchall()
    if not rounds:
        return {}
    targets = {}
    first = engagement(conn, sid)
    replacement_id = None
    if first:
        if (len(rounds) > 1 and rounds[0]['cycle_type'] == 'initial'
                and rounds[0]['outcome'] == 'superseded_by_' + first.intent
                and rounds[1]['cycle_type'] == first.intent):
            replacement_id = rounds[1]['id']
        targets[first.cycle] = Engagement(first.cycle, first.intent, replacement_id or first.cycle)
    for row in rounds:
        cycle_id = row['id']
        if cycle_id in targets or cycle_id == replacement_id:
            continue
        intent = row['cycle_type'] if row['cycle_type'] in ('transfer', 'progression') else row['linked_type']
        if intent in ('transfer', 'progression'):
            targets[cycle_id] = Engagement(cycle_id, intent, cycle_id)
    if include_archive:
        for row in conn.execute("""
            SELECT first_cycle_id,intake FROM prior_materials
             WHERE student_id=? GROUP BY first_cycle_id,intake ORDER BY MIN(id)
        """, (sid,)):
            cycle_id = row['first_cycle_id']
            targets.setdefault(cycle_id, Engagement(cycle_id, row['intake'], None))
    return targets


def extract(api, module, upload):
    kind = {'offer':'Offer', 'coe':'Other', 'visa':'Visa'}[module]
    details = {}
    source = ''
    try:
        text = api.extract_uploaded_text(upload)
        if module in ('coe','offer'):
            review = api.extraction_review_data(upload,MODULES[module][0])
            source = review['source']
            details = {field:item['value'] for field,item in review['fields'].items()}
        if module == 'coe':
            details['school_name'] = details.get('coe_provider','')
            candidate = review['document_type']
            if candidate in api.module_document_types('COE + OSHC'):
                kind = candidate
            match = re.search(r'(?im)\bCoE\s*(?:code|no\.?|number|id|#)\s*[:#-]?\s*([A-Z0-9-]{5,30})\b', text)
            if match:
                details['coe_number'] = match[1]
        elif module == 'offer':
            details['course_name'] = api.labeled_value(text.splitlines(), ('course name','course'), 120)
            details['course_end_date'] = api.best_context_date(text.splitlines(), ('course end date',))
        else:
            details = api.infer_visa_details(upload, text=text)
            match = re.search(r'(?i)\bsubclass\s*[:(]?\s*(\d{3})\b', text)
            if match:
                details['visa_type'] = 'Subclass ' + match[1]
    except (ValueError, RuntimeError, OSError, LookupError):
        # An unreadable scan still belongs in the archive and needs staff review.
        source = '识别未完成，请人工核对'
    values = {k:str(details.get(k) or '') for k in FIELDS[module]}
    return kind, json.dumps({'kind':kind,'values':values,'source':source}, ensure_ascii=False)


def folder(api, student, module, write=False):
    base = api.nas.require_category_access(student, MODULES[module][0].replace('Visa','VISA'),
                                           write=write, read=not write)
    target = base / 'PriorMaterials'
    if target.is_symlink():
        raise NasSafetyError('原有材料目录无效')
    if write:
        target.mkdir(exist_ok=True)
    return ensure_within(target, base)


def store(api, student, module, files, actor, owner):
    sid = student['student_id']
    if not files or not owner or not owner.current:
        raise ValueError('请核对首次委托与上传文件')
    prepared = []
    for upload in files:
        ext = Path(upload.filename).suffix.lower()
        if not upload.data or ext not in ('.pdf','.docx','.jpg','.jpeg','.png','.txt'):
            raise ValueError('仅支持非空的 PDF、DOCX、JPG、PNG 或 TXT 文件')
        kind, data = extract(api, module, upload)
        prepared.append((upload, uuid4().hex + ext, kind, data))
    dest = folder(api, student, module, True)
    created = []
    try:
        for upload, name, _, _ in prepared:
            path = dest / name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(upload.data)
        with api.db.transaction() as conn:
            if material_engagements(conn, sid).get(owner.cycle) != owner:
                raise ValueError('委托已变化，请刷新后重试')
            inserted = []
            for upload, name, kind, data in prepared:
                cursor = conn.execute("""INSERT INTO prior_materials(student_id,first_cycle_id,intake,module,
                    original_name,stored_name,kind,extracted_json,uploaded_by,uploaded_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (sid,owner.cycle,owner.intent,module,Path(upload.filename).name,name,kind,data,actor,now_iso()))
                inserted.append((kind, cursor.lastrowid))
        # Match the visible sort, including several files with the same name.
        return min(inserted, key=lambda item: (item[0], -item[1]))[1]
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise


def permitted(api, user, module, action):
    label, key, _ = MODULES[module]
    if not api.allowed(user,'students.view') or not api.can_access_module(user,key):
        return False
    if action == 'void':
        return api.can_module_action(user,key,'delete') or api.can_file_manager_action(user,'delete')
    if action in ('download','preview'):
        if module == 'visa':
            return True
        return api.allowed(user, 'offers.manage' if module == 'offer' else 'coe.manage')
    return api.can_review_module_action(user,label,action)


def deliver(api, handler, student, module, row, preview):
    root = folder(api, student, module)
    path = ensure_within(root / row['stored_name'], root)
    api.nas.require_student_file_readable(student,path)
    data = path.read_bytes()
    mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    if preview and path.suffix == '.docx':
        data = '\n'.join(api.docx_preview_text_lines(data)).encode()
        mime = 'text/plain; charset=utf-8'
    if not preview:
        api.db.audit(handler.user,'download','prior_materials',row['id'],str(path),student_id=student['student_id'])
    handler.send_response(200)
    handler.send_header('Content-Type',mime)
    handler.send_header('Content-Length',str(len(data)))
    handler.send_header('Cache-Control','private, no-store')
    handler.send_header('X-Content-Type-Options','nosniff')
    handler.send_header('Content-Security-Policy',"sandbox; default-src 'none'")
    disposition = 'inline' if preview else 'attachment'
    handler.send_header('Content-Disposition',disposition+"; filename*=UTF-8''"+quote(row['original_name'],safe=''))
    handler.end_headers()
    handler.wfile.write(data)


def handle(api, handler, method, sid, module, action, record_id=None):
    read = action in ('download','preview')
    if method != ('GET' if read else 'POST') or (action == 'upload') != (record_id is None):
        return handler.error_page('无效操作',405)
    permission = 'confirm' if action == 'review' else action
    user = handler.user
    if not permitted(api,user,module,'view') or not permitted(api,user,module,permission):
        return handler.error_page('没有原有材料操作权限',403)
    student = handler.student_detail_row(sid)
    if not student:
        return handler.error_page('学生不存在',404)
    with read_scope(api.db) as conn:
        targets = material_engagements(conn, sid, include_archive=read)
        if action == 'upload':
            requested = str(handler.form.get('application_cycle_id') or '').strip()
            writable = [target for target in targets.values() if target.current]
            if requested:
                owner = next((target for target in writable if str(target.current_cycle_id) == requested), None)
            else:
                owner = writable[0] if len(writable) == 1 else None
            if owner is None:
                return handler.error_page('请选择可上传原有材料的转学或升学轮次', 403)
            row = None
        else:
            row = conn.execute("""SELECT * FROM prior_materials
                WHERE id=? AND student_id=? AND module=?""", (record_id, sid, module)).fetchone()
            owner = targets.get(row['first_cycle_id']) if row else None
            if owner is None or (not read and not owner.current):
                return handler.error_page('文件不存在或轮次不可用', 404)
        keys = (record_id, sid, owner.cycle, module)
    try:
        if read:
            return deliver(api,handler,student,module,row,action == 'preview')
        if action == 'upload':
            files = [f for f in handler.files if f.field_name == 'file' and f.filename]
            target = store(api,student,module,files,user['id'],owner)
            message = '已保存原件，请核对识别信息'
        else:
            with api.db.transaction() as conn:
                if material_engagements(conn,sid).get(owner.cycle) != owner:
                    raise ValueError('委托已变化，请刷新')
                if action == 'review':
                    kind = handler.form.get('kind',row['kind'])
                    if module == 'coe':
                        if kind not in api.module_document_types('COE + OSHC'):
                            raise ValueError('请选择文件类型')
                    elif kind != row['kind']:
                        raise ValueError('文件类别不匹配')
                    data = dict(json.loads(row['extracted_json'])['values'])
                    for field, label in visible_fields(api, module, kind).items():
                        if field not in handler.form:
                            continue
                        if field.endswith('_date'):
                            data[field] = api.crm_normalized_date_form_value(handler.form, field, label)
                        else:
                            data[field] = str(handler.form[field]).strip()[:500]
                    result = conn.execute("""UPDATE prior_materials SET kind=?,reviewed_json=?,
                        reviewed_by=?,reviewed_at=? WHERE id=? AND student_id=? AND first_cycle_id=?
                        AND module=? AND reviewed_at IS NULL AND voided_at IS NULL""",
                        (kind,json.dumps(data,ensure_ascii=False),user['id'],now_iso(),*keys))
                    message = '已核对原有材料'
                else:
                    reason = str(handler.form.get('reason','')).strip()
                    if not reason:
                        raise ValueError('请填写作废原因')
                    result = conn.execute("""UPDATE prior_materials SET void_reason=?,voided_by=?,voided_at=?
                        WHERE id=? AND student_id=? AND first_cycle_id=? AND module=? AND voided_at IS NULL""",
                        (reason[:500],user['id'],now_iso(),*keys))
                    message = '已作废，历史原件保留'
                if not result.rowcount:
                    raise ValueError('记录状态已变化，请刷新')
                pending = conn.execute('''SELECT id FROM prior_materials
                    WHERE student_id=? AND first_cycle_id=? AND module=?
                    AND reviewed_at IS NULL AND voided_at IS NULL
                    ORDER BY kind,id DESC LIMIT 1''', (sid,owner.cycle,module)).fetchone()
                target = pending[0] if pending else record_id
    except ValueError as exc:
        return handler.error_page(str(exc),422)
    except (OSError,NasSafetyError):
        return handler.error_page('原有材料目录或文件不可用，请检查存储权限',503)
    return handler.flash_redirect(f'/students/{sid}?tab={module}#prior-{module}-{target}',message)


def panel(api, handler, sid, module, history=False):
    if not permitted(api,getattr(handler,'user',None),module,'view'):
        return ''
    with read_scope(api.db) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='prior_materials'").fetchone():
            return ''
        targets = material_engagements(conn, sid, include_archive=True)
        round_numbers = {row[0]: row[1] for row in conn.execute(
            'SELECT id,sequence_no FROM application_cycles WHERE student_id=?', (sid,),
        )}
        return ''.join(
            _round_panel(api, handler, conn, sid, module, owner,
                         round_numbers[owner.current_cycle_id or owner.cycle], history or not owner.current)
            for owner in sorted(targets.values(),
                                key=lambda owner: round_numbers[owner.current_cycle_id or owner.cycle],
                                reverse=True)
        )


def _round_panel(api, handler, conn, sid, module, owner, sequence, history):
    rows = conn.execute("""SELECT p.*,u.display_name uploader,r.display_name reviewer,v.display_name voider
        FROM prior_materials p JOIN users u ON u.id=p.uploaded_by
        LEFT JOIN users r ON r.id=p.reviewed_by LEFT JOIN users v ON v.id=p.voided_by
        WHERE p.student_id=? AND p.first_cycle_id=? AND p.module=?
        ORDER BY p.voided_at IS NOT NULL,p.reviewed_at IS NOT NULL,p.kind,p.id DESC""",(sid,owner.cycle,module)).fetchall()
    visa_records = []
    if (module == 'offer' and permitted(api, handler.user, 'visa', 'view')
            and permitted(api, handler.user, 'visa', 'preview')):
        visa_records = conn.execute("""SELECT id,original_name FROM prior_materials WHERE student_id=?
            AND first_cycle_id=? AND module='visa' AND voided_at IS NULL ORDER BY id""",
            (sid, owner.cycle)).fetchall()
    if history and not rows:
        return ''
    title = MODULES[module][2]
    base = f'/students/{sid}/prior/{module}'
    csrf = f'<input type="hidden" name="csrf" value="{escape(handler.csrf)}">'
    def can(action):
        return permitted(api,handler.user,module,action)
    panel_anchor = "" if history else f' id="prior-{module}-cycle-{owner.cycle}"'
    parts = [f'<section class="panel"{panel_anchor}><h3>{title}</h3>',
             f'<p>第 {sequence} 轮 · {"转学" if owner.intent=="transfer" else "升学"} · 归档本轮申请前已有的文件。</p>']
    if visa_records:
        parts.append('<h4>原学校签证</h4><ul>')
        for visa_id, original_name in visa_records:
            link = f'/students/{quote(str(sid))}/prior/visa/preview/{visa_id}'
            parts.append(f'<li><a href="{link}" target="_blank" rel="noopener">{escape(original_name)}</a></li>')
        parts.append('</ul>')
    if not history and can('upload'):
        file_input = ('<input type="file" name="file" multiple required '
                      'accept=".pdf,.docx,.txt,.jpg,.jpeg,.png" aria-label="选择原有材料">')
        parts.append(f'<form class="material-upload-form" method="post" enctype="multipart/form-data" '
                     f'action="{base}/upload">{csrf}'
                     f'<input type="hidden" name="application_cycle_id" value="{owner.current_cycle_id}">'
                     f'{material_upload_row(file_input, "上传并核对")}</form>')
    stamp = api.content_created_datetime_display
    first_pending = True
    group = None
    for row in rows:
        rid = row['id']
        void = bool(row['voided_at'])
        done = bool(row['reviewed_at'])
        status = '已核对' if done else '待核对'
        kind_label = api.module_document_type_label('COE + OSHC', row['kind']) if module == 'coe' else row['kind']
        label = '已作废 · 历史文件' if void else f"{status} · {kind_label}"
        anchor = '' if history else f'id="prior-{module}-{rid}"'
        if label != group:
            parts.append(f'<h4>{escape(label)}</h4>')
            group = label
        extraction = json.loads(row['extracted_json'])
        values = json.loads(row['reviewed_json']) if done else extraction['values']
        parts.append(f"""<article {anchor} class="panel prior-file"><div class="prior-file-head"><div><strong>{escape(row['original_name'])}</strong>
            <small>#{rid} · {escape(row['uploader'] or str(row['uploaded_by']))} · {stamp(row['uploaded_at'])}</small>
            </div><div class="prior-actions">""")
        if can('preview'):
            parts.append(f'<a class="secondary button-link compact" target="_blank" rel="noopener" href="{base}/preview/{rid}">预览</a>')
        if can('download'):
            parts.append(f'<a class="secondary button-link compact" href="{base}/download/{rid}">下载</a>')
        parts.append('</div></div>')
        if void:
            parts.append(f"<p>{escape(kind_label)} · {escape(row['voider'] or str(row['voided_by']))} 于 {stamp(row['voided_at'])} 作废 · {escape(row['void_reason'] or '')}</p>")
        if done:
            parts.append(f"<small>已核对 · {escape(row['reviewer'] or str(row['reviewed_by']))} · {stamp(row['reviewed_at'])}</small>")
        if not done and not void and not history and can('confirm'):
            expanded = ' open' if first_pending else ''
            first_pending = False
            parts.append(f'<details class="prior-review"{expanded}><summary>Review · 核对原件信息</summary><form method="post" action="{base}/review/{rid}">{csrf}<div class="dialog-grid">')
            if module == 'coe':
                options = ''.join(
                    f'<option value="{escape(k)}" {"selected" if k == row["kind"] else ""}>'
                    f'{escape(api.module_document_type_label("COE + OSHC", k))}</option>'
                    for k in api.module_document_types('COE + OSHC')
                )
                parts.append(f'<label>文件类型<select name="kind" data-prior-review-kind>{options}</select></label>')
            source = extraction.get('source')
            if source:
                parts.append(f'<small>{escape(source)}</small>')
            for field, text in FIELDS[module].items():
                wrapper = ''
                disabled = False
                if module == 'coe':
                    allowed = coe_archive_field_types(api, field)
                    if not allowed:
                        continue
                    disabled = row['kind'] not in allowed
                    kinds = ' '.join(sorted(allowed))
                    hidden = ' hidden' if disabled else ''
                    wrapper = f'<div data-prior-review-for="{kinds}"{hidden}>'
                value = values.get(field, '')
                if field.endswith('_date'):
                    control = api.crm_display_date_input(field, value)
                else:
                    control = f'<input name="{field}" maxlength="500" value="{escape(value)}">'
                if disabled:
                    control = control.replace('<input', '<input disabled', 1)
                parts.append(f'{wrapper}<label>{text}{control}</label>' + ('</div>' if wrapper else ''))
            parts.append('</div><button class="primary">确认原件信息</button></form></details>')
        else:
            if done and not void:
                parts.append('<details class="prior-reviewed"><summary>查看已核对信息</summary>')
            parts.append('<p>'+('待核对 · ' if not done and not void else '')+' · '.join(
                f'{text} {escape(api.display_date_value(values[field]) if field.endswith("_date") else values[field])}'
                for field, text in visible_fields(api, module, row['kind']).items() if values.get(field))+'</p>')
            if done and not void:
                parts.append('</details>')
        if not void and not history and can('void'):
            parts.append(f'<details><summary>作废</summary><form method="post" action="{base}/void/{rid}">{csrf}<input name="reason" placeholder="作废原因" required maxlength="500"><button class="danger">确认作废</button></form></details>')
        parts.append('</article>')
    return ''.join(parts)+'</section>'
