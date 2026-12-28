"""Isolated ledgers, fake provider pages, and withdrawn desktop integration."""

import io
import json
import tkinter as tk
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from ledger_viewer import agent_query, analysis_ui, investments
from ledger_viewer import agent_tasks as tasks
from ledger_viewer.group_analysis import (
    bilateral,
    party_report,
    preview_balances,
    statement_analysis,
    write_balances,
)
from ledger_viewer.group_project import Project, verify_book
from ledger_viewer.group_ui import Manager, switch
from ledger_viewer.importer import ImportSpec, classify_sheet, discover_sheets
from ledger_viewer.precheck import precheck
from ledger_viewer.store import LedgerStore
from ledger_viewer.ui import Application, BatchImportDialog, ImportDialog
from ledger_viewer.voucher_notes import voucher_key

FIXTURE = Path(__file__).resolve().parents[1] / '模拟账套'
SAMPLE = FIXTURE / '集团往来'
A, B = '海岬商贸', '青屿物流'
DAY = '2025-12-31'


def entries(name):
    return classify_sheet(SAMPLE / f'{name}-序时账.csv', 'CSV')


def closing_data(name):
    return preview_balances(SAMPLE / f'{name}-逐户余额.csv', 'CSV', DAY, 'CNY')


class Workflow(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(TemporaryDirectory()))
        self.stack.enter_context(patch.object(Path, 'home', return_value=self.base))
        self.a, self.b = [
            self.stack.enter_context(closing(LedgerStore(self.base / f'{name}.sqlite'))) for name in (A, B)
        ]
        for store, name in ((self.a, A), (self.b, B)):
            store.import_sheet(entries(name))
        self.p = Project(self.base / 'demo.dudgroup', True)
        self.x, self.y = self.p.company(A, 'ABC'), self.p.company(B)
        self.i, self.j = self.p.bind(self.x, self.a.path), self.p.bind(self.y, self.b.path)
        self.p.save()

    def test_missing_relocation_cycle_and_files(self):
        self.assertEqual(self.p.company('曾用名', 'abc'), self.x)
        self.p.relate(self.x, self.y)
        self.p.relate(self.y, self.x)
        self.p.save()
        self.assertTrue(list(Project(self.p.path).tree())[-1][-1])
        self.assertEqual(len(list(self.p.assignments(SAMPLE))), 4)
        self.a.close()
        moved = self.a.path.rename(self.base / 'moved.sqlite')
        with self.assertRaises(FileNotFoundError):
            verify_book(self.p.books[self.i])
        self.assertFalse(self.a.path.exists())
        with self.assertRaises(ValueError):
            self.p.bind(self.x, self.b.path, self.i)
        self.p.bind(self.x, moved, self.i)
        self.assertEqual(verify_book(self.p.books[self.i])['name'], 'moved')

    def test_actual_only_and_bilateral(self):
        report = party_report(self.a)
        self.assertEqual(report['mode'], '本期发生额')
        self.assertEqual(report['rows'][0]['accounts']['应收账款'], ['186500.00', '0.00'])
        write_balances(self.a, closing_data(A))
        self.assertIsNone(bilateral(self.a, self.b, A, B, DAY, 'CNY')[0]['difference'])
        write_balances(self.b, closing_data(B))
        rows = bilateral(self.a, self.b, A, B, DAY, 'CNY')
        self.assertEqual([r['difference'] for r in rows], ['0.00', '2000.00'])
        self.assertEqual([v[0]['row_no'] for v in rows[1]['evidence']], [2, 3])
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(
                agent_query.main(
                    [
                        str(self.a.path),
                        'bilateral',
                        '--other',
                        str(self.b.path),
                        '--first',
                        A,
                        '--second',
                        B,
                        '--stamp',
                        DAY,
                        '--currency',
                        'CNY',
                    ]
                ),
                0,
            )
            self.assertEqual(json.loads(output.getvalue())['rows'], rows)
        self.assertTrue(party_report(self.a)['rows'][0]['both'])
        self.assertIsNone(bilateral(self.a, self.b, A, B, DAY, 'USD')[1]['difference'])
        with self.assertRaises(ValueError):
            write_balances(self.a, closing_data(A))
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(agent_query.main([str(self.a.path), 'parties']), 0)
            self.assertEqual(json.loads(output.getvalue())['rows'], party_report(self.a)['rows'])
        self.a.delete_source(self.a.sources()[-1]['id'])
        self.assertEqual(party_report(self.a)['mode'], '本期发生额')

    def test_single_account_validation(self):
        path = self.base / 'one.csv'
        path.write_text('客户,方向,余额\n甲,借,22\n小计,借,22\n')
        with self.assertRaises(ValueError):
            preview_balances(path, 'CSV', DAY, 'CNY')
        data = preview_balances(path, 'CSV', DAY, 'CNY', '其他应收款')
        self.assertEqual(data['skipped'], [3])
        path.write_text('客户,方向,余额\n甲,贷,23\n')
        with self.assertRaises(ValueError):
            write_balances(self.a, data)

    def test_split_dates_and_signed(self):
        path = self.base / 'date.csv'
        path.write_text('年,月,日,科目,借正贷负\n2024,2,29,应付账款,-100\n')
        spec = ImportSpec(
            path,
            'CSV',
            1,
            'entry',
            {'fiscal_year': 0, 'period': 1, 'day': 2, 'account_name': 3, 'signed_amount': 4},
        )
        result = precheck(spec)
        self.assertEqual(result.stats.credit_cents, 10000)
        self.assertEqual(result.months, {'2024-02'})
        self.assertIn('-100', result.original[0])
        spec.mapping.pop('fiscal_year')
        with self.assertRaises(ValueError):
            spec.validate()
        from dataclasses import replace

        self.assertTrue(precheck(replace(spec, calendar_year=2025)).blocked)
        self.assertFalse(precheck(replace(spec, calendar_year=2024)).blocked)

    def test_report_columns(self):
        for spec in discover_sheets([p for p in FIXTURE.glob('*.xlsx') if not p.name.startswith('~')])[0]:
            if spec.kind in ('income_statement', 'balance_sheet'):
                self.a.import_sheet(spec)
        docs = statement_analysis(self.a)
        self.assertEqual(len(docs), 2)
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(agent_query.main([str(self.a.path), 'statements']), 0)
            self.assertEqual(json.loads(output.getvalue())['rows'], docs)
        self.assertTrue(any(line.get('change') for doc in docs for line in doc['lines']))

    def task(self):
        key = voucher_key(self.a.entry(3))
        meta = tasks.create(self.a, '复核', keys=[key])
        page = tasks.page(meta['task'], limit=1)
        self.assertEqual(page['next_offset'], 1)
        self.assertEqual(page['debit'], '166500.00')
        self.assertNotIn(str(self.base), json.dumps(page))
        row = page['rows'][0]
        return dict(
            task=meta['task'],
            revision=meta['revision'],
            title='测试问题',
            description='需核对',
            materials='合同',
            evidence=[{k: row[k] for k in ('id', 'voucher_ref', 'debit', 'credit')}],
        )

    def test_task_boundary_and_adoption(self):
        draft = self.task()
        task = draft['task']
        for mutation in [dict(debit='0.01'), dict(id=6), dict(voucher_ref='other')]:
            with self.assertRaises(ValueError):
                tasks.submit(task, dict(draft, evidence=[dict(draft['evidence'][0], **mutation)]))
        tasks.submit(task, draft)
        with self.assertRaises(ValueError):
            tasks.decide(self.b, task, True)
        issue = tasks.decide(self.a, task, True)
        self.assertEqual(
            self.a.db.execute('SELECT COUNT(*) FROM dd_issue_vouchers WHERE issue_id=?', (issue,)).fetchone()[0], 1
        )
        with self.assertRaises(ValueError):
            tasks.decide(self.a, task, True)
        self.assertFalse(tasks.list_tasks(self.b))

    def test_stale_and_next(self):
        meta = tasks.create(self.a, '全部')
        page = tasks.page(meta['task'])
        nxt = tasks.create(self.a, '剩余', previous=meta['task'], reviewed=[page['rows'][0]['voucher_ref']])
        self.assertEqual(nxt['vouchers'], 2)
        draft = self.task()
        tasks.submit(draft['task'], draft)
        self.a.import_sheet(entries(A), replace=True)
        with self.assertRaisesRegex(ValueError, '复核'):
            tasks.decide(self.a, draft['task'], True)
        tasks.decide(self.a, draft['task'], False)
        self.assertEqual(self.a.db.execute('SELECT COUNT(*) FROM dd_issues').fetchone()[0], 0)

    def test_paging_permission_and_diff(self):
        def yuan(provider, values, key, page):
            return dict(
                list=[{'被投资企业名称': str(page), '统一社会信用代码': str(page), '出资比例': 1}],
                total=2,
                pageNo=page,
                hasMore=page == 1,
            )

        result = investments.fetch('元典', [], {}, Event(), lambda _: None, call=yuan)
        self.assertEqual((result['pages'], result['complete']), (2, True))
        self.p.relate(self.x, self.p.company('1', '1'), ratio='1', source='元典')
        self.assertEqual(len(list(investments.changes(self.p, self.x, '元典', result))), 1)

        def bad(*args):
            if args[-1] == 2:
                raise PermissionError()
            return yuan(*args)

        partial = investments.fetch('元典', [], {}, Event(), lambda _: None, call=bad)
        self.assertFalse(partial['complete'])
        self.assertEqual(len(partial['rows']), 1)
        stop = Event()
        stop.set()
        self.assertFalse(investments.fetch('企查查', [], {}, stop, lambda _: None, call=bad)['complete'])
        fake = lambda *args: dict(Data=[dict(Name='甲', FundedRatio='10%')], paging=dict(TotalRecords=1))
        self.assertTrue(investments.fetch('企查查', [], {}, Event(), lambda _: None, call=fake)['complete'])

    def test_cli_snapshot_and_filtered_adoption(self):
        import os
        import subprocess
        import sys

        root = FIXTURE.parent
        meta = tasks.create(self.a, '部分分录', filters=dict(search='销售', account='C:1122', by_voucher=True))
        cmd = [sys.executable, str(root / 'run.py'), '--agent-task', meta['task']]
        env = dict(os.environ, HOME=str(self.base))
        result = json.loads(subprocess.check_output(cmd + ['read', '--limit', '1'], env=env))
        self.assertEqual(
            (result['lines'], result['vouchers'], result['debit'], result['credit']), (2, 2, '186500.00', '0.00')
        )
        draft = dict(
            task=meta['task'],
            revision=meta['revision'],
            title='匹配凭证',
            description='请核对',
            materials='合同',
            evidence=[{k: result['rows'][0][k] for k in ('id', 'voucher_ref', 'debit', 'credit')}],
        )
        response = subprocess.check_output(cmd + ['submit'], input=json.dumps(draft).encode(), env=env)
        self.assertEqual(json.loads(response)['status'], '待复核')
        self.assertTrue(tasks.decide(self.a, meta['task'], True))

    def test_estimate_requires_complete(self):
        from ledger_viewer.group_analysis import roll_forward

        path = self.base / 'prior.csv'
        path.write_text('科目,客户,方向,余额\n应收账款,青屿物流,平,0\n应付账款,青屿物流,平,0\n')
        write_balances(self.a, preview_balances(path, 'CSV', '2025-11-30', 'CNY'))
        write_balances(self.a, closing_data(A))
        with self.assertRaises(ValueError):
            roll_forward(self.a, '2025-11-30', DAY, 'CNY')
        with self.assertRaises(ValueError):
            roll_forward(self.a, '2025-11-30', DAY, 'CNY', complete=True)
        with self.a.db:
            self.a.db.execute("UPDATE entries SET currency='CNY'")
        check = roll_forward(self.a, '2025-11-30', DAY, 'CNY', complete=True)
        self.assertEqual({row['difference'] for row in check['rows']}, {'0.00'})

    def test_stale_alias_and_different_scope(self):
        from ledger_viewer.detail_filters import make_condition

        keys = (make_condition('counterparty', 'one_of', B, '别名'), make_condition('currency', 'empty'))
        self.assertEqual(self.a.scope_summary(conditions=keys)['lines'], 3)
        draft = self.task()
        tasks.submit(draft['task'], draft)
        self.a.save_related_party(B, ['青屿'])
        with self.assertRaisesRegex(ValueError, '复核'):
            tasks.decide(self.a, draft['task'], True)

    def desktop(self):
        original = tk.Toplevel.__init__

        def withdrawn(win, *args, **kwargs):
            original(win, *args, **kwargs)
            win.withdraw()

        self.stack.enter_context(patch.object(tk.Toplevel, '__init__', withdrawn))
        self.stack.enter_context(patch.object(tk.Toplevel, 'deiconify', lambda *_: None))
        self.stack.enter_context(patch('tkinter.messagebox._show', side_effect=AssertionError))
        try:
            root = Application()
        except tk.TclError as exc:
            if 'display' in str(exc):
                self.skipTest(str(exc))
            raise
        self.stack.callback(root.destroy)
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args[1])
        app = next(iter(root.windows))
        self.addCleanup(self.assertEqual, errors, [])
        return root, app, errors

    def test_place_company_keeps_other_shareholders_and_history(self):
        p = self.p
        z, w = p.company('股东二'), p.company('新上级')
        p.relate(self.x, self.y, ratio='75%', source='原始资料')
        old = p.edges[0]
        self.assertTrue(p.place_company(self.y, self.x, '子公司', old))
        subsidiary = p.edges[0]
        self.assertEqual((subsidiary['kind'], subsidiary['ratio']), ('子公司', '75%'))
        self.assertFalse(p.place_company(self.x, self.y, '上层股东'))
        self.assertTrue(p.place_company(z, self.y, '上层股东'))
        self.assertFalse(p.place_company(z, self.y, '上层股东'))
        self.assertTrue(p.place_company(self.y, w, '分公司', subsidiary))
        self.assertEqual(p.data['history'], [old, subsidiary])
        self.assertEqual([(e['parent'], e['kind']) for e in p.edges], [(z, '投资'), (w, '分支')])
        self.assertEqual(p.edges[-1]['ratio'], '')
        p.place_company(w, self.x, '子公司')
        before = p.edges.copy()
        with self.assertRaisesRegex(ValueError, '循环'):
            p.place_company(self.x, self.y, '子公司')
        with self.assertRaisesRegex(ValueError, '另一家'):
            p.place_company(self.x, self.x, '分公司')
        self.assertEqual(p.edges, before)
        p.save()
        project = Project(p.path)
        self.assertEqual(project.books, self.p.books)
        self.assertEqual(project.edges, before)
        self.assertEqual(project.data['history'][0]['ratio'], '75%')

    def group_pointer(self, tools):
        # Withdrawn Treeviews never paint rows. Supply only the hit-test geometry
        # and let real Tk event bindings, selection, dialogs and storage run.
        view = tools.view
        view.winfo_width = lambda: 330
        view.winfo_height = lambda: 300
        tools.hint.winfo_width = lambda: 315
        view.identify_row = lambda y: list(tools.rows)[y // 30] if 0 <= y < len(tools.rows) * 30 else ''
        view.identify_column = lambda x: '#1' if x < 110 else '#2'
        view.identify_region = lambda x, y: 'cell'
        view.identify_element = lambda x, y: 'text'
        view.bbox = lambda item: (0, list(tools.rows).index(item) * 30, 330, 30)

        def send(event, cid, x=50):
            row = next(i for i, data in enumerate(tools.rows.values()) if data[0] == cid)
            view.event_generate(event, x=x, y=row * 30 + 15)

        return send

    def test_group_quick_create_and_drag_both_views(self):
        root, app, errors = self.desktop()
        panel = app.workbench.group
        panel.show()
        path = self.base / '拖动建组.dudgroup'
        tools = panel.tools
        with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)) as save:
            for name in (A, B, '投资集团', '上海分公司'):
                tools.entry.insert(0, name)
                self.assertTrue(tools.entry.bind('<Return>'))
                tools.add()
                self.assertFalse(errors, errors)
                self.assertEqual(tools.entry.get(), '')
            save.assert_called_once()
        a, b, holding, branch = panel.project.companies
        self.assertEqual(Project(path).books, {})
        send = self.group_pointer(tools)

        def drag(source, target, x, role):
            send('<ButtonPress-1>', source)
            send('<B1-Motion>', target, x)
            self.assertIn(role, tools.hint.cget('text'))
            self.assertIn(panel.project.companies[target]['name'], tools.hint.cget('text'))
            self.assertEqual(tools.drag.band.winfo_manager(), 'place')
            send('<ButtonRelease-1>', target, x)
            self.assertFalse(tools.drag.band.winfo_manager())
            self.assertFalse(errors, errors)

        drag(holding, a, 45, '上层股东')
        drag(b, a, 160, '子公司')
        self.assertIsNone(app.grab_current())
        manager = Manager(panel)
        tools = manager.tools
        send = self.group_pointer(tools)
        drag(branch, b, 285, '分公司')
        data = Project(path)
        self.assertEqual([(e['parent'], e['child'], e['kind']) for e in data.edges],
                         [(holding, a, '投资'), (a, b, '子公司'), (b, branch, '分支')])
        self.assertFalse(data.books)
        drag(branch, a, 160, '子公司')
        tools.undo_button.invoke()
        self.assertEqual(Project(path).edges, data.edges)
        self.assertTrue(tools.undo_button.instate(['disabled']))
        send('<ButtonPress-1>', b)
        send('<B1-Motion>', holding)
        tools.drag.cancel()
        send('<ButtonRelease-1>', holding)
        send('<ButtonPress-1>', b)
        send('<B1-Motion>', holding)
        tools.view.event_generate('<ButtonRelease-1>', x=30, y=260)
        self.assertEqual(Project(path).edges, data.edges)
        send('<ButtonPress-1>', b, 140)
        send('<ButtonRelease-1>', b, 140)
        self.assertIs(app.grab_current(), manager.win)
        self.assertEqual(manager.selected(), b)
        send('<ButtonPress-1>', b)
        send('<ButtonRelease-1>', b)
        prompt = app.grab_current()
        self.assertEqual(prompt.title(), '公司账套')
        from tkinter import ttk
        next(w for frame in prompt.winfo_children() for w in frame.winfo_children()
             if isinstance(w, ttk.Button) and w.cget('text') == '暂不导账').invoke()
        self.assertIs(app.grab_current(), manager.win)
        self.assertFalse(Project(path).books)
        self.assertFalse(app.store)

    def test_drag_bound_company_and_click_to_switch(self):
        root, app, errors = self.desktop()
        panel = app.workbench.group
        panel.show(self.p)
        send = self.group_pointer(panel.tools)
        send('<ButtonPress-1>', self.y)
        send('<B1-Motion>', self.x, 150)
        send('<ButtonRelease-1>', self.x, 150)
        self.assertIsNone(app.store)
        self.assertEqual(len(Project(self.p.path).books), 2)
        for cid, store in [(self.x, self.a), (self.y, self.b)]:
            send('<ButtonPress-1>', cid)
            send('<ButtonRelease-1>', cid)
            self.assertFalse(errors, errors)
            self.assertEqual(app.store.path, store.path.resolve())
        manager = Manager(panel)
        send = self.group_pointer(manager.tools)
        send('<ButtonPress-1>', self.x)
        send('<ButtonRelease-1>', self.x)
        self.assertFalse(manager.win.winfo_exists())
        self.assertEqual(app.store.path, self.a.path.resolve())

    def test_drag_conflict_rolls_back(self):
        root, app, errors = self.desktop()
        panel = app.workbench.group
        panel.show(self.p)
        tools = panel.tools
        tools.move(self.y, self.x, '子公司', {})
        other = Project(self.p.path)
        other.company('其他窗口新建')
        other.save()
        with self.assertRaisesRegex(ValueError, '别处更新'):
            tools.move(self.y, self.x, '分公司', self.p.edges[0])
        self.assertEqual(self.p.edges, other.edges)
        self.assertFalse(self.p.data['history'])
        with self.assertRaisesRegex(ValueError, '别处更新'):
            tools.undo()
        self.assertEqual(self.p.edges, other.edges)
        self.assertFalse(self.p.data['history'])

    def test_manual_group_from_toolbar(self):
        from tkinter import ttk
        from ledger_viewer.group_ui import company_rows

        root, app, errors = self.desktop()
        panel = app.workbench.group
        path = self.base / '手工.dudgroup'

        def widgets(owner, kind):
            for child in owner.winfo_children():
                if isinstance(child, kind):
                    yield child
                yield from widgets(child, kind)

        def click(owner, text):
            next(b for b in widgets(owner, ttk.Button) if b.cget('text') == text).invoke()
            root.update_idletasks()
            self.assertFalse(errors, errors)

        with patch('http.client.HTTPSConnection', side_effect=AssertionError) as network:
            click(app, '集团')
            self.assertEqual(app.workbench.mode, 'group')
            click(panel, '新建集团')
            win = app.grab_current()
            self.assertEqual(win.state(), 'withdrawn')
            next(widgets(win, ttk.Entry)).insert(0, A)
            next(widgets(win, tk.Text)).insert('1.0', '公司名称\t信用代码\n' + B + '\txyz\n')
            with patch('tkinter.filedialog.asksaveasfilename', return_value=''):
                click(win, '创建集团')
            self.assertIsNone(panel.project)
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)):
                click(win, '创建集团')
            p = Project(path)
            self.assertEqual(len(p.companies), 2)
            edge, = p.edges
            self.assertEqual(p.companies[edge['parent']]['name'], A)
            self.assertEqual(p.companies[edge['child']]['code'], 'XYZ')
            self.assertEqual(len(panel.nodes), 2)
            click(panel, '管理架构')
            manager = app.grab_current()
            self.assertFalse(any('元典' in b.cget('text') or '企查查' in b.cget('text')
                                 for b in widgets(manager, ttk.Button)))
            click(manager, '粘贴名单')
            form = app.grab_current()
            next(widgets(form, tk.Text)).insert('1.0', '三号公司')
            click(form, '添加名单')
            self.assertEqual(len(Project(path).companies), 3)
            self.assertEqual(len(Project(path).edges), 1)
            view = next(widgets(manager, ttk.Treeview))
            view.selection_set(view.get_children()[1])
            click(manager, '设置关系')
            relation = app.grab_current()
            next(f for f in widgets(relation, ttk.Entry) if not isinstance(f, ttk.Combobox)).insert(0, '75%')
            click(relation, '保存关系')
            p = Project(path)
            self.assertEqual(p.edges[0]['ratio'], '75%')
            self.assertEqual(len(p.data['history']), 1)
            manager.destroy()
            click(panel, '新建集团')
            win = app.grab_current()
            next(widgets(win, tk.Text)).insert('1.0', A + '\n' + B)
            other = self.base / '并列.dudgroup'
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(other)):
                click(win, '创建集团')
            self.assertEqual(len(Project(other).companies), 2)
            self.assertFalse(Project(other).edges)
            first = panel.view.get_children()[0]
            panel.view.selection_set(first)
            panel.activate()
            with patch('tkinter.filedialog.askopenfilename', return_value=str(self.a.path)):
                click(app.grab_current(), '关联已有账套')
            self.assertEqual(len(Project(other).books), 1)
            panel.activate(cid=panel.nodes[panel.view.get_children()[0]])
            self.assertEqual(app.store.path, self.a.path.resolve())
            network.assert_not_called()
        for data in ('甲\n甲', '甲\ta\n乙\tA', '甲\t1\t2', '\tABC'):
            with self.assertRaises(ValueError):
                company_rows(data)

    def test_voucher_copy_navigation_and_source_from_detail(self):
        from tkinter import ttk

        root, app, errors = self.desktop()
        app._use_book(self.a.path)
        app.select_page('entries')
        app._page_changed()
        root.update_idletasks()
        app.detail_view.selection_set('3')
        app.detail_view.focus('3')
        app.open_voucher()
        dialog, = app.voucher_windows
        self.assertEqual(dialog.state(), 'withdrawn')
        self.assertFalse(hasattr(dialog.cell_tools, 'panel'))

        def field(text):
            return next(c for c in dialog.winfo_children()[0].winfo_children()
                        if isinstance(c, ttk.Label) and c.cget('text') == text)

        def menu():
            more = next(c for c in dialog.winfo_children()[0].winfo_children() if isinstance(c, ttk.Menubutton))
            return more.nametowidget(more.cget('menu'))

        with patch.object(dialog, 'clipboard_clear'), patch.object(dialog, 'clipboard_append') as copied:
            field('记016').event_generate('<Button-1>', x=1, y=1)
            copied.assert_called_with('016')
            field('凭证日期：2025-12-05').event_generate('<Button-1>', x=1, y=1)
            copied.assert_called_with('2025-12-05')
            menu().invoke('复制凭证摘要和出处')
            self.assertIn('第 4 行', copied.call_args.args[0])
            self.assertIn('第 5 行', copied.call_args.args[0])
            menu().invoke('查看凭证来源…')
            source = next(c for c in dialog.winfo_children() if isinstance(c, tk.Toplevel))
            text = next(c for c in source.winfo_children() if isinstance(c, tk.Text))
            self.assertIn('第 4–5 行', text.get('1.0', 'end'))
            source.destroy()
            dialog.navigate_voucher('next')
            menu().invoke('复制日期')
            copied.assert_called_with('2025-12-15')
            menu().invoke('复制凭证号')
            copied.assert_called_with('017')
        self.assertTrue(dialog.request_close())
        self.assertFalse(errors, errors)

    def test_switch_and_panels(self):
        root, app, errors = self.desktop()
        panel = app.workbench.group
        panel.show(self.p)
        root.update_idletasks()
        self.assertEqual(len(panel.nodes), 2)
        panel.activate(cid=self.x)
        app.detail_search = '销售'
        app.search.set('销售')
        app.refresh_details()
        app.detail_selection.checked.add(voucher_key(app.store.entry(3)))
        with patch.object(app.workbench, 'flush', return_value=False):
            self.assertIsNone(switch(app, self.p.books[self.j], B))
        self.assertEqual(app.store.path, self.a.path.resolve())
        app.import_busy = True
        with self.assertRaises(ValueError):
            switch(app, self.p.books[self.j], B)
        app.import_busy = False
        app.open_voucher(entry_id=3)
        panel.activate(cid=self.y)
        self.assertFalse(app.voucher_windows)
        self.assertEqual(app.store.entry(3)['debit_cents'], 2580000)
        self.assertFalse(app.detail_selection.checked)
        self.assertEqual(app.detail_search, '')
        panel.go_back()
        self.assertEqual(next(iter(app.voucher_windows)).voucher_entry_id, 3)
        self.assertEqual(app.detail_search, '销售')
        self.assertEqual(app.store.entry(3)['debit_cents'], 16650000)
        self.assertTrue(app.detail_selection.checked)
        manager = Manager(panel)
        manager.graph()
        manager.win.destroy()
        self.task()
        for item in discover_sheets([p for p in FIXTURE.glob('*.xlsx') if not p.name.startswith('~')])[0]:
            if item.kind in ('balance_sheet', 'income_statement'):
                app.store.import_sheet(item)
        app.refresh_all()
        for func in (analysis_ui.parties, analysis_ui.tasks, analysis_ui.statements):
            func(app)
            root.update_idletasks()
            for child in app.winfo_children():
                if isinstance(child, tk.Toplevel):
                    child.destroy()
        analysis_ui.import_aux(app, SAMPLE / f'{A}-逐户余额.csv').destroy()
        other = panel.activate(cid=self.y, separate=True)
        self.assertIsNot(other, app)
        self.assertIs(panel.activate(cid=self.y), other)
        self.assertEqual(app.store.path, self.a.path.resolve())
        other._close()
        ImportDialog(app, entries(A).path, spec=entries(A)).destroy()
        BatchImportDialog(app, [entries(A).path]).destroy()
        root.update_idletasks()
        self.assertFalse(errors, errors)

    def test_desktop_company_import_and_relay(self):
        import _tkinter
        import time
        from tkinter import ttk

        root, app, errors = self.desktop()
        root.preferences.update(book_location_mode='fixed', book_folder=str(self.base / 'new'))
        p = Project(self.base / 'import.dudgroup', True)
        cid = p.company(A)
        p.save()
        panel = app.workbench.group
        panel.show(p)

        def pump(predicate):
            end = time.monotonic() + 5
            while not predicate() and not errors and time.monotonic() < end:
                for _ in range(100):
                    if not root.tk.dooneevent(_tkinter.ALL_EVENTS | _tkinter.DONT_WAIT):
                        break
                time.sleep(0.005)
            self.assertEqual(errors, [])
            self.assertTrue(predicate())

        def controls(widget, kind):
            for child in widget.winfo_children():
                if isinstance(child, kind):
                    yield child
                yield from controls(child, kind)

        def click(win, text):
            next(b for b in controls(win, ttk.Button) if b.cget('text') == text).invoke()

        def review(dialog):
            if isinstance(dialog, BatchImportDialog):
                pump(lambda: bool(dialog.reviews) and not dialog.ai_running)
                self.assertTrue(dialog.local_mode)
                self.assertIn('原表片段', dialog.detail.get('1.0', 'end'))
                dialog.import_button.invoke()
                pump(lambda: not dialog.winfo_exists())
            else:
                next(controls(dialog, ttk.Entry)).insert(0, DAY)
                click(dialog, '本机整表预检')
                click(dialog, '确认写入')
                self.assertFalse(dialog.winfo_exists())

        with (
            patch.object(app, 'wait_window', side_effect=review),
            patch('ledger_viewer.ui.deepseek_get_api_key', return_value=''),
        ):
            send = self.group_pointer(panel.tools)
            send('<ButtonPress-1>', cid)
            send('<ButtonRelease-1>', cid)
            with patch('tkinter.filedialog.askopenfilenames', return_value=[entries(A).path, SAMPLE / f'{A}-逐户余额.csv']):
                click(app.grab_current(), '导账')
            self.assertFalse(errors, errors)
        self.assertEqual(len(Project(p.path).books), 1)
        self.assertEqual(len(app.store.sources()), 2)
        self.assertTrue(p.data.get('templates'))
        saved = app.store.path
        app.close_book()
        panel.show()
        send('<ButtonPress-1>', cid)
        send('<ButtonRelease-1>', cid)
        self.assertEqual(app.store.path, saved.resolve())
        self.assertEqual(len(app.store.sources()), 2)
        with (
            patch('tkinter.messagebox.askokcancel', return_value=True),
            patch('ledger_viewer.analysis_ui.copy') as copied,
        ):
            analysis_ui.parties(app)
            dialog = app.grab_current()
            grid = next(controls(dialog, ttk.Treeview))
            grid.selection_set(grid.get_children()[0])
            click(dialog, '查关联明细')
            self.assertEqual(app.detail_total, 3)
            app.detail_selection.checked.add(voucher_key(app.store.entry(3)))
            analysis_ui.tasks(app)
            dialog = app.grab_current()
            click(dialog, '交给 Agent')
            pump(lambda: copied.called)
            item = tasks.list_tasks(app.store)[0]
            task = item['id']
            self.assertNotIn(str(app.store.path), copied.call_args.args[1])
            line = tasks.page(task)['rows'][0]
            draft = dict(
                task=task,
                revision=item['meta']['revision'],
                title='应收复核',
                description='待核',
                materials='合同',
                evidence=[{k: line[k] for k in ('id', 'voucher_ref', 'debit', 'credit')}],
            )
            tasks.submit(task, draft)
            click(dialog, '刷新待复核')
            click(dialog, '采纳至问题工作台')
            self.assertEqual(app.store.db.execute('SELECT title FROM dd_issues').fetchone()[0], '应收复核')
            self.assertEqual(app.store.db.execute('SELECT count(*) FROM dd_issue_vouchers').fetchone()[0], 1)
            self.assertEqual(tasks.list_tasks(app.store)[0]['status'], '已采纳')

    def test_yuan_verified_tls_and_name_only_investees(self):
        import ssl

        data = {
            'pageNo': 1,
            'pageSize': 30,
            'total': 2,
            'hasMore': False,
            'list': [
                {'被投资企业名称': '乙公司', '出资比例': 0.49},
                {'被投资企业名称': '丙公司', '出资比例': 0.0},
            ],
        }
        with patch('http.client.HTTPSConnection') as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({'code': 200, 'data': data}).encode()
            result = investments.fetch('元典', ['demo'], {'tyshxydm': 'ABC'}, Event(), lambda _: None)
            context = connect.call_args.kwargs['context']
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
            self.assertIn('tyshxydm=ABC', connect.return_value.request.call_args.args[1])
        self.assertTrue(result['complete'])
        rows = list(investments.changes(self.p, self.x, '元典', result))
        self.assertEqual([row['ratio'] for row in rows], ['0.49', '0.0'])
        for row in rows:
            self.assertFalse(row['code'] or row['external'])
            child = self.p.company(row['name'], included=False)
            self.p.relate(self.x, child, source='元典', original=row['name'], ratio=row['ratio'])
        self.p.save()
        self.assertEqual(list(investments.changes(Project(self.p.path), self.x, '元典', result)), [])

    def test_provider_protocol_and_denial(self):
        from unittest.mock import MagicMock

        connection = MagicMock()
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(
            {'Status': '200', 'Result': {'Data': []}, 'Paging': {'TotalRecords': 0}}
        ).encode()
        with patch('http.client.HTTPSConnection', return_value=connection):
            result = investments.fetch('企查查', ['key-demo', 'secret-demo'], 'ABC', Event(), lambda _: None)
            self.assertTrue(result['complete'])
            request = connection.request.call_args
            self.assertIn('searchKey=ABC', request.args[1])
            self.assertNotIn('secret-demo', str(request))
            self.assertEqual(len(request.kwargs['headers']['Token']), 32)
            response.status = 403
            result = investments.fetch('元典', ['private-key'], {'id': 'company'}, Event(), lambda _: None)
            self.assertFalse(result['complete'])
            self.assertNotIn('private-key', str(result))
            self.assertIn('id=company', connection.request.call_args.args[1])
            self.assertNotIn('private-key', connection.request.call_args.args[1])

    def test_original_four_sources_do_not_invent_party_balances(self):
        demo = self.stack.enter_context(closing(LedgerStore(self.base / 'old.sqlite')))
        for spec in discover_sheets([p for p in FIXTURE.glob('*.xlsx') if not p.name.startswith('~')])[0]:
            demo.import_sheet(spec)
        report = party_report(demo)
        self.assertEqual(report['mode'], '本期发生额')
        self.assertEqual(report['rows'], [])
        self.assertEqual(report['scopes'], [])
        self.assertTrue(report['missing']['lines'])

    def test_ratios_and_sources(self):
        from ledger_viewer.group_analysis import percent

        self.assertEqual(percent(10, 0), '基数为零')
        self.assertEqual(percent(10, -1, True), '负基数')
        self.assertEqual(percent(None, 1), '缺少金额')
        sheet = self.base / 'profit.csv'
        sheet.write_text('项目,本期金额,上期金额\n营业收入,100,0\n营业成本,40,1\n净利润,20,0\n')
        spec = ImportSpec(
            sheet, 'CSV', 1, 'income_statement', {'left_item': 0, 'left_amount_1': 1, 'left_amount_2': 2}
        )
        self.a.import_sheet(spec)
        doc = statement_analysis(self.a)[0]
        self.assertEqual(doc['metrics']['本期金额'], {'毛利率': '60.00%', '净利率': '20.00%'})
        self.assertEqual(doc['metrics']['上期金额']['净利率'], '基数为零')
        self.assertEqual(doc['lines'][0]['cells'], ['B2', 'C2'])

    def test_task_cancellation_and_rejection(self):
        stop = Event()
        stop.set()
        with self.assertRaises(ValueError):
            tasks.create(self.a, '中止', cancelled=stop)
        self.assertFalse(tasks.list_tasks(self.a))
        draft = self.task()
        tasks.submit(draft['task'], draft)
        tasks.decide(self.a, draft['task'], False)
        with self.assertRaises(ValueError):
            tasks.submit(draft['task'], draft)
        self.assertEqual(self.a.db.execute('SELECT COUNT(*) FROM dd_issues').fetchone()[0], 0)

    def test_project_conflict_and_assignment_ambiguity(self):
        other = Project(self.p.path)
        self.p.company('海岬')
        self.p.save()
        self.assertFalse(dict(self.p.assignments(SAMPLE))[entries(A).path])
        with self.assertRaisesRegex(ValueError, '别处更新'):
            other.save()
        self.assertEqual(len(Project(self.p.path).companies), 3)

    def test_unavailable_target_and_duplicate_confirmation(self):
        root, app, errors = self.desktop()
        panel = app.workbench.group
        panel.show(self.p)
        panel.activate(cid=self.x)
        before = app.store
        self.b.close()
        self.b.path.rename(self.base / 'moved.sqlite')
        with self.assertRaises(FileNotFoundError):
            panel.activate(cid=self.y)
        self.assertIs(before, app.store)
        self.assertFalse(self.b.path.exists())
        dialog = BatchImportDialog(app, [entries(A).path])
        old_revision = before.setting('data_revision')
        with (
            patch('tkinter.messagebox.askyesno', return_value=False) as choice,
            patch('tkinter.messagebox.showinfo'),
        ):
            dialog._import_prechecked([(entries(A), precheck(entries(A)))])
        self.assertEqual(choice.call_args.kwargs['default'], 'no')
        self.assertEqual(before.setting('data_revision'), old_revision)
        self.assertEqual(before.scope_summary()['lines'], 6)

    def test_auxiliary_rejects_ambiguous_dimensions_currency_dates(self):
        source = self.base / 'invalid.csv'
        for more, value in [('部门', '业务部'), ('币种', 'USD'), ('截止日', '2024-12-31')]:
            source.write_text(f'客户,期末方向,余额,{more}\n乙,借,1,{value}\n')
            with self.assertRaises(ValueError):
                preview_balances(source, 'CSV', DAY, 'CNY', '应收账款')
        with self.assertRaises(ValueError):
            preview_balances(source, 'CSV', DAY, 'CNY', '应收账款', header=0)
