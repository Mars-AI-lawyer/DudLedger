"""Single-company review, group evidence and explicit local Agent handoff."""

import json
import shlex
import sys
import tkinter as tk
from contextlib import ExitStack, closing
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import DISPLAY_VERSION, agent_tasks
from .detail_filters import make_condition
from .group_analysis import (
    CATEGORIES,
    bilateral,
    party_report,
    preview_balances,
    statement_analysis,
    write_balances,
)
from .group_project import verify_book
from .group_ui import action, bar, choose, guard, position, restore, table, window
from .importer import sheet_names
from .store import LedgerStore


def require(app):
    if not app.store:
        raise ValueError('请先打开账套')
    if app.import_busy or not app.workbench.flush():
        raise ValueError('请等待导入或保存完成')


def menu(app):
    popup = tk.Menu(app, tearoff=False)
    for label, func in [
        ('多方挂账', parties),
        ('两表分析', statements),
        ('导入逐户余额…', import_aux),
        ('Agent 接力与待复核…', tasks),
        ('复制 Agent 配置指令', setup),
    ]:
        popup.add_command(label=label, command=guard(app, lambda f=func: f(app)))
    try:
        popup.tk_popup(app.winfo_pointerx(), app.winfo_pointery())
    finally:
        popup.grab_release()


def import_aux(app, path=None, *, follow=True):
    require(app)
    name = path or filedialog.askopenfilename(
        parent=app, title='逐户期末余额 · 客户或供应商', filetypes=[('表格', '*.csv *.xlsx *.xls *.xlsm')]
    )
    if not name:
        return
    path = Path(name)
    sheets = sheet_names(path)
    sheet = sheets[0] if len(sheets) == 1 else choose(app, '选择逐户余额表', {s: s for s in sheets})
    if not sheet:
        return
    win = window(app, f'{path.name} / {sheet} · 导入至 {app.store.path.name}', '800x525')
    ttk.Label(
        bar(win),
        text='表样   科目 ｜ 客户或供应商 ｜ 期末方向（借 / 贷） ｜ 期末余额（元）    单科目清单可省略科目列',
    ).pack()
    fields = []
    for line in [
        [('截止日', '', 14), ('币种', 'CNY', 6), ('表头行', '1', 4), ('单科目', '', 16)],
        [('手选列号（科目、对象、方向、余额，逗号分隔。单科目填后三项）', '', 17)],
    ]:
        frame = bar(win)
        for label, default, width in line:
            ttk.Label(frame, text=label).pack(side='left')
            entry = ttk.Entry(frame, width=width)
            entry.insert(0, default)
            entry.pack(side='left', padx=6)
            fields.append(entry)
    summary = tk.StringVar(value='请填写截止日 YYYY-MM-DD，核对币种及金额单位。部门、项目及多维混排请先整理。')
    ttk.Label(bar(win), textvariable=summary).pack(side='left')
    tools = bar(win, True)
    view = table(win, [('原行', 60), ('科目', 170), ('往来对象', 240), ('方向', 80), ('余额（元）', 140)])
    checked = {}

    def preview():
        from .importer import format_money

        checked.clear()
        values = [e.get().strip() for e in fields]
        stamp, currency, header, account, cols = values
        mapping = None
        if cols:
            names = (['account'] if not account else []) + ['party', 'direction', 'amount']
            mapping = dict(zip(names, [int(n) - 1 for n in cols.replace('，', ',').split(',')], strict=True))
        result = preview_balances(path, sheet, stamp, currency, account, int(header), mapping)
        view.delete(*view.get_children())
        for n, _, _, subject, party, side, cents, _ in result['data'][:500]:
            view.insert('', 'end', values=(n, subject, party, side, format_money(abs(cents), True)))
        summary.set(
            f'可写入 {len(result["data"])} 行（预览前 500 行），排除合计 {len(result["skipped"])} 行。确认后可查逐户余额。'
        )
        checked.update(result=result, values=values)

    def write():
        if checked.get('values') != [e.get().strip() for e in fields]:
            raise ValueError('请重新执行本机预检')
        write_balances(app.store, checked['result'])
        win.destroy()
        app.refresh_all()
        app.workbench.group.sync(app.store)
        if follow:
            parties(app)

    action(tools, '本机整表预检', preview)
    action(tools, '确认写入', write, True)
    return win


