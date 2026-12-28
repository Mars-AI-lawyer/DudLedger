"""Source-level counterparty evidence and single-statement comparisons."""

import json
import re
import sqlite3
from collections import defaultdict
from datetime import date
from decimal import Decimal

from .importer import REPORT_KINDS, file_hash, format_money, money, rows, text_value
from .related_parties import normalized_name
from .statements import Statement, clean_label

CATEGORIES = {
    '1122': '应收账款',
    '2202': '应付账款',
    '1123': '预付账款',
    '2203': '预收账款',
    '1221': '其他应收款',
    '2241': '其他应付款',
}
HEADERS = {
    'party': ('客户', '客户名称', '供应商', '供应商名称', '往来单位', '往来对象'),
    'direction': ('余额方向', '期末方向', '借贷方向', '方向'),
    'amount': ('期末余额', '余额', '期末金额'),
    'account': ('科目', '科目名称', '会计科目'),
}


def preview_balances(path, sheet, stamp, currency, account='', header=1, mapping=None):
    if header < 1:
        raise ValueError('表头行从 1 开始')
    try:
        stamp = date.fromisoformat(stamp).isoformat()
    except ValueError:
        raise ValueError('请按 YYYY-MM-DD 填写真实截止日') from None
    currency = currency.strip().upper()
    if not re.fullmatch('[A-Z]{3}', currency):
        raise ValueError('请指定三字母币种，金额单位为元')
    digest = file_hash(path)
    data, skipped, seen = [], [], set()
    for n, row in rows(path, sheet):
        values = [text_value(v) for v in row]
        if n < header:
            continue
        if n == header:
            if any(
                v in ('部门', '部门名称', '项目名称', '项目编码', '职员', '人员名称', '个人', '员工姓名')
                for v in values
            ):
                raise ValueError('请将部门、项目或个人维度整理为单一往来单位清单后再导入')
            currency_columns = [i for i, v in enumerate(values) if v in ('币种', '货币', '币别')]
            date_columns = [i for i, v in enumerate(values) if v in ('截止日', '截止日期', '余额日期')]
            if mapping is None:
                mapping = {}
                for key, labels in HEADERS.items():
                    indices = [i for i, v in enumerate(values) if v in labels]
                    if len(indices) > 1:
                        raise ValueError('存在多列同类字段，请整理为单维逐户余额表')
                    if indices:
                        mapping[key] = indices[0]
            if not {'party', 'amount', 'direction'} <= mapping.keys() or ('account' not in mapping and not account):
                raise ValueError('需要客户或供应商、期末方向和余额。单科目清单请指定科目')
            if (
                len(set(mapping.values())) != len(mapping)
                or min(mapping.values()) < 0
                or max(mapping.values()) >= len(values)
            ):
                raise ValueError('列号重复或超出范围')
            if account and 'account' in mapping:
                raise ValueError('原表已有科目列，请清空单科目设置')
            continue
        if not any(values):
            continue
        fields = {k: values[i] if i < len(values) else '' for k, i in mapping.items()}
        name = fields['party']
        subject = fields.get('account', account)
        if name in ('合计', '小计', '总计') or subject in ('合计', '小计', '总计'):
            skipped.append(n)
            continue
        for col in currency_columns:
            raw = values[col].upper() if col < len(values) else ''
            if (
                raw
                and {'人民币': 'CNY', '人民币元': 'CNY', '美元': 'USD', '欧元': 'EUR', '港元': 'HKD'}.get(raw, raw)
                != currency
            ):
                raise ValueError(f'第 {n} 行币种与所选币种不一致，请按币种拆分')
        for col in date_columns:
            from .importer import date_text

            if col < len(values) and values[col] and date_text(values[col]) != stamp:
                raise ValueError(f'第 {n} 行截止日与所选日期不一致，请按日期拆分')
        side = fields['direction']
        if not name or not subject or fields['amount'] in ('', '-', '—'):
            raise ValueError(f'第 {n} 行缺往来、科目或余额')
        cents = money(fields['amount'])
        if side not in ('借', '贷', '借方', '贷方') and not (side == '平' and not cents):
            raise ValueError(f'第 {n} 行需明确借贷方向')
        if cents < 0:
            raise ValueError(f'第 {n} 行为负数，请核对后用正数和实际方向表示')
        key = (subject, name)
        if key in seen:
            raise ValueError(f'第 {n} 行同户同科目重复，请排除小计和混排')
        seen.add(key)
        data.append(
            (
                n,
                stamp,
                currency,
                subject,
                name,
                side,
                -cents if side.startswith('贷') else cents,
                json.dumps(values, ensure_ascii=False),
            )
        )
    if not data or digest != file_hash(path):
        raise ValueError('没有有效逐户余额或文件已变更，请重新预检')
    return dict(path=path, sheet=sheet, digest=digest, data=data, skipped=skipped, mapping=mapping, header=header)


