"""Local task snapshots. Only the desktop may turn a draft into a ledger issue."""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .agent_query import evidence
from .importer import format_money, money
from .issue_store import _link_voucher
from .voucher_notes import voucher_key


def registry():
    folder = Path.home() / '.dudledger' / 'handoff'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(folder / 'tasks.sqlite')
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, book TEXT, meta TEXT, position TEXT,
          draft TEXT, status TEXT DEFAULT '已交接', issue INTEGER);
        CREATE TABLE IF NOT EXISTS evidence(task TEXT, seq INTEGER, payload TEXT, PRIMARY KEY(task, seq));
        CREATE TABLE IF NOT EXISTS events(task TEXT, action TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
    """)
    return db


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def version(store):
    values = [store.setting(k) for k in ('book_uid', 'data_revision', 'reconciliation_plan', 'party_accounts')]
    values.extend([r['id'], r['sha256'], r['sheet'], r['mapping_json']] for r in store.sources())
    values.extend([r['name'], r['aliases_json']] for r in store.related_parties())
    return hashlib.sha256(dump(values).encode()).hexdigest()


def create(
    store,
    title,
    *,
    keys=None,
    filters=None,
    position=None,
    company='',
    project='',
    previous='',
    reviewed=(),
    comment='',
    cancelled=None,
    progress=None,
):
    if not title.strip() or not store.setting('book_uid'):
        raise ValueError('请填写任务并先打开账套')
    task = uuid4().hex
    revision = version(store)
    filters = dict(filters or {})
    if keys is not None:
        filters = {'selected_keys': list(keys)}
    if not previous:
        total = store.scope_summary(**filters)
        if not total['lines'] or total['pending'] or store.setting('legacy_index') == '1':
            raise ValueError('没有可交接分录，或含同号待核凭证，请先核对')
        if keys is not None and total['vouchers'] != len(set(keys)):
            raise ValueError('勾选范围已变化，请重新核对')

    def selected_rows():
        from .analysis_api import iter_entries

        # Order by stable entry id; the private UI position retains the user's sort.
        query = {k: v for k, v in filters.items() if k not in ('sort_by', 'descending')}
        for r in iter_entries(store, **query):
            yield dict(evidence(r), sha256=r['sha256'])

    meta = dict(
        task=task,
        title=title.strip(),
        revision=revision,
        project=project,
        company=company,
        book=store.setting('book_uid'),
        created=datetime.now().isoformat(timespec='seconds'),
        scope='勾选凭证' if keys is not None else '当前筛选' if filters else '整本分录',
        previous=previous,
        comment=comment,
    )
    with closing(registry()) as db, db:
        if previous:
            old = load(db, previous)
            check_version(store, old)
            if old['meta']['project'] != project:
                raise ValueError('项目不一致')
            prior = db.execute('SELECT payload FROM evidence WHERE task=? ORDER BY seq', (previous,))
            lines = (json.loads(r[0]) for r in prior)
            meta['scope'] = '剩余凭证'
            position = old['position']
        else:
            lines = selected_rows()
        seq = debit = credit = 0
        refs = set()
        excluded = set(reviewed) if previous else set()
        matched = set()
        for line in lines:
            if seq % 250 == 0:
                if cancelled and cancelled.is_set():
                    raise ValueError('已停止交接')
                if progress:
                    progress(f'正在生成本地快照 · {seq:,} 行')
            if line['voucher_ref'] in excluded:
                matched.add(line['voucher_ref'])
                continue
            refs.add(line['voucher_ref'])
            debit += money(line['debit'])
            credit += money(line['credit'])
            db.execute('INSERT INTO evidence VALUES(?,?,?)', (task, seq, dump(line)))
            seq += 1
        if matched != excluded:
            raise ValueError('已核凭证超出原任务范围')
        if not previous and (seq, len(refs), debit, credit) != tuple(
            total[k] for k in ('lines', 'vouchers', 'debit', 'credit')
        ):
            raise ValueError('快照与所选范围不一致，请重新选择')
        if cancelled and cancelled.is_set():
            raise ValueError('已停止交接')
        if not seq or version(store) != revision:
            raise ValueError('没有剩余凭证，或账套已变动')
        meta.update(lines=seq, vouchers=len(refs), debit=format_money(debit), credit=format_money(credit))
        private = dict(position or {})
        private['reviewed'] = list(set(private.get('reviewed', ())) | excluded)
        db.execute(
            'INSERT INTO tasks(id,book,meta,position) VALUES(?,?,?,?)',
            (task, meta['book'], dump(meta), dump(private)),
        )
        db.execute("INSERT INTO events(task,action) VALUES(?,'创建任务')", (task,))
    return meta


def load(db, task):
    row = db.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
    if not row:
        raise ValueError('任务不存在')
    history = [dict(r) for r in db.execute('SELECT action,at FROM events WHERE task=? ORDER BY rowid', (task,))]
    return {
        **dict(row),
        'history': history,
        **{k: json.loads(row[k]) if row[k] else None for k in ('meta', 'position', 'draft')},
    }


def list_tasks(store):
    with closing(registry()) as db:
        return [
            load(db, r[0])
            for r in db.execute(
                'SELECT id FROM tasks WHERE book=? ORDER BY rowid DESC', (store.setting('book_uid'),)
            )
        ]


def page(task, offset=0, limit=100):
    if not 1 <= limit <= 500 or offset < 0:
        raise ValueError('分页范围无效')
    with closing(registry()) as db:
        meta = load(db, task)['meta']
        rows = [
            json.loads(r[0])
            for r in db.execute(
                'SELECT payload FROM evidence WHERE task=? ORDER BY seq LIMIT ? OFFSET ?', (task, limit, offset)
            )
        ]
        return dict(meta, rows=rows, next_offset=offset + limit if offset + limit < meta['lines'] else None)


def check_version(store, item):
    if item['book'] != store.setting('book_uid') or item['meta']['revision'] != version(store):
        raise ValueError('账套、来源、别名或映射已变动，旧任务需重新复核，请重新交接')


def validate(db, item, draft):
    fields = {'task', 'revision', 'title', 'description', 'materials', 'evidence'}
    if (
        not isinstance(draft, dict)
        or set(draft) != fields
        or any(not isinstance(draft[k], str) or len(draft[k]) > 20000 for k in fields - {'evidence'})
    ):
        raise ValueError('草稿字段无效')
    if not draft['title'].strip() or any(draft[k] != item['meta'][k] for k in ('task', 'revision')):
        raise ValueError('任务、版本或标题无效')
    if not isinstance(draft['evidence'], list) or not draft['evidence']:
        raise ValueError('缺少分录引用')
    refs = {}
    for ref in draft['evidence']:
        if (
            not isinstance(ref, dict)
            or set(ref) != {'id', 'voucher_ref', 'debit', 'credit'}
            or type(ref['id']) is not int
            or ref['id'] in refs
        ):
            raise ValueError('引用格式错误或重复')
        refs[ref['id']] = ref
    checked = []
    for (raw,) in db.execute('SELECT payload FROM evidence WHERE task=?', (item['id'],)):
        row = json.loads(raw)
        if row['id'] in refs:
            if any(row[k] != v for k, v in refs.pop(row['id']).items()):
                raise ValueError('引用或借贷金额与快照不符')
            checked.append(row)
    if refs:
        raise ValueError('引用越出任务范围')
    return checked


def submit(task, draft):
    with closing(registry()) as db, db:
        item = load(db, task)
        validate(db, item, draft)
        if not db.execute(
            "UPDATE tasks SET draft=?,status='待复核' WHERE id=? AND status='已交接'", (dump(draft), task)
        ).rowcount:
            raise ValueError('草稿已提交或已处理')
        db.execute("INSERT INTO events(task,action) VALUES(?,'提交草稿')", (task,))


def decide(store, task, accept):
    with closing(registry()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        item = load(db, task)
        if item['book'] != store.setting('book_uid') or item['status'] != '待复核':
            raise ValueError('非当前账套或任务已处理')
        issue = None
        if accept:
            draft = item['draft']
            lines = validate(db, item, draft)
            with store.db:
                store.db.execute('BEGIN IMMEDIATE')
                check_version(store, item)
                marker = 'setting:adopted_' + task
                existing = store.setting('adopted_' + task)
                if existing:
                    issue = int(existing)
                else:
                    keys = set()
                    for line in lines:
                        r = store.entry(line['id'])
                        if not r or evidence(r) != {k: v for k, v in line.items() if k != 'sha256'}:
                            raise ValueError('凭证已变化，请复核')
                        keys.add(voucher_key(r))
                    issue = store.db.execute(
                        'INSERT INTO dd_issues(title,description,materials) VALUES(?,?,?)',
                        (draft['title'].strip(), draft['description'] + '\n任务 ' + task, draft['materials']),
                    ).lastrowid
                    for key in keys:
                        _link_voucher(store, issue, key)
                    store.db.execute('INSERT INTO ledger_meta VALUES(?,?)', (marker, str(issue)))
        status = '已采纳' if accept else '已拒绝'
        db.execute('UPDATE tasks SET status=?,issue=? WHERE id=?', (status, issue, task))
        db.execute('INSERT INTO events(task,action) VALUES(?,?)', (task, status))
        return issue


def selftest():
    from tempfile import TemporaryDirectory

    from .importer import ImportSpec
    from .store import LedgerStore

    with TemporaryDirectory() as directory:
        root = Path(directory)
        sample = root / 'sample.csv'
        sample.write_text(
            '日期,凭证号,科目,借方,贷方\n2025-01-01,1,应收账款,1,\n2025-01-01,1,营业收入,,1\n', encoding='utf-8'
        )
        with closing(LedgerStore(root / 'sample.sqlite')) as store:
            store.import_sheet(
                ImportSpec(sample, 'CSV', 1, 'entry', dict(date=0, voucher_no=1, account_name=2, debit=3, credit=4))
            )
            total = store.scope_summary()
            if (
                total['lines'] != 2
                or total['vouchers'] != 1
                or total['debit'] != total['credit']
                or total['debit'] != 100
            ):
                raise ValueError('模拟凭证自检失败')
            return dict(
                ok=True,
                lines=2,
                vouchers=1,
                debit='1.00',
                credit='1.00',
                rows=[evidence(r) for r in store.entries()],
                next_offset=None,
            )


def main(argv):
    parser = argparse.ArgumentParser(prog='DudLedger --agent-task')
    parser.add_argument('task')
    parser.add_argument('action', choices=('read', 'submit'), default='read', nargs='?')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=100)
    args = parser.parse_args(argv)
    try:
        if args.task == 'selftest':
            print(dump(selftest()))
        elif not re.fullmatch('[0-9a-f]{32}', args.task):
            raise ValueError('无效任务编号')
        elif args.action == 'read':
            print(dump(page(args.task, args.offset, args.limit)))
        else:
            submit(args.task, json.load(sys.stdin))
            print(dump(dict(status='待复核')))
        return 0
    except (ValueError, sqlite3.Error, OSError) as exc:
        print(dump(dict(error=str(exc))), file=sys.stderr)
        return 1