def origin(ev):
    return f'{ev["filename"]} / {ev["sheet"]} · 第 {ev["row_no"]} 行'


def parties(app):
    require(app)
    win = window(app, '多方挂账 · ' + app.store.path.stem, '1020x600')
    tools = bar(win)
    periods = app.store.db.execute(
        'SELECT DISTINCT stamp,currency FROM party_balances ORDER BY stamp DESC,currency'
    )
    options = {f'期末  {s}  {c}': (s, c) for s, c in periods}
    options['发生额 · 全部期间'] = ('', '')
    options.update({f'发生额 · {m}': ('', m) for m in reversed(app.store.entry_months())})
    mode = ttk.Combobox(tools, values=list(options), state='readonly', width=27)
    mode.current(0)
    mode.pack(side='left')
    status = tk.StringVar()
    ttk.Label(bar(win), textvariable=status, wraplength=950).pack(side='left')
    categories = list(CATEGORIES.values())
    view = table(win, [('往来单位', 180), ('币种', 65), ('状态', 105)] + [(c, 148) for c in categories])
    evidence = table(
        win, [('原名', 155), ('科目', 135), ('方向与金额', 170), ('匹配依据', 110), ('取数位置', 345)], 5
    )
    records = {}

    def refresh(event=None):
        stamp, scope = options[mode.get()]
        result = party_report(
            app.store,
            stamp,
            scope if stamp else '',
            movements=not stamp,
            months=[scope] if not stamp and scope else [],
        )
        missing = result['missing']
        hint = '期末余额 · 借正贷负，不能据此抵销' if stamp else '只列借 / 贷发生额，无法判断期末挂账'
        status.set(
            f'{hint}   ·   未匹配 {missing["lines"]} 行（借 {missing["debit"]}，贷 {missing["credit"]}） · 双击单位查明细'
            + ('。缺少逐户或明确往来对象。' if not result['rows'] else '')
        )
        records.clear()
        view.delete(*view.get_children())
        evidence.delete(*evidence.get_children())
        for item in result['rows']:
            amounts = item['accounts']
            cells = [
                ' / '.join(amounts[c]) if isinstance(amounts.get(c), list) else amounts.get(c, '')
                for c in categories
            ]
            flag = '借贷两方' if item.get('both') else '多科目' if item['multiple'] else ''
            iid = view.insert('', 'end', values=(item['party'], item['currency'] or '未注明', flag, *cells))
            records[iid] = item

    def show(event=None):
        evidence.delete(*evidence.get_children())
        if view.selection():
            for e in records[view.selection()[0]]['evidence']:
                amount = (
                    e['direction'] + ' ' + e['amount'] if 'amount' in e else f'借 {e["debit"]} / 贷 {e["credit"]}'
                )
                evidence.insert('', 'end', values=(e['party'], e['account'], amount, e['basis'], origin(e)))

    def drill(event=None):
        if not view.selection():
            return
        item = records[view.selection()[0]]
        stamp, scope = options[mode.get()]
        keys, raw = item['keys'], item['raw_names']
        currency = item['currency']
        if stamp:
            options_by_currency = {
                r['currency']: r
                for r in party_report(app.store, movements=True)['rows']
                if r['party'] == item['party']
            }
            other = options_by_currency.get(scope)
            if (
                not other
                and '' in options_by_currency
                and messagebox.askokcancel(
                    '币种未注明', '只找到币种未注明的分录。查看这些明细以便人工核对？', parent=win, default='cancel'
                )
            ):
                other = options_by_currency['']
            if other:
                keys = list({e['account_key'] for e in other['evidence'] if e['category'] in item['accounts']})
                raw = other['raw_names']
                currency = other['currency']
        if not keys:
            raise ValueError('未找到对应往来分录，请补导序时账或核对主体别名')
        win.destroy()
        app._clear_report_link()
        app._reset_detail_filters()
        app.account, app.include_descendants = keys, False
        app.account_label.set(item['party'] + ' · 往来发生额')
        app.detail_conditions['counterparty'] = make_condition('counterparty', 'one_of', *raw)
        if not stamp and scope:
            app.detail_conditions['date'] = make_condition('date', 'months', scope)
        if stamp:
            app.detail_conditions['date'] = make_condition('date', 'le', stamp)
        app.detail_conditions['currency'] = (
            make_condition('currency', 'eq', currency) if currency else make_condition('currency', 'empty')
        )
        app.select_page('entries')
        app.refresh_details()

    def rules():
        mapping = json.loads(app.store.setting('party_accounts', '{}')) or CATEGORIES
        text = simpledialog.askstring(
            '本账科目范围',
            '科目前缀或名称=分类，用逗号分隔，可增删。分类限现有六类。',
            initialvalue='，'.join(f'{k}={v}' for k, v in mapping.items()),
            parent=win,
        )
        if text:
            parsed = dict(x.strip().split('=') for x in text.replace('，', ',').split(','))
            if any(not k or v not in categories for k, v in parsed.items()):
                raise ValueError('请检查科目与分类')
            app.store.save_setting('party_accounts', json.dumps(parsed, ensure_ascii=False))
            refresh()

    def estimate():
        from .group_analysis import roll_forward

        opening, currency = options[mode.get()]
        if not opening:
            raise ValueError('请在左边选择用作期初的上一期逐户余额')
        end = simpledialog.askstring(
            '按户推算', '已核实从 ' + opening + ' 次日起分录完整？确认后填写截止日 YYYY-MM-DD', parent=win
        )
        if not end:
            return
        report = roll_forward(app.store, opening, end, currency, complete=True)
        result = window(win, '逐户推算 · 借正贷负 · 推算减原表 · 缺期初或原表不补零', '960x500')
        grid = table(
            result,
            [
                ('对象', 155),
                ('科目', 110),
                ('期初', 100),
                ('发生借', 100),
                ('发生贷', 100),
                ('推算期末', 105),
                ('实际期末', 105),
                ('差额', 100),
            ],
        )
        for i, r in enumerate(report['rows']):
            grid.insert(
                '',
                'end',
                iid=str(i),
                values=[
                    r[k] if r[k] is not None else '待补'
                    for k in (
                        'party',
                        'category',
                        'opening',
                        'debit',
                        'credit',
                        'estimated',
                        'actual',
                        'difference',
                    )
                ],
            )
        sources = table(result, [('依据', 100), ('原名', 185), ('原位置', 450)], 4)

        def source(event):
            sources.delete(*sources.get_children())
            if grid.selection():
                for e in report['rows'][int(grid.selection()[0])]['evidence']:
                    label = {'opening': '期初', 'movement': '发生', 'actual': '实际期末'}[e['stage']]
                    sources.insert('', 'end', values=(label, e['party'], origin(e)))

        grid.bind('<<TreeviewSelect>>', source)

    action(tools, '按户推算', estimate)
    action(tools, '调整科目', rules)
    action(tools, '导入逐户余额', lambda: (win.destroy(), import_aux(app)))
    action(tools, '查关联明细', drill, True)
    mode.bind('<<ComboboxSelected>>', guard(win, refresh))
    view.bind('<<TreeviewSelect>>', show)
    view.bind('<Double-1>', guard(win, drill))
    refresh()