def write_balances(store, preview):
    path, sheet, digest = (preview[k] for k in ('path', 'sheet', 'digest'))
    if file_hash(path) != digest:
        raise ValueError('预检后原文件已改变')
    with store.db:
        if store.db.execute(
            "SELECT 1 FROM sources WHERE sha256=? AND sheet=? AND kind='party_balance'", (digest, sheet)
        ).fetchone():
            raise ValueError('重复逐户余额，请先核对导入记录')
        meta = json.dumps({k: preview[k] for k in ('mapping', 'header', 'skipped')})
        sid = store.db.execute(
            """INSERT INTO sources(kind,filename,original_path,sheet,sha256,mapping_json,row_count)
            VALUES('party_balance',?,?,?,?,?,?)""",
            (path.name, str(path.resolve()), sheet, digest, meta, len(preview['data'])),
        ).lastrowid
        try:
            store.db.executemany(
                'INSERT INTO party_balances VALUES(?,?,?,?,?,?,?,?,?)', [(sid, *row) for row in preview['data']]
            )
        except sqlite3.IntegrityError:
            raise ValueError('同一时点、币种、对象、科目的余额已存在，请核对已导入来源') from None
        stats = dict(
            imported_rows=len(preview['data']),
            excluded={'合计': len(preview['skipped'])} if preview['skipped'] else {},
        )
        store.db.execute(
            """INSERT INTO import_prechecks(source_id,filename,sheet,kind,sha256,header_row,
            mapping_json,verdict,stats_json,issues_json) VALUES(?,?,?,'party_balance',?,?,?,?,?,?)""",
            (
                sid,
                path.name,
                sheet,
                digest,
                preview['header'],
                meta,
                f'逐户余额 · {len(preview["data"])} 行',
                json.dumps(stats, ensure_ascii=False),
                '[]',
            ),
        )
        store._touch_ledger()


def aliases(store):
    return {
        normalized_name(s): r['name']
        for r in store.related_parties()
        for s in (r['name'], *json.loads(r['aliases_json']))
    }


