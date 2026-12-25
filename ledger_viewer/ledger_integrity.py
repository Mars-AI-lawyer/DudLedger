"""Keep source evidence separate from the mutable catalogue and review ambiguous numbers."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from itertools import groupby
import hashlib
import json
from pathlib import Path
import sqlite3

from .importer import date_text, period_from_date

# Mirrors voucher_notes.voucher_key. No suffix for existing unambiguous vouchers.
KEY_SQL = """CASE WHEN e.voucher_no<>'' AND e.fiscal_year<>'' AND e.period<>'' THEN
 CASE WHEN e.voucher_part='' THEN json_array('period',e.fiscal_year,e.period,e.voucher_type,e.voucher_no)
 ELSE json_array('period',e.fiscal_year,e.period,e.voucher_type,e.voucher_no,e.voucher_part) END
 WHEN e.voucher_no<>'' AND e.entry_date<>'' THEN json_array('date',e.entry_date,e.voucher_type,e.voucher_no)
 ELSE json_array('row',s.original_path,s.sheet,e.row_no) END"""


def backup(store, target=None):
    """Use SQLite's snapshot protocol so a live WAL is included."""
    if target is None:
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        target = store.path.with_name(f'{store.path.stem}-备份-{stamp}.sqlite')
    target = Path(target)
    with target.open('xb'):
        pass
    try:
        dest = sqlite3.connect(target)
        try:
            store.db.backup(dest)
        finally:
            dest.close()
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return target


def _blocks(lines):
    """Same-day split account sheets can complement each other. Balanced
    independent sources, repeated source lines and date conflicts need review."""
    by_day = defaultdict(list)
    for line in lines:
        by_day[line['entry_date']].append(line)
    blocks = []
    for day in by_day.values():
        sources = [list(rows) for _, rows in groupby(day, lambda r: r['source_id'])]
        sums = [sum(r['debit_cents'] - r['credit_cents'] for r in src) for src in sources]
        signatures = [(r['account_key'], r['debit_cents'], r['credit_cents'], r['summary']) for r in day]
        overlap = len(set(signatures)) != len(signatures)
        if len(sources) > 1 and (0 in sums or overlap or sum(sums) != 0):
            blocks.extend(sources)
        elif len(sources) == 1 and len(day) >= 4 and sums == [0]:
            # A gap or repeated block is a lead. Don't split ordinary contiguous
            # multi-leg vouchers just because an intermediate subtotal balances.
            start = net = 0
            for i, row in enumerate(day):
                net += row['debit_cents'] - row['credit_cents']
                if not net and i + 1 < len(day) and (overlap or day[i+1]['row_no'] > row['row_no'] + 1):
                    blocks.append(day[start:i+1])
                    start = i + 1
            blocks.append(day[start:])
        else:
            blocks.append(day)
    return blocks


def candidate_groups(db, pending_only=False):
    clause = 'AND voucher_pending=1' if pending_only else ''
    rows = db.execute(f"""WITH candidates AS (
      SELECT fiscal_year,period,voucher_type,voucher_no FROM entries
       WHERE fiscal_year<>'' AND period<>'' AND voucher_no<>'' {clause}
       GROUP BY fiscal_year,period,voucher_type,voucher_no
       HAVING min(entry_date)<>max(entry_date) OR min(source_id)<>max(source_id)
           OR count(*)>=4 OR max(voucher_part)<>'')
      SELECT e.id,e.fiscal_year,e.period,e.voucher_type,e.voucher_no,e.entry_date,e.source_id,
        e.row_no,e.voucher_part,e.voucher_pending,e.debit_cents,e.credit_cents,e.account_key,
        e.summary,s.filename,s.sheet,s.original_path,s.sha256
      FROM candidates c JOIN entries e USING(fiscal_year,period,voucher_type,voucher_no)
      JOIN sources s ON s.id=e.source_id
      ORDER BY e.fiscal_year,e.period,e.voucher_type,e.voucher_no,e.source_id,e.row_no,e.id""")
    for key, group in groupby(rows, lambda r: tuple(r[1:5])):
        lines = list(group)
        blocks = _blocks(lines)
        if len(blocks) > 1 or any(r['voucher_part'] for r in lines):
            yield key, blocks


