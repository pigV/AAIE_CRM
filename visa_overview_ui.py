"""Presentation-only labels for the Visa overview; never changes case facts."""
from html import escape


def visa_overview_sort(query):
    key = (query.get('sort') or ['recent'])[0]
    if key not in {'student', 'expiry', 'recent'}:
        key = 'recent'
    order = (query.get('order') or [''])[0]
    if order not in {'asc', 'desc'}:
        order = 'desc' if key == 'recent' else 'asc'
    return key, order


def sort_visa_overview(rows, query):
    """Sort displayed facts before limiting; missing values stay last both ways."""
    from datetime import datetime, timezone
    key, order = visa_overview_sort(query)
    def value(row):
        if key == 'student':
            name = ' '.join(str(row.get(k) or '').strip() for k in
                            ('passport_first_name', 'passport_last_name')).strip()
            return (name or str(row.get('applicant_name') or row.get('student_id') or '')).casefold()
        raw = str((row.get('expiry_date') if key == 'expiry' else
                   row.get('updated_at') or row.get('created_at')) or '').strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw[:10] if key == 'expiry' else raw)
            return parsed.replace(tzinfo=timezone.utc).timestamp() if parsed.tzinfo is None else parsed.timestamp()
        except ValueError:
            return None
    # A deterministic Case tie-breaker prevents rows jumping between refreshes.
    pairs = [(dict(row), value(dict(row))) for row in rows]
    pairs.sort(key=lambda pair: int(pair[0]['id']), reverse=True)
    present = sorted((pair for pair in pairs if pair[1] not in (None, '')),
                     key=lambda pair: pair[1], reverse=order == 'desc')
    return [row for row, _ in present + [pair for pair in pairs if pair[1] in (None, '')]][:200]


def visa_overview_sort_header(label, key, query):
    from urllib.parse import urlencode
    selected, order = visa_overview_sort(query)
    active = selected == key
    next_order = ('desc' if order == 'asc' else 'asc') if active else ('desc' if key == 'recent' else 'asc')
    params = {name: (query.get(name) or [''])[0] for name in ('q', 'status', 'subclass', 'case_type')}
    params = {name: value for name, value in params.items() if value}
    params.update(sort=key, order=next_order)
    aria = f' aria-sort="{"ascending" if order == "asc" else "descending"}"' if active else ''
    marker = (' ↑' if order == 'asc' else ' ↓') if active else ' ↕'
    return (f'<th{aria}><a data-visa-sort="{key}" href="/visa-management?{escape(urlencode(params))}" '
            f'aria-label="{escape(label)}：点击按{"升序" if next_order == "asc" else "降序"}排序">{escape(label)}{marker}</a></th>')


_STATE_TONES = {
    'draft': 'gray',
    'information collection': 'blue',
    'documents preparing': 'amber',
    'ready to lodge': 'blue',
    'lodged': 'blue',
    's56 requested': 'amber',
    'pending': 'amber',
    'granted': 'green',
    'refused': 'red',
    'withdrawn': 'gray',
    'closed': 'gray',
}
# Translations and material values are display aliases only; never persist them.
_STATE_ALIASES = {
    'not started': 'amber', '未开始': 'amber', '草稿': 'gray',
    'in progress': 'blue', '填写中': 'blue',
    'submitted': 'green', '已提交': 'green',
    'returned for update': 'amber', '已退回补充': 'amber',
    'reviewed': 'green', '已审核': 'green', 'locked': 'gray', '已锁定': 'gray',
    'expired': 'red', '已过期': 'red', 'active': 'green', '有效': 'green',
    'manually revoked': 'gray', '已手动失效': 'gray',
    'missing': 'amber', '未收到': 'amber', 'uploaded': 'green', '已收到': 'green',
    'not_applicable': 'gray', '不适用': 'gray',
    '签证材料需核实': 'amber',
}


def visa_state_tone(value):
    """One presentation lookup for case status, Decision and collection status."""
    label = str(value or '').strip().casefold()
    return _STATE_TONES.get(label, _STATE_ALIASES.get(label, 'gray'))


_TYPE_TONES = {
    'student visa': 'blue', '500 student visa': 'blue',
    'guardian visa': 'purple', '590 guardian visa': 'purple',
    'visitor visa': 'cyan', '600 visitor visa': 'cyan',
    '485': 'indigo',
}
_SUBCLASS_TONES = {'500': 'blue', '590': 'purple', '600': 'cyan', '485': 'indigo'}


def visa_overview_badge(value, kind):
    """Keep displayed values intact; normalize only the presentation lookup.

    Status and Decision intentionally use the same mapping and component.
    Unrecognised values stay visible in a neutral tag, with escaped text.
    """
    label = str(value or '').strip() or '—'
    tones = {'status': _STATE_TONES, 'decision': _STATE_TONES,
             'type': _TYPE_TONES, 'subclass': _SUBCLASS_TONES}.get(kind, {})
    tone = visa_state_tone(label) if kind in {'status', 'decision'} else tones.get(label.casefold(), 'gray')
    state_attr = " data-visa-state" if kind in {"status", "decision"} else ""
    return f'<span class="visa-overview-tag visa-overview-tag--{tone}"{state_attr}>{escape(label)}</span>'


def visa_case_type_label(case):
    """One informative type column, including a code inferred from older labels."""
    from revenue.visa_fee_policy import visa_subclass
    row=dict(case)
    label=str(row.get('case_type') or row.get('visa_type') or '').strip()
    code=str(row.get('visa_subclass') or visa_subclass({'visa_type':row.get('visa_type')}) or visa_subclass(row) or '').strip()
    if code=='590' and ('student' in label.casefold() or not label):label='Guardian Visa'
    if code and code not in label:
        return f'{code} {label}'.strip()
    return label or code or '—'
