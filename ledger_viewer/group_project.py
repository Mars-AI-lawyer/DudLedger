"""Independent project index. Attaching a book never opens it in create mode."""

import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from uuid import uuid4

from .store import LedgerStore


def inspect_book(path):
    path = Path(path).expanduser().resolve(strict=True)
    with closing(LedgerStore.connect_existing(path)) as store:
        store.db.execute('BEGIN')
        fmt = store.db.execute("SELECT value FROM ledger_meta WHERE key='format'").fetchone()
        if not fmt or fmt[0] not in {f'legal-ledger-viewer-v{i}' for i in range(1, 8)}:
            raise ValueError('请选择兼容的 DudLedger 账套')
        sources = store.sources()
        periods = sorted({m for m in store.entry_months() if m})
        from .statements import Statement

        for source in sources:
            if source['kind'] in ('balance_sheet', 'income_statement'):
                key = Statement(store, source).period.key
                if key:
                    periods.append(key)
        currencies = set()
        if 'currency' in {r[1] for r in store.db.execute('PRAGMA main.table_info(entries)')}:
            currencies.update(
                r[0] for r in store.db.execute("SELECT DISTINCT currency FROM entries WHERE currency<>''")
            )
        if any(s['kind'] == 'party_balance' for s in sources):
            for stamp, currency in store.db.execute('SELECT DISTINCT stamp,currency FROM party_balances'):
                periods.append(stamp[:7])
                currencies.add(currency)
        return dict(
            path=str(path),
            name=path.stem,
            uid=store.setting('book_uid'),
            periods=sorted(set(periods)),
            currencies=sorted(currencies),
            kinds=sorted({r['kind'] for r in sources}),
            fingerprints=sorted([r['sha256'], r['sheet'], r['kind']] for r in sources),
        )


def verify_book(book, path=None):
    current = inspect_book(path or book['path'])
    if book['uid']:
        if book['uid'] != current['uid']:
            raise ValueError('账套标识不同，请核对公司与来源')
    elif not book['fingerprints'] or book['fingerprints'] != current['fingerprints']:
        raise ValueError('旧账缺少标识或来源变化，请核对后重新关联')
    if path and current['fingerprints'] != book['fingerprints']:
        raise ValueError('重新定位的账套来源有变化，请重新核对')
    return current


class Project:
    def __init__(self, path, create=False):
        self.path = Path(path).resolve()
        if create:
            self.path.touch(exist_ok=False)
        with closing(self.connect()) as db, db:
            if create:
                db.execute('CREATE TABLE project (id TEXT PRIMARY KEY, version INTEGER, data TEXT)')
                db.execute(
                    'INSERT INTO project VALUES (?,0,?)',
                    (uuid4().hex, '{"companies":{},"edges":[],"books":{},"history":[]}'),
                )
            self.id, self.version, raw = db.execute('SELECT id,version,data FROM project').fetchone()
            self.data = json.loads(raw)
        self.companies = self.data['companies']
        self.edges = self.data['edges']
        self.books = self.data['books']

    def connect(self):
        return sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True)

    def save(self):
        with closing(self.connect()) as db, db:
            changed = db.execute(
                'UPDATE project SET data=?,version=version+1 WHERE id=? AND version=?',
                (json.dumps(self.data, ensure_ascii=False), self.id, self.version),
            )
            if not changed.rowcount:
                raise ValueError('项目已在别处更新，请重新打开再编辑')
        self.version += 1

    def company(self, name, code='', *, cid=None, included=True, aliases=()):
        name, code = name.strip(), code.strip().upper()
        if not name:
            raise ValueError('请填写公司名称')
        found = next((k for k, v in self.companies.items() if code and v['code'] == code), None)
        if found and not cid:
            return found
        if found and found != cid:
            raise ValueError('该信用代码已关联其他公司')
        cid = cid or uuid4().hex
        self.companies[cid] = dict(name=name, code=code, included=included, aliases=list(aliases))
        return cid

    def relate(self, parent, child, kind='投资', ratio='', valid='', source='手工', **extra):
        if parent not in self.companies or child not in self.companies:
            raise ValueError('请先添加关系双方')
        edge = dict(
            parent=parent,
            child=child,
            kind=kind,
            ratio=str(ratio),
            valid=valid,
            source=source,
            checked=date.today().isoformat(),
            **extra,
        )
        for i, old in enumerate(self.edges):
            if (old['parent'], old['child'], old['kind']) == (parent, child, kind):
                self.data['history'].append(old)
                self.edges[i] = edge
                return
        self.edges.append(edge)

    def tree(self):
        children = {c: [] for c in self.companies}
        for edge in self.edges:
            children[edge['parent']].append(edge)
        seen = set()
        roots = self.companies.keys() - {e['child'] for e in self.edges}
        for root in sorted(self.companies, key=lambda k: k not in roots):
            if root in seen:
                continue
            stack = [(root, (), {})]
            while stack:
                cid, chain, edge = stack.pop()
                yield cid, chain, edge, cid in chain
                if cid in seen:
                    continue
                seen.add(cid)
                stack.extend((e['child'], (*chain, cid), e) for e in reversed(children[cid]))

    def bind(self, cid, path, bid=None):
        info = verify_book(self.books[bid], path) if bid else inspect_book(path)
        if not info['uid'] and not info['fingerprints']:
            raise ValueError('空旧账请先在桌面端打开以生成标识')
        for key, old in self.books.items():
            if key != bid and (old['path'] == info['path'] or (info['uid'] and old['uid'] == info['uid'])):
                raise ValueError('该账套已关联，请使用重新定位')
        bid = bid or uuid4().hex
        self.books[bid] = dict(info, company=cid)
        return bid

    def assignments(self, folder):
        for path in sorted(Path(folder).rglob('*')):
            if (
                path.suffix.lower() not in ('.xlsx', '.xlsm', '.xls', '.csv')
                or path.name.startswith(('~$', '.'))
                or not path.is_file()
            ):
                continue
            hits = [
                key
                for key, c in self.companies.items()
                if c['included']
                and any(s and s in str(path.relative_to(folder)) for s in (c['name'], *c['aliases']))
            ]
            yield path, hits[0] if len(hits) == 1 else None
