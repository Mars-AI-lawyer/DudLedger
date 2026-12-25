"""Local case workpapers. Client workbooks have a separate explicit field allowlist."""
import json
import os
from pathlib import Path
import tempfile

from .issue_store import list_issues
from .importer import format_money
from .voucher_notes import _inline, voucher_signature
from .voucher_summary import summarize, voucher_lines_many


def records(store, issue_id=None):
    issues = {item['id']: {**item, 'refs': []} for item in list_issues(store)
              if issue_id is None or item['id'] == issue_id}
    keys = {}
    for row in store.db.execute("""SELECT v.issue_id,r.voucher_key,r.label,r.signature FROM dd_issue_vouchers v
            JOIN dd_voucher_refs r USING(voucher_key) ORDER BY v.issue_id,v.rowid"""):
        if row['issue_id'] in issues:
            key = row['voucher_key']
            issues[row['issue_id']]['refs'].append(key)
            keys[key] = dict(row)
    for row in store.db.execute("SELECT * FROM voucher_marks ORDER BY created_at,rowid"):
        key = row['voucher_key']
        if issue_id is None or key in keys:
            keys.setdefault(key, dict(row)).update(note=row['note'], mark_signature=row['signature'])
    lines = voucher_lines_many(store, keys)
    for n, (key, rec) in enumerate(keys.items(), 1):
        group = lines[key]
        status = '内容未变'
        if not group:
            status = '未匹配'
            saved = store.db.execute('SELECT snapshot_json FROM dd_voucher_refs WHERE voucher_key=?', (key,)).fetchone()
            if saved and saved[0]:
                group = json.loads(saved[0])
                status = '未匹配 · 以下为归集时快照'
        elif any(r['voucher_pending'] for r in group):
            status = '同号待核'
        else:
            signature = voucher_signature(group)
            if rec['signature'] != signature or rec.get('mark_signature', signature) != signature:
                status = '内容变化'
        rec.update(number=f'P{n:03}', status=status, lines=group, **summarize(group))
    return issues, keys


def internal(store, issue_id=None):
    issues, keys = records(store, issue_id)
    out = ['# 核查底稿', '', f'账套　{_inline(store.path.stem)}　·　{len(issues)} 个问题　·　{len(keys)} 张关联或关注凭证',
           '', '金额按已导入分录列示，同一张凭证在不同问题下共用编号。待复核项单列。']
    if not (issues or keys):
        raise ValueError('先关注凭证或建立一个核查问题，即可导出底稿。')
    for issue in issues.values():
        out += ['', f"## {_inline(issue['title'])}　·　{issue['status']}", '',
                '关联凭证　' + '、'.join(keys[k]['number'] for k in issue['refs'])]
        for label, field in [('问题描述','description'), ('需补材料','materials'), ('核查笔记','notes')]:
            out += ['', '**' + label + '**', '', *['> ' + line for line in (issue[field] or '待填').splitlines()]]
    for valid, label in [(True, '凭证明细'), (False, '待复核凭证')]:
        out += ['', '## ' + label]
        for rec in keys.values():
            if valid != (rec['status'] == '内容未变'):
                continue
            number = rec['voucher'] if rec['lines'] else rec.get('label', '原凭证未匹配')
            out += ['', f"### {rec['number']}　{_inline(number)}　{rec['date']}　{rec['status']}", '']
            if valid:
                out.append('凭证金额（借贷相等时为单边合计）　' + rec['amount'])
            for line in rec['lines']:
                source = f"{line['filename']} / {line['sheet']} 第 {line['row_no']} 行"
                out.append(f"- {_inline(line['name'])}　借 {format_money(line['debit_cents'], True)}　贷 {format_money(line['credit_cents'], True)}　"
                           f"{_inline(line['summary'])}　{_inline(line['counterparty'])}　{_inline(source)}")
            if rec.get('note'):
                out += ['', '备注　' + _inline(rec['note'])]
    if issue_id is not None:
        return '\n'.join(out) + '\n'
    out += ['', '## 抽查覆盖情况', '', '以下仅为运行记录，未经人工确认的命中不作为结论。']
    for r in store.db.execute("""SELECT b.id,b.status,b.rule_id,COUNT(DISTINCT r.voucher_key) total,
            COUNT(DISTINCT CASE WHEN r.stale OR r.status!='success' THEN r.voucher_key END) unresolved,
            json_extract(b.scope_json,'$.uncovered') uncovered, json_extract(b.scope_json,'$.conflicts') pending
            FROM jev_batches b JOIN jev_results r ON b.id=r.batch_id WHERE b.status<>'preview'
            GROUP BY b.id ORDER BY b.id"""):
        out.append(f"- 批次 {r['id']} · 规则 {r['rule_id']} · 共 {r['total']} 张，未成功或过期 {r['unresolved']} 张，"
                   f"无适用问题 {r['uncovered'] or 0} 张，同号待核 {r['pending'] or 0} 张")
    return '\n'.join(out) + '\n'


def external_rows(store, issue_id=None):
    if store.setting('legacy_index') == '1':
        raise ValueError('请先核对旧账套的凭证归属，再导出对外材料清单。')
    issues, keys = records(store, issue_id)
    rows, skipped = [], 0
    for issue in issues.values():
        if issue['status'] != '待补资料' or not issue['materials'].strip():
            continue
        for key in issue['refs'] or [None]:
            item = keys.get(key, {})
            if key and item['status'] != '内容未变':
                skipped += 1
                continue
            rows.append([issue['title'], item.get('date',''), item.get('voucher',''),
                         item.get('amount',''), issue['materials']])
    if not rows:
        raise ValueError('请先将问题设为“待补资料”，填写需补材料，并核对凭证是否已变化。')
    return rows, skipped


def save(path, content):
    path = Path(path)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
        if isinstance(content, str):
            temp.write_text(content, encoding='utf-8')
        else:
            from openpyxl import Workbook
            from openpyxl.styles import Font, Alignment, PatternFill
            from openpyxl.utils import get_column_letter
            book = Workbook()
            ws = book.active
            ws.title = '补充材料清单'
            ws.freeze_panes = 'A2'
            for i, width in enumerate([32, 17, 17, 32, 62], 1):
                ws.column_dimensions[get_column_letter(i)].width = width
            for n, values in enumerate([['问题', '日期', '凭证号', '凭证金额（单边合计或借贷分列）', '需提供材料'], *content], 1):
                ws.row_dimensions[n].height = max(34, 18 * max(sum(1+len(part)//25 for part in str(v).splitlines()) for v in values))
                for col, value in enumerate(values, 1):
                    cell = ws.cell(n, col, value)
                    cell.data_type = 's'
                    cell.alignment = Alignment(wrap_text=True, vertical='center')
                    if n == 1:
                        cell.fill = PatternFill('solid', fgColor='205D68')
                        cell.font = Font(color='FFFFFF', bold=True)
            ws.auto_filter.ref = ws.dimensions
            book.save(temp)
            book.close()
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)