def _stamp(blocks):
    payload = [[(r['original_path'], r['sheet'], r['sha256'], r['row_no'], r['entry_date'],
                 r['account_key'], r['summary'], r['debit_cents'], r['credit_cents']) for r in b] for b in blocks]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def regroup(db):
    """Isolate ambiguous groups until explicitly reviewed. Never drop a row."""
    for key, blocks in candidate_groups(db):
        stamp = _stamp(blocks)
        choice = db.execute('SELECT decision FROM voucher_decisions WHERE stamp=?', (stamp,)).fetchone()
        pending = int(len(blocks) > 1 and not choice)
        split = len(blocks) > 1 and (not choice or choice[0] == 'split')
        for block in blocks:
            first = block[0]
            part = ''
            if split:
                part = hashlib.sha256(json.dumps([first['original_path'], first['sheet'], first['row_no']]).encode()).hexdigest()[:20]
            db.executemany('UPDATE entries SET voucher_part=?,voucher_pending=? WHERE id=?',
                           [(part, pending, r['id']) for r in block
                            if part != r['voucher_part'] or pending != r['voucher_pending']])
        if pending or any(r['voucher_pending'] for b in blocks for r in b):
            db.execute("""UPDATE jev_results SET stale=1 WHERE voucher_key=json_array('period',?,?,?,?)
                          OR entry_id IN (SELECT id FROM entries WHERE fiscal_year=? AND period=?
                              AND voucher_type=? AND voucher_no=?)""", (*key, *key))


def conflicts(store):
    for key, blocks in candidate_groups(store.db, True):
        if len(blocks) <= 1:
            continue
        label = f'{key[0]}年{key[1]}期 {key[2]}{key[3]}'
        locations = []
        for block in blocks:
            first = block[0]
            rows = '、'.join(str(r['row_no']) for r in block[:8])
            locations.append(f"{first['entry_date']}  {first['filename']} / {first['sheet']} 第 {rows}{'…' if len(block)>8 else ''} 行")
        yield _stamp(blocks), label, locations


def resolve(store, stamp, decision):
    if decision not in ('merge', 'split'):
        raise ValueError('请确认同号凭证是否属于同一张')
    path = backup(store)
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        if not any(token == stamp for token, *_ in conflicts(store)):
            raise ValueError('账套已更新，请重新核对')
        store.db.execute('INSERT OR REPLACE INTO voucher_decisions VALUES(?,?)', (stamp, decision))
        regroup(store.db)
        store._touch_ledger()
    return path


def legacy_repairs(store):
    """Preview recoverable source values without silently moving annotations."""
    for row in store.db.execute("""SELECT e.*,s.mapping_json FROM entries e JOIN sources s ON s.id=e.source_id WHERE e.entry_name=''
        OR length(e.entry_date)>10"""):
        try:
            mapping = json.loads(row['mapping_json'])['mapping']
            cells = json.loads(row['raw_json'])
            name = str(cells[mapping['account_name']] or '').strip()
        except (ValueError, IndexError, KeyError, TypeError):
            name = ''
        date = date_text(row['entry_date'])
        year, period = period_from_date(date)
        if date == row['entry_date'] or not year:
            date, year, period = row['entry_date'], row['fiscal_year'], row['period']
        if date != row['entry_date'] or (name and not row['entry_name']):
            yield date, year, period, row['entry_name'] or name, row['id']


def rebuild(store):
    path = backup(store)
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        store.db.executemany('UPDATE entries SET entry_date=?,fiscal_year=?,period=?,entry_name=? WHERE id=?',
                             legacy_repairs(store))
        regroup(store.db)
        store.db.execute('UPDATE jev_results SET stale=1')
        store.db.execute("DELETE FROM ledger_meta WHERE key='setting:legacy_index'")
        store._touch_ledger()
    return path


def overlap_preview(store, jobs):
    """Only summarize the specific voucher numbers present in incoming worksheets."""
    seen, alerts = {}, {}
    incoming = set()
    replacing = set()
    for _, spec, result, replace, _ in jobs:
        incoming.update(result.numbers)
        if replace:
            replacing.update(s["id"] for s in store.sources() if s['kind'] == spec.kind and s['sheet'] == spec.sheet
                and (s['sha256'] == result.fingerprint or s['original_path'] == str(spec.path.resolve())))
    if not incoming:
        return []
    for r in store.db.execute("""SELECT e.fiscal_year,e.period,e.voucher_type,e.voucher_no,e.source_id,
        e.entry_date,s.filename,s.sheet,e.row_no FROM entries e JOIN sources s ON s.id=e.source_id"""):
        key = tuple(r[:4])
        if key in incoming and r[4] not in replacing:
            seen.setdefault(key, f"{r[5]} {r[6]}/{r[7]} 第 {r[8]} 行")
    for _, spec, result, _, _ in jobs:
        for key, (date, row, _, multi) in result.numbers.items():
            location = f"{date} {spec.path.name}/{spec.sheet} 第 {row} 行"
            if multi or key in seen:
                alerts[key] = f"{key[0]}/{key[1]} {key[2]}{key[3]}    " + seen.get(key, "同表跨日期") + " · " + location
            seen[key] = location
    return list(alerts.values())
