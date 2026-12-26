"""Exercise table callbacks with real imported rows and no Tk windows."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from ledger_viewer.importer import discover_sheets
from ledger_viewer.store import LedgerStore
from ledger_viewer.ui import App, REPORT_LABELS
from ledger_viewer.voucher_selection import VoucherSelection


class Value:
    def __init__(self, value):
        self.set(value)

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class ReportLinksTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        app = self.app = App.__new__(App)
        app.store = LedgerStore(Path(folder.name) / 'book.sqlite')
        self.addCleanup(app.store.close)
        paths = (Path(__file__).resolve().parents[1] / '模拟账套').glob('*.xlsx')
        for spec in discover_sheets([p for p in paths if not p.name.startswith('~')])[0]:
            app.store.import_sheet(spec)
        for attr in ('balance_tools summary_view detail_scope link_back detail_view detail_accounts '
                     'tasks detail_tools detail_mark detail_page_label detail_paging detail_prev detail_next '
                     'detail_info status switch_report _update_filter_chips _sync_empty_states').split():
            setattr(app, attr, MagicMock())
        app.detail_selection = Mock(checked={'previous'}, scope=None)
        app.detail_selection.clear.side_effect = app.detail_selection.checked.clear
        app.detail_selection.set_scope.side_effect = lambda scope: VoucherSelection.set_scope(app.detail_selection, scope)
        app.detail_selection.action_keys.return_value = ()
        app.detail_filter_images = ('', '')
        app.report_labels = REPORT_LABELS
        app.report_kind = Value('balance_sheet')
        app.balance_source = Value('科目余额表')
        app.report_views, app.report_tools, app.report_source, app.report_options = {}, {}, {}, {}
        for source in app.store.sources():
            kind = source['kind']
            if kind in REPORT_LABELS:
                app.report_tools[kind] = MagicMock()
                app.report_views[kind] = app.report_tools[kind].view
                app.report_source[kind] = Value(source['sheet'])
                app.report_options[kind] = {source['sheet']: source['id']}
        app.account, app.account_label = None, Value('全部科目')
        app.include_descendants = app.by_voucher = app.detail_descending = False
        app.detail_search, app.search = '借款', Value('借款')
        app.detail_sort, app.detail_conditions, app.detail_offset = 'date', {}, 0
        app.period_from, app.period_to = Value('十二月'), Value('不限')
        app.period_options = {'十二月': ('2025', '12')}
        self.page = Value('accounts')
        app.current_page, app.select_page = self.page.get, self.page.set
        app.after_idle = lambda callback: callback()
        app._bind_links()

    def test_jump_and_return(self):
        a = self.app
        a.show_book_home()
        self.assertEqual(self.page.get(), 'accounts')
        for kind, row, column, codes, count in [
                ('accounts', 'C:1002', 'code', {'1002'}, 330),
                ('accounts', 'C:1221', 'name', {'1221', '1221.01', '1221.02'}, 10),
                ('balance_sheet', '6', 'left_item', {'1002', '1012'}, 331),
                ('balance_sheet', '10', 'right_item', {'2202'}, 144),
                ('balance_sheet', '34', 'right_item', {'4001'}, 1),
                ('income_statement', '5', 'left_item', {'6001'}, 71),
                ('income_statement', '6', 'left_item', {'6401'}, 71)]:
            with self.subTest(kind=kind, row=row):
                if kind == 'accounts':
                    view, tools = a.summary_view, a.balance_tools
                    view.item.return_value = a.store.db.execute('SELECT code,name FROM accounts WHERE key=?', (row,)).fetchone()
                    self.page.set('accounts')
                else:
                    a.report_kind.set(kind)
                    self.page.set('reports')
                    view, tools = a.report_views[kind], a.report_tools[kind]
                    source = a.report_options[kind][a.report_source[kind].get()]
                    view.set.return_value = next(r[column] for r in a.store.report_rows(source) if str(r['row_no']) == row)
                page = self.page.get()
                tools.link_action(row, column)
                self.assertEqual(self.page.get(), 'entries')
                self.assertEqual({r['code'] for r in a.detail_row_records.values()}, codes)
                self.assertEqual(a.detail_total, count)
                self.assertFalse(a.detail_selection.checked)
                a.return_to_source()
                self.assertEqual(self.page.get(), page)
                view.see.assert_called_with(row)
                self.assertEqual(a.detail_selection.checked, {'previous'})
                self.assertEqual((a.search.get(), a.period_from.get(), a.detail_stats['vouchers']), ('借款', '十二月', 7))

    def test_unmapped_total_requests_scope_and_amount_stays_put(self):
        a = self.app
        self.page.set('reports')
        a.report_views['balance_sheet'].set.return_value = '资产总计'
        click = a.report_tools['balance_sheet'].link_action
        with patch('ledger_viewer.ui.ReportAccountsDialog') as picker:
            click('46', 'left_a')
            picker.assert_not_called()
            click('46', 'left_item')
            picker.assert_called_once()
            self.assertEqual(self.page.get(), 'reports')
            picker.call_args.args[-1](['C:1002'])
            self.assertEqual(a.detail_total, 330)

    def test_pointer_release_follows_only_an_unmodified_click(self):
        from types import SimpleNamespace
        from ledger_viewer.table_tools import TableTools
        a = self.app
        self.page.set('reports')
        tool = TableTools.__new__(TableTools)
        tool.view = view = a.report_views['balance_sheet']
        tool.link_action = a.report_tools['balance_sheet'].link_action
        tool.row_cache, tool.saved_ranges, tool.scroll_job = {}, [], None
        tool.column_order = ('left_item', 'left_a', 'right_item', 'right_a')
        tool._update_summary, tool.schedule = Mock(), Mock()
        view.cget.return_value = tool.column_order
        view.winfo_width.return_value, view.winfo_height.return_value = 800, 500
        view.identify_region.return_value = 'cell'
        view.identify_column.return_value = '#3'
        view.identify_row.return_value = '10'
        view.set.return_value = '应付账款'
        event = SimpleNamespace(widget=view, x=360, y=110, state=0)
        tool._click(event)
        event.x += 20
        tool._drag(event)
        tool._release(event)
        self.assertEqual(self.page.get(), 'reports')
        event.state = 1
        tool._click(event)
        tool._release(event)
        self.assertEqual(self.page.get(), 'reports')
        event.state = 0
        tool._click(event)
        tool._release(event)
        self.assertEqual(self.page.get(), 'entries')
        self.assertEqual(a.account, 'C:2202')