def statements(app):
    require(app)
    docs = statement_analysis(app.store)
    if not docs:
        if messagebox.askyesno('缺少报表', '请补导资产负债表或利润表，现在选择文件？', parent=app):
            app.import_file()
        return
    win = window(app, '两表分析 · 按原表各列分别计算', '980x570')
    tools = bar(win)
    choice = ttk.Combobox(
        tools,
        values=[f'{app.report_labels[d["kind"]]} · {d["period"]} · {d["filename"]} / {d["sheet"]}' for d in docs],
        width=54,
        state='readonly',
    )
    choice.current(0)
    choice.pack(side='left')
    info = tk.StringVar()
    ttk.Label(bar(win), textvariable=info, wraplength=890).pack(side='left')
    view = table(
        win,
        [
            ('项目', 190),
            ('原表金额（按列名）', 300),
            ('期末减年初 / 上年末', 115),
            ('变动率', 90),
            ('原位置', 110),
            ('映射', 110),
        ],
    )

    def show(event=None):
        d = docs[choice.current()]
        metrics = '    '.join(
            k + '  ' + '  '.join(f'{m} {v}' for m, v in data.items()) for k, data in d['metrics'].items()
        )
        info.set(
            '   '.join([d['company'] or '主体未注明', d['period'], d['unit']])
            + '\n'
            + metrics
            + '\n请核对单体或合并、币种及单位。双击回查发生额，包含结转分录，原表数不随筛选变化。'
        )
        view.delete(*view.get_children())
        for i, line in enumerate(d['lines']):
            amounts = '   '.join(k + ' ' + v for k, v in zip(line['labels'], line['amounts']) if v is not None)
            view.insert(
                '',
                'end',
                iid=str(i),
                values=(
                    line['title'],
                    amounts,
                    line.get('change', ''),
                    line.get('rate', ''),
                    ' / '.join(line['cells']),
                    line['basis'],
                ),
            )

    def drill(event=None):
        if not view.selection():
            return
        d = docs[choice.current()]
        line = d['lines'][int(view.selection()[0])]
        win.destroy()
        host = app.workbench
        if host.show_statement():
            doc = host.statement.docs[d['source_id']]
            host.statement.choose(d['kind'], doc.period.key, d['source_id'])
            host.statement.drill((d['kind'], d['source_id'], line['row_no'], line['side'], line['title']))

    choice.bind('<<ComboboxSelected>>', show)
    action(tools, '查明细', drill)
    action(tools, '核对差额与映射', lambda: (win.destroy(), app.open_reconciliation()))
    action(tools, '补导报表', lambda: (win.destroy(), app.import_file()))
    view.bind('<Double-1>', guard(win, drill))
    show()


