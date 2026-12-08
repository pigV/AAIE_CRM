"""Escaped, server-rendered controls for case-owned metadata and processing dates."""
from html import escape
import re
from urllib.parse import quote, urlencode

DOCUMENT_ACTIONS = frozenset({'request-material', 'edit-document', 'reclassify', 'archive-document',
                              'legacy-edit', 'legacy-classify', 'legacy-delete'})


def document_return_context(html, tab, anchor, material_filter=''):
    """Attach the containing material row to document forms, not other controls."""
    fields = ''.join(f'<input type="hidden" name="{name}" value="{escape(str(value), quote=True)}">'
                     for name, value in [('return_document_tab', tab), ('return_anchor', anchor),
                                         ('material_filter', material_filter)])
    for action in DOCUMENT_ACTIONS:
        marker = f'<input type="hidden" name="action" value="{action}">'
        html = html.replace(marker, marker + fields)
    return html


def document_action_return_path(case, form):
    """Return only to the same case and a known tab; never accept a return URL."""
    if form.get('action') not in DOCUMENT_ACTIONS:
        return None
    tab = form.get('return_document_tab')
    if tab not in {'material_checklist', 'visa_result'}:
        return None
    prefix = 'material-checklist' if tab == 'material_checklist' else 'visa-result'
    anchor = str(form.get('return_anchor') or '')
    if not re.fullmatch(re.escape(prefix) + r'-item-[1-9][0-9]*', anchor):
        anchor = prefix
    student = case['student_id']
    base = (f'/students/{quote(str(student), safe="")}/visa-cases/{int(case["id"])}' if student
            else f'/visa-management/cases/{int(case["id"])}/workspace')
    query = {'visa_tab': tab}
    material_filter = form.get('material_filter')
    if tab == 'material_checklist' and material_filter in {
            'all', 'unfinished', 'required_unfinished', 'required', 'optional', 'conditional',
            'missing', 'uploaded', 'reviewed', 'not_applicable'}:
        query['material_filter'] = material_filter
    query['kind'] = 'success'
    return base + '?' + urlencode(query) + '#' + anchor

FIELDS = {'acknowledge_sent_on':'Acknowledge Sent On Date', 'health_exam_date':'Health Exam Date',
          'grant_sent_on':'Grant Sent On Date', 'medical_completed_date':'Medical Completed Date'}

def _form(case_id, csrf, action, body):
    confirm = ' onsubmit="return confirm(\'Delete this document from the active Case? The original file is retained.\')"' if action == 'archive-document' else ''
    return f'<form method="post" action="/visa-management/cases/{int(case_id)}/workspace" class="stack-form"{confirm}><input type="hidden" name="csrf" value="{escape(csrf,quote=True)}"><input type="hidden" name="action" value="{action}">{body}</form>'

def _options(categories, selected):
    return ''.join(f'<option value="{escape(k,quote=True)}"'+(' selected' if k==selected else '')+f'>{escape(v)}</option>' for k,v in categories.items())

def document_edit_html(case_id, csrf, document):
    from visa_document_metadata import CATEGORIES
    d=document; did=int(d['id'])
    label=CATEGORIES.get(d.get('effective_category'),d.get('effective_category') or 'Not Detected')
    placement=d.get('material_item_options') or []
    if placement:label=d.get('material_item_label') or '未指定材料项'
    source='Final Item / 已确认归类' if placement else 'Manual / 人工' if d.get('manual_override') else 'Auto / 自动'
    badges=f'<div class="visa-document-badges"><span class="status-pill">{escape(label)}</span><span class="status-pill">{source}</span></div>'
    if d.get('archived_at'):return badges
    hidden=f'<input type="hidden" name="document_id" value="{did}">'
    category_control=('<label>Current Category / 当前分类<select name="material_item_id" required>'+
        ('<option value="">请选择当前案件材料项</option>' if not d.get('material_item_id') else '')+
        _options({str(i['id']):i.get('display_label') or i['label'] for i in placement},str(d.get('material_item_id') or ''))+
        '</select></label><p class="visa-material-assignment-note">与 Final Item 使用同一材料清单。修改后文件同步归入所选项，保留原文件及修改记录。</p>' if placement
        else '<label>Current Category / 当前分类<select name="category">'+_options(CATEGORIES,d.get('effective_category'))+'</select></label>')
    edit=hidden+f'<label>Display Name / 显示名称<input name="display_name" required maxlength="240" value="{escape(d.get("display_name") or d.get("original_name") or "",quote=True)}"></label>'+category_control+'<button>Save / 保存</button>'
    detected=CATEGORIES.get(d.get('auto_category'),d.get('auto_category') or 'Not Detected')
    evidence=f'<details class="visa-document-audit"><summary>Details / Audit</summary><p>Auto Detected Category: {escape(str(detected))}</p></details>'
    delete=_form(case_id,csrf,'archive-document',hidden+'<button class="danger" type="submit">Delete / 删除</button>')
    return badges+'<details class="visa-document-edit"><summary>Edit / 编辑</summary>'+_form(case_id,csrf,'edit-document',edit)+_form(case_id,csrf,'reclassify',hidden+'<button>Run automatic classification / 重新自动识别</button>')+evidence+delete+'</details>'