def party_report(store, stamp='', currency='', *, months=(), movements=False, interval=None):
    """Never infer a closing balance from transactions or distribute GL totals."""
    rules = json.loads(store.setting('party_accounts', '{}')) or CATEGORIES
    names = aliases(store)
    scopes = []
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='party_balances'").fetchone():
        scopes = list(
            store.db.execute('SELECT DISTINCT stamp,currency FROM party_balances ORDER BY stamp DESC,currency')
        )
    if not movements and scopes and not stamp and not currency:
        stamp, currency = scopes[0]
    closing = not movements and bool(stamp)
    if closing and not currency:
        options = [c for d, c in scopes if d == stamp]
        if len(options) != 1:
            raise ValueError('请选择存在的截止日及币种')
        currency = options[0]
    if closing:
        query = """SELECT b.*,s.filename,s.sheet,s.sha256 FROM party_balances b JOIN sources s ON s.id=b.source_id
                   WHERE stamp=? AND currency=? ORDER BY source_id,row_no"""
        records = store.db.execute(query, (stamp, currency)) if scopes else ()
    else:
        query = """SELECT e.id,e.account_key,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) account,
            e.counterparty party,e.currency,e.debit_cents,e.credit_cents,e.row_no,e.source_id,s.filename,s.sheet,s.sha256
            FROM entries e JOIN accounts a ON e.account_key=a.key JOIN sources s ON s.id=e.source_id"""
        if months:
            query += ' WHERE substr(e.entry_date,1,7) IN (SELECT value FROM json_each(?))'
        if interval:
            query += ' WHERE e.entry_date>? AND e.entry_date<=?'
        records = store.db.execute(query, interval or ((json.dumps(months),) if months else ()))
    grouped = {}
    prefixes = sorted(rules, key=len, reverse=True)
    if closing:
        records = list(records)
        buckets = defaultdict(set)
        for r in records:
            buckets[names.get(normalized_name(r['party']), r['party'])].add(r['account'])
        for party, subjects in buckets.items():
            for subject in subjects:
                for i, ch in enumerate(subject):
                    if (ch in '-_/—' or subject.isdigit()) and subject[:i] in subjects:
                        raise ValueError(f'{party} 同时有父子科目，请先排除汇总行再核对')
    missing = dict(lines=0, debit=0, credit=0)
    for r in records:
        account = r['account']
        code = '' if closing else r['code']
        category = next(
            (
                rules[p]
                for p in prefixes
                if code.startswith(p) or account == p or (closing and account.isdigit() and account.startswith(p))
            ),
            None,
        )
        if not category:
            category = next(
                (
                    rules[p]
                    for p in prefixes
                    if account == rules[p] or account.startswith((rules[p] + '-', rules[p] + '_', rules[p] + '/'))
                ),
                None,
            )
        if not category and not closing:
            continue
        if not closing and currency and currency != r['currency']:
            continue
        if not r['party'].strip() or not category:
            missing['lines'] += 1
            if not closing:
                missing['debit'] += r['debit_cents']
                missing['credit'] += r['credit_cents']
            else:
                missing['debit' if r['cents'] >= 0 else 'credit'] += abs(r['cents'])
            continue
        token = normalized_name(r['party'])
        name = names.get(token, r['party'])
        item = grouped.setdefault(
            (name, r['currency']),
            dict(party=name, currency=r['currency'], accounts={}, evidence=[], raw_names=[], keys=[]),
        )
        if r['party'] not in item['raw_names']:
            item['raw_names'].append(r['party'])
        ev = {k: r[k] for k in ('party', 'account', 'filename', 'sheet', 'row_no', 'source_id', 'sha256')}
        ev.update(category=category, basis='已确认主体' if token in names else '原名')
        if closing:
            ev.update(direction=r['direction'], amount=format_money(abs(r['cents'])))
            item['accounts'][category] = item['accounts'].get(category, 0) + r['cents']
        else:
            if r['account_key'] not in item['keys']:
                item['keys'].append(r['account_key'])
            ev.update(
                entry_id=r['id'],
                account_key=r['account_key'],
                debit=format_money(r['debit_cents']),
                credit=format_money(r['credit_cents']),
            )
            totals = item['accounts'].setdefault(category, [0, 0])
            totals[0] += r['debit_cents']
            totals[1] += r['credit_cents']
        item['evidence'].append(ev)
    for item in grouped.values():
        values = item['accounts']
        if closing:
            item['both'] = any(n > 0 for n in values.values()) and any(n < 0 for n in values.values())
            item['multiple'] = sum(n != 0 for n in values.values()) >= 2
            item['accounts'] = {k: format_money(v) for k, v in values.items()}
        else:
            item['multiple'] = len(values) >= 2
            item['accounts'] = {k: [format_money(n) for n in v] for k, v in values.items()}
    return dict(
        mode='逐户期末余额' if closing else '本期发生额',
        stamp=stamp,
        currency=currency,
        scopes=[list(r) for r in scopes],
        missing=dict(
            lines=missing['lines'], debit=format_money(missing['debit']), credit=format_money(missing['credit'])
        ),
        rows=sorted(grouped.values(), key=lambda r: not r['multiple']),
    )


def bilateral(a, b, name_a, name_b, stamp, currency):
    date.fromisoformat(stamp)
    if not currency or name_a == name_b or not all((name_a, name_b)):
        raise ValueError('请先确认双方主体及币种')

    def lookup(store, partner):
        if not store:
            return {}
        report = party_report(store, stamp, currency)
        target = aliases(store).get(normalized_name(partner), partner)
        return next((r for r in report['rows'] if r['party'] == target), {})

    left, right = lookup(a, name_b), lookup(b, name_a)
    result = []
    for company, seller, buyer in ((name_a, left, right), (name_b, right, left)):
        ar = seller.get('accounts', {}).get('应收账款')
        ap = buyer.get('accounts', {}).get('应付账款')
        result.append(
            dict(
                receivable_company=company,
                receivable=ar,
                payable=format_money(-money(ap)) if ap is not None else None,
                difference=format_money(money(ar) + money(ap)) if None not in (ar, ap) else None,
                evidence=[
                    [e for e in row.get('evidence', []) if e['category'] == category]
                    for row, category in ((seller, '应收账款'), (buyer, '应付账款'))
                ],
            )
        )
    return result


def percent(num, den, growth=False):
    if num is None or den is None:
        return '缺少金额'
    if not den:
        return '基数为零'
    if growth and den < 0:
        return '负基数'
    return f'{Decimal(num) * 100 / den:.2f}%'


