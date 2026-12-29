"""Exercise the desktop statement workflow with withdrawn Tk windows and an isolated book."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import tkinter as tk
import unittest
from unittest.mock import patch

from ledger_viewer import issue_store
from ledger_viewer.importer import discover_sheets, rows
from ledger_viewer.statements import statement_period, row_style
from ledger_viewer.ui import Application
from ledger_viewer.voucher_notes import mark_for_entry


class StatementDataTest(unittest.TestCase):
    def test_period_and_totals(self):
        self.assertEqual(statement_period('2025 年 1—12 月').start, ('2025', '1'))
        self.assertEqual(statement_period('2025年03月31日').key, '2025-03')
        self.assertEqual(statement_period('2025年度').end, ('2025', '12'))
        self.assertEqual(statement_period('2025年1月1日至2025年12月31日').start, ('2025', '1'))
        for text in ('会企01表', '2025年13月', '2025-02-29', '2025年12月 2024年12月'):
            self.assertFalse(statement_period(text).start)
        self.assertEqual(row_style('负债和所有者权益（或股东权益）合计', 'balance_sheet'), 'total')
        self.assertEqual(row_style('四、净利润（净亏损以负号填列）', 'income_statement'), 'total')


class StatementDesktopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        cls.base = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch('ledger_viewer.ui.Path.home', return_value=cls.base))
        original = tk.Toplevel.__init__

        def withdrawn(window, *args, **kwargs):
            original(window, *args, **kwargs)
            window.withdraw()

        stack.enter_context(patch.object(tk.Toplevel, '__init__', withdrawn))
        stack.enter_context(patch.object(tk.Toplevel, 'deiconify', lambda _: None))
        stack.enter_context(patch('tkinter.messagebox.showerror', side_effect=AssertionError))
        try:
            cls.root = Application()
        except tk.TclError as exc:
            if 'display' in str(exc):
                raise unittest.SkipTest(str(exc))
            raise
        stack.callback(cls.root.destroy)
        cls.errors = []
        cls.root.report_callback_exception = lambda *args: cls.errors.append(args[1])
        cls.app = next(iter(cls.root.windows))
        cls.app.shell.pack_forget()
        cls.book = cls.base / 'demo.sqlite'
        cls.app._use_book(cls.book)
        paths = (Path(__file__).resolve().parents[1] / '模拟账套').glob('*.xlsx')
        for spec in discover_sheets([p for p in paths if not p.name.startswith('~')])[0]:
            cls.app.store.import_sheet(spec)
        cls.app.close_book()

    def setUp(self):
        self.root.preferences.pop('statements', None)
        self.app._use_book(self.book)
        self.app.select_page('entries')
        self.app._page_changed()
        self.host = self.app.workbench
        self.panel = self.host.statement
        self.paper = self.panel.paper
        self.resize(1160, 690)
        self.app.statement_toggle.invoke()
        self.layout()

    def tearDown(self):
        self.app.close_book()
        self.root.update_idletasks()
        if self.errors:
            raise self.errors.pop()

    def resize(self, w, h):
        # Use Tk's geometry managers inside an unmapped top-level. No screen capture or display.
        self.app.shell.place(x=0, y=0, width=w, height=h)
        self.app.winfo_width = lambda: w
        self.app.winfo_height = lambda: h
        self.app._resize_workspace()
        self.layout()

    def layout(self):
        self.root.update_idletasks()
        self.root.after(30, self.root.quit)
        self.root.mainloop()
        self.root.update_idletasks()
        with patch.object(self.app.detail_view, 'winfo_ismapped', return_value=True):
            self.app.table_fit.fit()
        self.assertEqual(self.app.state(), 'withdrawn')
        self.assertEqual(self.root.state(), 'withdrawn')
        if self.errors:
            raise self.errors.pop()

    def test_mixed_wheel_bursts_on_imported_tables(self):
        for view in (self.app.summary_view, self.app.detail_view, self.app.report_views['balance_sheet']):
            self.assertTrue(view.get_children())
            delta = -1 if view.wheel_scroll.aqua else -120
            with patch.object(view, 'xview_scroll') as horizontal, patch.object(view, 'yview_scroll') as vertical:
                # Realize the event targets without ever mapping a window.
                view.winfo_id()
                view.cell_tools.borders[0].winfo_id()
                for _ in range(30):
                    view.event_generate('<Shift-MouseWheel>', delta=delta)
                    view.event_generate('<MouseWheel>', delta=delta)
                view.cell_tools.borders[0].event_generate('<Shift-MouseWheel>', delta=-delta)
                self.layout()
                horizontal.assert_called_once_with(29, 'units')
                vertical.assert_called_once_with(30, 'units')
        self.paper.winfo_id()
        self.paper.event_generate('<Shift-MouseWheel>', delta=delta)
        self.assertIsNone(self.paper.wheel_scroll.job)

    def test_current_report_analysis_and_wheel_burst(self):
        from tkinter import ttk
        from ledger_viewer.group_analysis import statement_analysis

        panel, paper = self.panel, self.paper
        self.assertFalse(any(c.cget('text') == '分析' for c in self.app.statement_toggle.master.winfo_children()
                             if isinstance(c, ttk.Button)))
        paper.yview_moveto(0)
        delta = -1 if paper.wheel_scroll.aqua else -12
        with patch.object(paper, 'yview_scroll', wraps=paper.yview_scroll) as scroll:
            for _ in range(30):
                paper.wheel(SimpleNamespace(delta=delta))
            self.layout()
            scroll.assert_called_once_with(270 if paper.wheel_scroll.aqua else 180, 'units')
            self.assertGreater(paper.yview()[0], 0)
            self.assertEqual(paper.pinned[0], paper.canvasy(0))
        view = self.app.detail_view
        with patch.object(view, 'yview_scroll', wraps=view.yview_scroll) as scroll:
            with patch.object(self.root, 'scroll_mode', 'gentle'):
                for _ in range(25):
                    view.wheel_scroll.tree_wheel(SimpleNamespace(delta=-1, state=0))
                self.layout()
            scroll.assert_called_once_with(25, 'units')

        for kind, metric in [('balance_sheet', '资产负债率'), ('income_statement', '毛利率')]:
            panel.kinds[kind].invoke()
            self.layout()
            with patch('ledger_viewer.analysis_ui.statement_analysis', wraps=statement_analysis) as analyze:
                panel.analyze.invoke()
                analyze.assert_called_once_with(self.app.store, panel.source_id)
            win = self.app.grab_current()
            self.assertIn('仅供参考', win.title())
            self.assertIn(self.app.report_labels[kind], win.title())
            labels = [c.cget('text') for child in win.winfo_children()
                      for c in child.winfo_children() if isinstance(c, ttk.Label)]
            expected = '29.42%' if kind == 'balance_sheet' else '38.00%'
            self.assertTrue(any(metric in label and expected in label for label in labels), labels)
            win.destroy()
        paper.wheel_scroll.add(100)
        panel.kinds['balance_sheet'].invoke()
        self.assertIsNone(paper.wheel_scroll.job)
        self.layout()
        panel.source.invoke()
        self.layout()
        toolbar = self.app.report_combos['balance_sheet'].master
        analyze = next(c for c in toolbar.winfo_children() if isinstance(c, ttk.Button) and c.cget('text') == '分析')
        analyze.invoke()
        win = self.app.grab_current()
        self.assertIn('资产负债表', win.title())
        win.destroy()

    def test_reading_layout_and_restore(self):
        panel, paper = self.panel, self.paper
        self.assertEqual(panel.doc.company, '虚拟商贸有限公司（演示数据）')
        self.assertEqual(panel.doc.unit, '单位：元')
        self.assertEqual(panel.doc.sections['left'][1].amounts, ('3,609,396.00', '0.00'))
        self.assertEqual(panel.doc.sections['left'][0].amounts, ('', ''))
        self.assertEqual(len(paper.boxes), 78)
        self.assertEqual(len(paper.headings), 2)
        self.assertGreater(self.app.detail_view.winfo_height(), 350)
        panel.jump(1)
        before = paper.yview()[0]
        self.assertGreater(before, .3)
        panel.zoom()
        self.layout()
        self.assertEqual(len(paper.headings), 1)
        left, right = [box for key, box in paper.boxes.items() if key[2] == 46]
        self.assertEqual(left[1], right[1])
        self.assertLess(left[2], right[0])
        panel.zoom()
        self.layout()
        self.assertAlmostEqual(paper.yview()[0], before, places=2)
        self.resize(820, 580)
        self.assertLessEqual(panel.top.winfo_reqwidth(), panel.winfo_width())
        self.assertTrue(panel.column_button.winfo_manager())
        self.assertGreater(self.app.detail_view.winfo_width(), 400)
        panel.choose('income_statement')
        self.layout()
        self.assertEqual(len(paper.boxes), 45)
        for name in ('本期金额', '本年金额', '上期金额'):
            self.assertIn(name, panel.column_button.cget('text'))
            panel.cycle()
            self.layout()
        panel.choose('income_statement', '2024-12')
        self.assertIsNone(panel.doc)
        self.assertFalse(paper.find_all())
        self.assertIn('2024-12', panel.missing.cget('text'))

    def test_voucher_lock_notes_and_other_tools(self):
        a, p = self.app, self.panel
        entry = next(r for r in a.detail_row_records.values() if r['code'] == '1002')
        row = str(entry['id'])
        a.detail_view.selection_set(row)
        a._follow_detail()
        self.assertFalse(a.voucher_windows)
        self.assertEqual(p.focus_item[-1], '货币资金')
        self.assertIn('期末余额  B6', p.description())
        self.assertIn('Double', str(a.detail_view.bind()))
        a.open_voucher(SimpleNamespace(keysym='Return'))
        win, = a.voucher_windows
        self.assertIs(p.active, win)
        self.assertEqual(win.state(), 'withdrawn')
        self.assertEqual(win.voucher_entry_id, entry['id'])
        p.lock()
        win.note_editor.insert('1.0', '核对原始单据')
        win.note_draft.changed()
        self.root.update_idletasks()
        old = win.geometry()
        win.navigate_voucher('next')
        self.assertNotEqual(win.voucher_entry_id, entry['id'])
        self.assertEqual(win.geometry(), old)
        self.assertEqual(mark_for_entry(a.store, entry['id'])['note'], '核对原始单据')
        self.assertEqual(p.focus_item[-1], '货币资金')
        p.lock()
        p.choose('income_statement')
        self.assertEqual(win.geometry(), old)
        self.assertTrue(win.request_close())
        self.assertEqual(a.detail_view.selection(), (row,))
        self.host.show_calculator()
        a.detail_tools.calculation.add(1, '320.00', 'test')
        self.host.show_statement()
        self.host.show_calculator()
        self.assertEqual(a.detail_tools.calculation.total, 320)
        self.host.show()
        issue = issue_store.create_issue(a.store, '核对')
        self.host.edit_issue(issue)
        self.host.notes.insert('1.0', '保留草稿')
        self.host.draft.changed()
        self.host.show_statement()
        self.assertEqual(issue_store.get_issue(a.store, issue)['notes'], '保留草稿')
        self.host.toggle()
        self.assertEqual(self.host.issue_id, issue)
        self.assertEqual(self.host.notes.get('1.0', 'end-1c'), '保留草稿')

    def test_drilldown_preserves_origin_and_amounts(self):
        a, p = self.app, self.panel
        a.change_detail_page(1)
        self.assertEqual(a.detail_offset, 500)
        a.search.set('未提交的搜索')
        view = a.detail_view
        row = view.get_children()[8]
        view.selection_set(row)
        view.focus(row)
        view.yview_moveto(.3)
        view.xview_moveto(.2)
        before = view.xview()[0], view.yview()[0]
        a.detail_selection.checked.add(a.detail_voucher_keys[row])
        p.follow(['C:1002'])
        identity = p.focus_item
        with patch('ledger_viewer.ui.ReportAccountsDialog') as picker:
            p.drill(identity)
            picker.assert_called_once()
            self.assertEqual(set(picker.call_args.args[3]), {'C:1002', 'C:1012'})
            picker.call_args.args[4](['C:1002'])
        self.assertEqual(a.account, 'C:1002')
        self.assertEqual(a._period_bounds(), (('2025', '12'), ('2025', '12')))
        self.assertEqual(p.focus_item, identity)
        self.assertTrue(all(r['period'] == '12' for r in a.detail_row_records.values()))
        self.assertEqual(p.doc.sections['left'][1].amounts[0], '3,609,396.00')
        a._toggle_link_period()
        self.assertEqual(a.detail_total, 330)
        p.choose('income_statement')
        a.return_to_source()
        self.layout()
        self.assertEqual(p.kind, 'balance_sheet')
        self.assertEqual(view.selection(), (row,))
        self.assertEqual(a.detail_offset, 500)
        self.assertAlmostEqual(view.xview()[0], before[0], places=2)
        self.assertAlmostEqual(view.yview()[0], before[1], places=2)
        self.assertEqual(a.search.get(), '未提交的搜索')
        self.assertEqual(a.detail_selection.checked, {a.detail_voucher_keys[row]})

    def test_large_negative_and_original_source(self):
        p, paper = self.panel, self.paper
        self.resize(820, 580)
        p.doc.company = '示例跨境贸易与物流集团有限公司' * 3
        line = p.doc.sections['right'][0]
        number = '-12,345,678,901,234,567.89'
        title = '长期负债其他项目明细说明' * 3
        p.doc.sections['right'][0] = replace(line, amounts=(number, ''), identity=(*line.identity[:-1], title))
        p.schedule()
        self.layout()
        texts = {paper.itemcget(t, 'text'): paper.bbox(t) for t in paper.find_all() if paper.type(t) == 'text'}
        self.assertGreaterEqual(texts[number][0], 0)
        self.assertLessEqual(texts[number][2], paper.winfo_width())
        self.assertGreater(texts[title][3] - texts[title][1], 30)
        p.follow(['C:2202'])
        self.assertEqual(p.focus_item[3], 'right')
        self.assertIn('D10', p.description())
        p.show_source()
        self.assertEqual(self.app.current_page(), 'reports')
        self.assertEqual(self.app.report_views[p.kind].selection(), ('10',))

    def test_full_drilldown_and_filtered_return(self):
        a, p = self.app, self.panel
        a.search.set('借款')
        a.submit_detail_search()
        a.detail_view.selection_set(a.detail_view.get_children()[0])
        a.open_voucher()
        window, = a.voucher_windows
        p.zoom()
        self.layout()
        self.assertIs(p.active, window)
        item = p.doc.match('C:2202')
        p.drill(item)
        self.layout()
        self.assertFalse(p.full)
        self.assertTrue(window.suspended)
        self.assertEqual(a.account, 'C:2202')
        self.assertEqual(a.detail_search, '')
        a.return_to_source()
        self.layout()
        self.assertEqual(a.detail_search, '借款')
        self.assertTrue(p.full)
        self.assertFalse(window.suspended)
        self.assertIs(p.active, window)

    def test_statement_cells_match_both_workbooks(self):
        for kind in self.panel.kinds:
            self.panel.choose(kind)
            doc = self.panel.doc
            raw = dict(rows(Path(doc.source['original_path']), doc.source['sheet']))
            for side, lines in doc.sections.items():
                for line in lines:
                    source = raw[line.identity[2]]
                    self.assertEqual(line.title, str(source[doc.mapping[side + '_item']]).strip())
                    for field, rendered in zip(doc.columns[side], line.amounts, strict=True):
                        column = doc.mapping[field]
                        original = source[column] if column < len(source) else None
                        self.assertEqual(rendered, '' if original is None else f'{original:,.2f}')
                        self.assertEqual(doc.label(field), raw[doc.header_row][column])

    def test_unknown_period_requires_confirmation(self):
        p = self.panel
        p.doc.period = statement_period('')
        item = p.doc.match('C:2202')
        with patch('tkinter.messagebox.askokcancel', return_value=False) as confirm:
            p.drill(item)
            confirm.assert_called_once()
        self.assertFalse(self.app._history)
        with patch('tkinter.messagebox.askokcancel', return_value=True):
            p.drill(item)
        self.assertEqual(self.app._period_bounds(), (None, None))
        self.assertEqual(self.app.account, 'C:2202')

    def test_resize_and_multiple_windows(self):
        a, p = self.app, self.panel
        initial = a.detail_view.winfo_width()
        self.host._start_resize(SimpleNamespace(x_root=800))
        self.host._resize(SimpleNamespace(x_root=755))
        self.host._finish_resize(None)
        self.layout()
        self.assertEqual(p.winfo_width(), 435)
        self.assertLess(a.detail_view.winfo_width(), initial)
        a.store.save_setting('voucher_open_mode', 'multiple')
        try:
            for code in ('1002', '2202'):
                entry = next(r for r in a.detail_row_records.values() if r['code'] == code)
                a.open_voucher(entry_id=entry['id'])
                self.assertEqual(p.focus_item, p.doc.match('C:' + code))
            self.assertEqual(len(a.voucher_windows), 2)
            latest = p.active
            other = next(w for w in a.voucher_windows if w is not latest)
            other.follow_statement()
            self.assertIs(p.active, other)
            other.request_close()
            self.assertIs(p.active, latest)
        finally:
            a.store.save_setting('voucher_open_mode', 'replace')
        self.host.hide()
        self.layout()
        self.assertGreater(a.detail_view.winfo_width(), initial)
        self.assertEqual(a.detail_view.cget('displaycolumns')[0], 'date')

    def test_per_book_settings_and_no_stale_locks(self):
        p = self.panel
        p.choose('income_statement')
        self.layout()
        p.follow(['C:6001'])
        p.lock()
        self.assertIsNotNone(p.locked)
        p.paper.yview_moveto(.37)
        p.width = 417
        self.host.hide()
        self.app.close_book()
        self.app._use_book(self.base / 'other.sqlite')
        self.host.show_statement()
        self.assertIsNone(p.doc)
        self.assertIsNone(p.locked)
        self.assertFalse(p.paper.find_all())
        self.app.close_book()
        self.app._use_book(self.book)
        self.host.show_statement()
        self.layout()
        self.assertEqual(p.kind, 'income_statement')
        self.assertEqual(p.width, 417)
        self.assertAlmostEqual(p.paper.yview()[0], .37, places=2)
        self.assertIsNone(p.locked)