def processing_dates_html(case_id, csrf, summary, documents, *, compact=False):
    cards=''.join('<p>'+label+': <strong>'+('Pending' if summary.get(key) is None else str(summary[key])+' days')+'</strong></p>' for key,label in [('total_processing_days','Total Processing Days'),('medical_completed_to_grant_days','Medical Completed to Grant Days')])
    validation=''.join('<p role="alert">'+escape(str(v))+'</p>' for v in summary.get('validation',[]))
    fields=[]
    for key,label in FIELDS.items():
        if compact:
            label={'acknowledge_sent_on':'Acknowledge Sent On Date / 递交确认信发送日期',
                   'health_exam_date':'Health Exam Date / 体检通知发送日期',
                   'grant_sent_on':'Grant Sent On Date / 下签信发送日期',
                   'medical_completed_date':'Medical Completed Date / 体检完成日期'}[key]
        state=summary.get('fields',{}).get(key,{})
        control=f'<label>{label}<input type="date" name="{key}" value="{escape(str(state.get("value") or ""),quote=True)}"></label>'
        fields.append(control)
    heading='处理日期 / Processing speed' if compact else 'Processing speed'
    note=('Grant Sent On 是信件发送日期，与 Date of Grant 分开。体检完成日期由工作人员核对填写；更正保留审计。' if compact else 'Calendar days. Grant Sent On is separate from Date of Grant. Medical Completed is entered by Staff.')
    help_text='' if compact else '<p>Enter or correct the dates below. Health Exam Date is the Sent on date of the Health Examinations letter. Manual corrections are retained.</p>'
    editor=_form(case_id,csrf,'correct-processing-dates',''.join(fields)+'<button>Save processing dates</button>')
    if compact:
        labels={'acknowledge_sent_on':'递交确认信发送','health_exam_date':'体检通知发送',
                'grant_sent_on':'下签信发送','medical_completed_date':'体检完成'}
        dates=''.join('<div><dt>'+label+'</dt><dd>'+escape(str(summary.get('fields',{}).get(key,{}).get('value') or '尚未填写'))+'</dd></div>' for key,label in labels.items())
        editor='<dl class="visa-result-date-summary" data-result-date-summary>'+dates+'</dl><details class="visa-result-date-editor" id="visa-result-date-editor" data-result-date-editor><summary>核对 / 修改处理日期</summary>'+editor+'</details>'
    return '<section class="panel" id="visa-processing-dates"><h2>'+heading+'</h2><p>'+note+'</p>'+help_text+cards+validation+editor+'</section>'

def keyword_rules_html(case_id, csrf, rules):
    from visa_document_metadata import CATEGORIES
    forms=[]
    for rule in [*rules,{}]:
        rid=rule.get('id','')
        body=f'<input type="hidden" name="rule_id" value="{rid}"><label>Keyword<input name="keyword" required maxlength="240" value="{escape(str(rule.get("keyword") or ""),quote=True)}"></label><label>Target category<select name="category">'+_options(CATEGORIES,rule.get('category'))+'</select></label>'+f'<label>Priority<input type="number" name="priority" value="{int(rule.get("priority",100))}"></label><label>Active<select name="active"><option value="1"'+(' selected' if rule.get('active',True) else '')+'>Active</option><option value="0"'+(' selected' if not rule.get('active',True) else '')+f'>Inactive</option></select></label><button>{"Save rule" if rid else "Add rule"}</button>'
        forms.append(_form(case_id,csrf,'save-keyword-rule',body))
    return '<section class="panel"><details><summary>Filename keyword rules</summary><p>Rules apply to Visa documents. Manual categories are retained when rules change.</p>'+''.join(forms)+'</details></section>'