def compare(panel):
    p = panel.project
    if not p:
        raise ValueError('请先打开集团项目')
    app = panel.app
    names = {k: v['name'] + ' ' + v['code'] for k, v in p.companies.items() if v['included']}
    a = choose(app, '甲方', names)
    if not a:
        return
    b = choose(app, '乙方', {k: v for k, v in names.items() if k != a})
    if not b:
        return
    with ExitStack() as stack:
        stores = []
        for c in (a, b):
            if not panel.books(c):
                messagebox.showinfo('待补账', names[c] + ' 尚未关联账套', parent=app)
                return
            bid = panel.pick_book(c)
            if not bid:
                return
            path = verify_book(p.books[bid])['path']
            store = stack.enter_context(closing(LedgerStore.connect_existing(Path(path))))
            store.db.execute('BEGIN')
            stores.append(store)
        scopes = [set(map(tuple, party_report(s)['scopes'])) for s in stores]
        common = sorted(scopes[0] & scopes[1], reverse=True)
        if not common:
            messagebox.showinfo('待补账', '双方缺少相同截止日、币种的逐户余额。', parent=app)
            return
        selected = choose(
            app,
            '确认双方同日、同币种、单位为元，按应收对应付',
            {
                str(i): f'{names[a]} ↔ {names[b]} · {stamp} · {currency} 元'
                for i, (stamp, currency) in enumerate(common)
            },
        )
        if selected is None:
            return
        stamp, currency = common[int(selected)]
        results = bilateral(*stores, p.companies[a]['name'], p.companies[b]['name'], stamp, currency)
    win = window(app, f'{names[a]} ↔ {names[b]} · {stamp} · {currency} 元')
    ttk.Label(bar(win), text='差额 = 应收 − 对方应付。单击查看双方原行，请核对跨期、在途、分类及合同结算。').pack()
    view = table(win, [('应收方', 170), ('应收', 150), ('对方应付', 150), ('差额', 160)], 2)
    evidence = table(win, [('应收方证据', 370), ('应付方证据', 370)])
    for n, r in enumerate(results):
        view.insert(
            '',
            'end',
            iid=str(n),
            values=[
                r[k] if r[k] is not None else '待补账'
                for k in ('receivable_company', 'receivable', 'payable', 'difference')
            ],
        )

    def show(event=None):
        from itertools import zip_longest

        evidence.delete(*evidence.get_children())
        if view.selection():
            for pair in zip_longest(*results[int(view.selection()[0])]['evidence']):
                evidence.insert(
                    '',
                    'end',
                    values=[
                        origin(e) + ' · ' + e['party'] + ' ' + e['direction'] + e['amount'] if e else '—'
                        for e in pair
                    ],
                )

    view.bind('<<TreeviewSelect>>', show)
    view.selection_set('0')


def cli():
    args = [sys.executable]
    if not getattr(sys, 'frozen', False):
        args.append(str(Path(__file__).resolve().parents[1] / 'run.py'))
    return shlex.join(args + ['--agent-task'])