def statement_analysis(store, source_id=None):
    result = []
    for source in store.sources():
        if source['kind'] not in REPORT_KINDS or source_id and source['id'] != source_id:
            continue
        doc = Statement(store, source)
        doc.load(store)
        lines, figures = [], defaultdict(dict)
        for side, items in doc.sections.items():
            fields = doc.columns[side]
            labels = [doc.label(f) for f in fields]
            for line in items:
                title = clean_label(line.title)
                values = [None if not v else money(v) for v in line.amounts]
                keys, basis = doc.links[line.identity]
                row = dict(
                    title=line.title,
                    row_no=line.identity[2],
                    side=side,
                    labels=labels,
                    amounts=[format_money(v) if v is not None else None for v in values],
                    cells=[doc.cell(f, line.identity[2]) for f in fields],
                    keys=keys,
                    basis=basis,
                )
                for label, v in zip(labels, values):
                    if title in figures[label]:
                        figures[label][title] = None
                    else:
                        figures[label][title] = v
                if doc.kind == 'balance_sheet':
                    current = [
                        v for k, v in zip(labels, values) if re.sub(r'\s+', '', k) in ('期末余额', '期末数', '期末')
                    ]
                    prior = [
                        v
                        for k, v in zip(labels, values)
                        if re.sub(r'\s+', '', k) in ('年初余额', '年初数', '年初', '上年年末余额', '上年年末数')
                    ]
                    if len(current) == len(prior) == 1 and None not in (current[0], prior[0]):
                        delta = current[0] - prior[0]
                        row.update(change=format_money(delta), rate=percent(delta, prior[0], True))
                lines.append(row)
        metrics = {}
        for label, amounts in figures.items():
            if doc.kind == 'balance_sheet':
                metrics[label] = {'资产负债率': percent(amounts.get('负债合计'), amounts.get('资产总计'))}
            else:
                rev, cost = amounts.get('营业收入'), amounts.get('营业成本')
                metrics[label] = {
                    '毛利率': percent(None if None in (rev, cost) else rev - cost, rev),
                    '净利率': percent(amounts.get('净利润'), rev),
                }
        result.append(
            dict(
                source_id=source['id'],
                kind=doc.kind,
                company=doc.company,
                period=doc.period.label,
                unit=doc.unit,
                filename=source['filename'],
                sheet=source['sheet'],
                sha256=source['sha256'],
                metrics=metrics,
                lines=lines,
            )
        )
    return result


def roll_forward(store, opening, end, currency, *, complete=False):
    """Use the confirmed prior close and subsequent movements; never feed this into bilateral()."""
    if not complete or date.fromisoformat(opening) >= date.fromisoformat(end) or not currency:
        raise ValueError('请核对期初时点、截止日及完整期间')
    start = party_report(store, opening, currency)
    if not start['rows'] or start['missing']['lines']:
        raise ValueError('缺少可用的逐户期初余额，或存在未匹配科目')
    if store.db.execute("""SELECT 1 FROM entries WHERE date(entry_date,'+0 days') IS NULL
                         OR date(entry_date,'+0 days')<>entry_date OR voucher_pending LIMIT 1""").fetchone():
        raise ValueError('存在日期不明或同号待核分录，不能推算')
    activity = party_report(store, movements=True, interval=(opening, end))
    if activity['missing']['lines']:
        raise ValueError('存在缺少往来对象的分录，不能推算')
    if any(not item['currency'] for item in activity['rows']):
        raise ValueError('往来分录缺少币种，请补齐再推算')
    actual = party_report(store, end, currency)
    values = {}
    for stage, report in [('opening', start), ('movement', activity), ('actual', actual)]:
        for item in report['rows']:
            if item['currency'] != currency:
                continue
            for category, amount in item['accounts'].items():
                key = (item['party'], category)
                row = values.setdefault(
                    key,
                    dict(
                        party=key[0],
                        category=category,
                        opening=None,
                        debit='0.00',
                        credit='0.00',
                        actual=None,
                        evidence=[],
                    ),
                )
                if stage == 'movement':
                    row['debit'], row['credit'] = amount
                else:
                    row[stage] = amount
                row['evidence'].extend(dict(e, stage=stage) for e in item['evidence'] if e['category'] == category)
    for row in values.values():
        row['estimated'] = row['difference'] = None
        if row['opening'] is not None:
            cents = money(row['opening']) + money(row['debit']) - money(row['credit'])
            row['estimated'] = format_money(cents)
            if row['actual'] is not None:
                row['difference'] = format_money(cents - money(row['actual']))
    return dict(mode='推算', stamp=end, currency=currency, rows=list(values.values()))
