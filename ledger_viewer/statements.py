"""Read a financial statement from its imported snapshot, independently of entry filters."""
from dataclasses import dataclass
from datetime import date
import json
import re

from openpyxl.utils import get_column_letter

from .account_links import account_index, clean_label, resolve_accounts
from .importer import format_money
from .reconciliation import load_plan


@dataclass(frozen=True)
class Period:
    label: str = '期间未注明'
    start: tuple = ()
    end: tuple = ()

    @property
    def key(self):
        return f'{self.end[0]}-{int(self.end[1]):02}' if self.end else ''


def statement_period(text):
    """Only use a clearly identified reporting date or range. Never infer from file names."""
    text = re.sub(r'\s+', '', text)
    match = re.search(r'(?<!\d)((?:19|20)\d{2})年(\d{1,2})月?[—–~～至-](\d{1,2})月', text)
    if match:
        year, first, last = match.groups()
        if 1 <= int(first) <= int(last) <= 12:
            return Period(match[0], (year, str(int(first))), (year, str(int(last))))
        return Period()
    matches = list(re.finditer(r'(?<!\d)((?:19|20)\d{2})[年./-](\d{1,2})(?:[月./-](\d{1,2})日?|月)?(?!\d)', text))
    if len(matches) == 2 and text[matches[0].end():matches[1].start()] in ('至', '—', '–', '～', '~', '-'):
        first, last = (statement_period(m[0]) for m in matches)
        if first.start and last.end and first.key <= last.key:
            return Period(first.label + ' 至 ' + last.label, first.start, last.end)
        return Period()
    if len(matches) == 1:
        year, month, day = matches[0].groups()
        try:
            date(int(year), int(month), int(day or 1))
        except ValueError:
            return Period()
        pair = (year, str(int(month)))
        return Period(matches[0][0], pair, pair)
    annual = re.search(r'(?<!\d)((?:19|20)\d{2})年度?(?!\d)', text)
    if not matches and annual:
        return Period(annual[0], (annual[1], '1'), (annual[1], '12'))
    return Period()


def row_style(label, kind):
    compact = re.sub(r'\s+', '', label)
    name = clean_label(compact).rstrip('：:')
    if (name.endswith('总计') or name in ('资产合计', '净利润', '综合收益总额')
            or (name.startswith(('负债和', '负债及', '负债与')) and name.endswith('合计'))):
        return 'total'
    if name.endswith(('合计', '小计')) or name in ('营业利润', '利润总额'):
        return 'subtotal'
    if (compact.endswith(('：', ':')) or re.match(r'^[一二三四五六七八九十]+、', compact)
            or name in ('流动资产', '非流动资产', '流动负债', '非流动负债', '所有者权益', '股东权益')):
        return 'section'
    if compact.startswith('其中') or (kind == 'income_statement' and not compact.startswith(('加', '减'))):
        return 'nested'
    return 'ordinary'


@dataclass(frozen=True)
class Line:
    identity: tuple
    amounts: tuple
    style: str

    @property
    def title(self):
        return self.identity[-1]


class Statement:
    def __init__(self, store, source):
        self.source = source
        self.kind = source['kind']
        meta = json.loads(source['mapping_json'])
        self.mapping = meta['mapping']
        self.headers = meta.get('headers', [])
        self.header_row = meta.get('header_row', 1)
        titles = store.db.execute('SELECT left_item FROM report_rows WHERE source_id=? AND row_no<? ORDER BY row_no',
                                  (source['id'], self.header_row))
        self.title_rows = [r[0] for r in titles]
        title = '\n'.join(self.title_rows)
        self.period = statement_period(title)
        company = re.search(r'(?:编制单位|企业名称|单位名称)\s*[:：]?\s*(.+?)(?=\s{2,}|\n|币种|金额单位|单位[:：]|$)', title)
        self.company = company[1].strip() if company else ''
        units = re.findall(r'(?<!编制)(?:金额单位|币种|单位)\s*[:：]\s*[^\s]+', title)
        self.unit = '  '.join(units) or '单位未注明'
        form = re.search(r'会[\u4e00-\u9fff]*\s*\d+\s*表', title)
        self.form = form[0] if form else ''
        self.columns = {}
        self.sections = {}
        for side in ('left', 'right'):
            if side + '_item' in self.mapping:
                self.columns[side] = [f'{side}_amount_{i}' for i in (1, 2, 3)
                                      if f'{side}_amount_{i}' in self.mapping]
                self.sections[side] = []

    def label(self, field):
        index = self.mapping[field]
        if index < len(self.headers) and self.headers[index]:
            return self.headers[index]
        return '项目' if field.endswith('_item') else '金额 ' + field[-1]

    def cell(self, field, row):
        return get_column_letter(self.mapping[field] + 1) + str(row)

    def load(self, store):
        for side in self.sections:
            self.sections[side].clear()
        for row in store.report_rows(self.source['id']):
            if row['row_no'] <= self.header_row:
                continue
            for side, fields in self.columns.items():
                title = row[side + '_item']
                values = tuple('' if row[f + '_cents'] is None else format_money(row[f + '_cents'], comma=True)
                               for f in fields)
                if title or any(values):
                    identity = (self.kind, self.source['id'], row['row_no'], side, title)
                    self.sections[side].append(Line(identity, values, row_style(title, self.kind)))
        self.accounts = [dict(r) for r in store.db.execute('SELECT key,code,name FROM accounts ORDER BY code,name')]
        index = account_index(self.accounts)
        plan = load_plan(store)
        self.links = {}
        self.reverse = {}
        for lines in self.sections.values():
            for line in lines:
                _, keys, basis = resolve_accounts(store, *line.identity, accounts=self.accounts, plan=plan, index=index)
                self.links[line.identity] = keys, basis
                if basis:
                    for key in keys:
                        self.reverse.setdefault(key, []).append((basis, line.identity))

    def match(self, key):
        # Prefer confirmed mappings over hints. Ambiguous hints should never move the reader.
        hits = self.reverse.get(key, []).copy()
        if key.startswith('C:'):
            for n in range(len(key) - 1, 2, -1):
                hits.extend(self.reverse.get(key[:n], ()))
        for basis in ('已设置映射', '同名科目', '相关科目'):
            candidates = {item for reason, item in hits if reason == basis}
            if candidates:
                return candidates.pop() if len(candidates) == 1 else None
        return None