def copy(owner, text):
    owner.clipboard_clear()
    owner.clipboard_append(text)
    messagebox.showinfo(
        '已复制', '仅交给可信的本机 Agent。其文件权限由运行环境控制，云端模型可能收到所读内容。', parent=owner
    )


def setup(owner):
    skill = Path(__file__).with_name('skills') / 'dudledger-query' / 'SKILL.md'
    copy(
        owner,
        f'使用 DudLedger {DISPLAY_VERSION}，先阅读 {skill}，运行 {cli()} selftest。仅按我提供的任务编号查账，不扫描本地目录。',
    )


def tasks(app):
    require(app)
    win = window(app, 'Agent 接力 · ' + app.store.path.stem, '960x610')
    from .background import BackgroundTasks

    worker = BackgroundTasks(win)
    tools = bar(win)
    scope = ttk.Combobox(tools, values=('勾选凭证', '当前筛选分录', '整本账套分录'), width=15, state='readonly')
    scope.current(0)
    scope.pack(side='left')
    title = ttk.Entry(tools, width=32)
    title.insert(0, '核对往来及需补材料')
    title.pack(side='left', padx=6)
    buttons = bar(win, True)
    view = table(win, [('状态', 90), ('任务', 260), ('范围', 125), ('凭证', 65), ('分录', 65), ('时间', 170)], 5)
    status = tk.StringVar(value='选中任务查看草稿，只有人工采纳才写入问题工作台。')
    ttk.Label(bar(win), textvariable=status, wraplength=875).pack(side='left')
    detail = tk.Text(win, height=6, wrap='word', state='disabled')
    detail.pack(fill='x', padx=12)
    refs = table(win, [('凭证', 125), ('日期', 110), ('科目', 140), ('借方', 110), ('贷方', 110), ('原行', 245)], 5)
    items, lines = {}, {}
    pager = dict(offset=0, task='')

    def turn(delta):
        item = selected(False)
        target = pager['offset'] + delta * 200
        if not 0 <= target < item['meta']['lines']:
            return
        pager['offset'] = target
        show()

    action(buttons, '‹', lambda: turn(-1))
    action(buttons, '›', lambda: turn(1))

    def project():
        panel = app.workbench.group
        if panel.project and any(b['uid'] == app.store.setting('book_uid') for b in panel.project.books.values()):
            return panel.project.id
        return ''

    def selected(check=True):
        if not view.selection():
            raise ValueError('请先选择任务')
        item = items[view.selection()[0]]
        if check:
            agent_tasks.check_version(app.store, item)
            if item['meta']['project'] and item['meta']['project'] != project():
                raise ValueError('请先打开任务所属项目')
        return item

    def refresh(task=None):
        items.clear()
        view.delete(*view.get_children())
        for item in agent_tasks.list_tasks(app.store):
            meta = item['meta']
            items[item['id']] = item
            view.insert(
                '',
                'end',
                iid=item['id'],
                values=(
                    item['status'],
                    meta['title'],
                    meta['scope'],
                    meta['vouchers'],
                    meta['lines'],
                    meta['created'],
                ),
            )
        if items:
            view.selection_set(task or next(iter(items)))

    def show(event=None):
        if not view.selection():
            return
        item = selected(False)
        meta = item['meta']
        draft = item['draft'] or {}
        if pager['task'] != item['id']:
            pager.update(task=item['id'], offset=0)
        hint = f'第 {pager["offset"] // 200 + 1}/{(meta["lines"] + 199) // 200} 页    {meta["company"]}    借 {meta["debit"]}    贷 {meta["credit"]}    {item["id"]}'
        try:
            selected()
        except ValueError as exc:
            hint = str(exc)
        status.set(hint)
        detail.configure(state='normal')
        detail.delete('1.0', 'end')
        history = '  ·  '.join(e['at'] + ' UTC ' + e['action'] for e in item['history'])
        detail.insert(
            '1.0',
            '\n'.join(
                filter(
                    None,
                    [
                        meta['title'],
                        meta.get('comment', ''),
                        draft.get('title', ''),
                        draft.get('description', ''),
                        draft.get('materials', ''),
                        history,
                    ],
                )
            ),
        )
        detail.configure(state='disabled')
        refs.delete(*refs.get_children())
        lines.clear()
        cited = {r['id'] for r in draft.get('evidence', [])}
        for row in agent_tasks.page(item['id'], pager['offset'], 200)['rows']:
            iid = refs.insert(
                '',
                'end',
                values=(
                    ('● ' if row['id'] in cited else '') + row['voucher_type'] + row['voucher_no'],
                    row['entry_date'],
                    row['name'],
                    row['debit'],
                    row['credit'],
                    origin(row),
                ),
            )
            lines[iid] = row

    def send(task):
        copy(
            win,
            f'请按 DudLedger 查账 Skill 执行任务。读取 {cli()} {task} read，按 next_offset 翻完，草稿通过 {cli()} {task} submit 的标准输入提交。',
        )

    def create(previous=False):
        if worker.busy('snapshot'):
            raise ValueError('正在生成快照，请稍候')
        params = {}
        revision = agent_tasks.version(app.store)
        if previous:
            item = selected()
            checked = {lines[i]['voucher_ref'] for i in refs.selection()}
            if not checked:
                raise ValueError('请在下表选中已核分录，将按整张凭证排除')
            comment = simpledialog.askstring(
                '只查剩余凭证', '仅发送本次意见，确认排除已选的 ' + str(len(checked)) + ' 张凭证？', parent=win
            )
            if comment is None:
                return
            params = dict(previous=item['id'], reviewed=checked, comment=comment)
        else:
            if scope.current() == 0:
                keys = list(app.detail_selection.checked)
                if not keys:
                    raise ValueError('请先在明细账勾选凭证')
                params['keys'] = keys
                filters = dict(selected_keys=keys)
            else:
                filters = app._detail_query_filters() if scope.current() == 1 else {}
                params['filters'] = filters
            total = app.store.scope_summary(**filters)
            if not messagebox.askokcancel(
                '确认本次只读范围',
                f'{app.group_company} · {app.store.path.name} · {scope.get()}\n{total["vouchers"]} 张凭证，{total["lines"]} 行分录。\n'
                '将保留本地快照，包含摘要、金额和原行。外部 Agent 的文件权限由其环境管理，所读内容可能发送至云端。',
                parent=win,
                default='cancel',
            ):
                return
        path = app.store.path
        params.update(
            title=title.get(), position=position(app), company=app.group_company or path.stem, project=project()
        )

        def snapshot(stop, progress):
            with closing(LedgerStore.connect_existing(path, cancelled=stop)) as store:
                if agent_tasks.version(store) != revision:
                    raise ValueError('授权后账套数据已变更，请重新选择')
                return agent_tasks.create(store, cancelled=stop, progress=progress, **params)

        def ready(meta):
            refresh(meta['task'])
            if agent_tasks.version(app.store) == revision:
                send(meta['task'])

        status.set('正在生成本地快照，关闭本窗口可停止')
        worker.submit('snapshot', snapshot, ready, lambda e: status.set('交接失败 · ' + str(e)), status.set)

    def decide(accept):
        item = selected(accept)
        if not item['draft'] or item['status'] != '待复核':
            raise ValueError('请先刷新并选择待复核草稿')
        if not messagebox.askokcancel(
            '采纳并关联标记为 ● 的凭证' if accept else '拒绝草稿', item['draft']['title'], parent=win
        ):
            return
        issue = agent_tasks.decide(app.store, item['id'], accept)
        if issue:
            win.destroy()
            app.refresh_all()
            app.workbench.edit_issue(issue)
        else:
            refresh(item['id'])

    def locate(event=None):
        selected()
        if refs.selection():
            entry = lines[refs.selection()[0]]['id']
            win.destroy()
            app.open_voucher(entry_id=entry)

    def resume():
        state = selected()['position']
        win.destroy()
        restore(app, state)

    action(tools, '交给 Agent', create, True)
    action(tools, '复制任务', lambda: send(selected()['id']))
    action(tools, '刷新待复核', refresh)
    action(buttons, '恢复筛选', resume)
    action(buttons, '打开凭证', locate)
    action(buttons, '排除已选凭证再交接', lambda: create(True))
    action(buttons, '拒绝', lambda: decide(False))
    action(buttons, '采纳至问题工作台', lambda: decide(True), True)
    refs.bind('<Double-1>', guard(win, locate))
    view.bind('<<TreeviewSelect>>', guard(win, show))
    refresh()
