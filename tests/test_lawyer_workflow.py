"""Regression tests for local import, ledger links, evidence scope and workpapers."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook, load_workbook

from ledger_viewer import agent_query, issue_store, jev_review, ledger_integrity, workpapers
from ledger_viewer.account_links import AccountLinks, resolve_accounts
from ledger_viewer.detail_filters import make_condition
from ledger_viewer.importer import classify_sheet, discover_sheets
from ledger_viewer.import_work import inventory
from ledger_viewer.specialist_snapshot import snapshot_current
from ledger_viewer.store import LedgerStore
from ledger_viewer.voucher_notes import save_mark, unmark_many, voucher_key, voucher_lines_for_key


class LocalLedgerTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = LedgerStore(self.root / '核查.sqlite')
        self.addCleanup(self.store.close)

    def add(self, file='明细', day='01', name='其他应收款-甲'):
        path = self.root / (file + '.csv')
        path.write_text('日期,凭证字,凭证号,科目编码,科目名称,摘要,借方金额,贷方金额\n'
                        f'2025-03-{day},记,07,1221,{name},借款_1,150000,0\n'
                        f'2025-03-{day},记,07,1002,银行存款,股东转款,0,150000\n', encoding='utf8')
        self.store.import_sheet(classify_sheet(path, 'CSV'))

    def command(self, *options):
        out = StringIO()
        with redirect_stdout(out):
            code = agent_query.main([str(self.store.path), *options])
        self.assertEqual(code, 0)
        self.assertNotIn(str(self.root), out.getvalue())
        self.assertNotIn('内部备注', out.getvalue())
        return json.loads(out.getvalue())

    def test_annual_and_voucher_search_use_all_original_rows(self):
        paths = (Path(__file__).resolve().parents[1] / '模拟账套').glob('*.xlsx')
        for spec in discover_sheets([p for p in paths if not p.name.startswith('~')])[0]:
            self.store.import_sheet(spec)
        months = [f'2025-{i:02d}' for i in range(1, 13)]
        stats = self.store.scope_summary(conditions=(make_condition('date', 'months', *months),))
        self.assertEqual((stats['vouchers'], stats['lines'], stats['undated']), (548, 1238, 0))
        self.assertEqual((stats['debit'], stats['credit']), (5423636800, 5423636800))
        self.assertEqual(self.store.scope_summary(search='18%')['lines'], 2)
        self.assertEqual(self.store.scope_summary(search='记-0515')['lines'], 2)
        filters = dict(search='股东', account='C:1221', by_voucher=True)
        self.assertEqual(self.store.scope_summary(**filters)['vouchers'], 2)
        self.assertEqual({r['match_origin'] for r in self.store.entries(**filters)}, {'同张凭证其他行命中'})
        file = self.root / '筛选.csv'
        self.assertEqual(self.store.export_entries(file, **filters), 2)
        self.assertEqual(file.read_text(encoding='utf-8-sig').count('同张凭证其他行命中'), 2)
        found = self.command('entries', '--month', '2025-12', '--search', '借款', '--limit', '1')
        self.assertEqual((found['lines'], found['vouchers'], found['next_offset']), (14, 7, 1))
        self.assertEqual(len(found['rows']), 1)
        self.assertNotIn('raw_json', found['rows'][0])
        scope = self.command('scope')
        self.assertEqual((scope['vouchers'], scope['debit'], scope['credit']), (548, '54236368.00', '54236368.00'))
        self.assertRegex(found['rows'][0]['debit'], r'^-?\d+\.\d{2}$')
        december = self.command('entries', '--month', '2025-12')
        self.assertEqual((december['lines'], december['vouchers']), (192, 90))

    def test_same_number_dates_split_backup_and_lookup(self):
        self.add()
        self.assertEqual(self.store.scope_summary()['vouchers'], 1)
        self.add('第二份', '02', '其他应收款-乙')
        stats = self.store.scope_summary()
        self.assertEqual((stats['pending'], stats['vouchers']), (4, 2))
        first, other = self.store.entries(search='借款_1')
        self.assertEqual([first['name'], other['name']], ['其他应收款-甲', '其他应收款-乙'])
        k = voucher_key(first)
        self.assertEqual(len(voucher_lines_for_key(self.store, k)), 2)
        with self.assertRaisesRegex(ValueError, '同号'):
            agent_query.handoff(self.store, [k])
        with self.assertRaisesRegex(ValueError, '同号'):
            jev_review.prepare_batch(self.store, {'selected_keys': [k], 'question': '核对借款'})
        stamp, _, locations = next(ledger_integrity.conflicts(self.store))
        self.assertEqual(len(locations), 2)
        saved = ledger_integrity.resolve(self.store, stamp, 'split')
        self.assertTrue(saved.exists())
        self.assertEqual(self.store.scope_summary()['pending'], 0)
        self.assertEqual(self.store.scope_summary(selected_keys=[k])['lines'], 2)
        self.assertEqual(len(self.store.voucher_lines(first['id'])), 2)
        excerpt, n = agent_query.handoff(self.store, [k, k])
        self.assertEqual(n, 2)
        self.assertNotIn('应收款-乙', excerpt)
        self.assertNotIn(str(self.root), excerpt)
        detail = self.command('voucher', '--entry-id', str(first['id']))
        self.assertEqual(detail['lines'], 2)
        self.assertEqual(len({line['voucher_ref'] for line in detail['rows']}), 1)

    def test_repeated_source_conflict_can_be_confirmed_as_one_voucher(self):
        self.add()
        self.add('第二份', name='其他应收款-乙')
        stamp = next(ledger_integrity.conflicts(self.store))[0]
        ledger_integrity.resolve(self.store, stamp, 'merge')
        self.assertEqual(self.store.scope_summary()['vouchers'], 1)
        self.assertFalse(list(ledger_integrity.conflicts(self.store)))
        self.assertEqual(len(self.store.voucher_lines(self.store.entries()[0]['id'])), 4)

    def test_legacy_index_recovers_date_and_original_name_only_after_backup(self):
        self.add()
        with self.store.db:
            self.store.db.execute("UPDATE entries SET entry_date='2025-03-01 00:00:00',entry_name=''")
        self.store.save_setting('legacy_index', '1')
        self.assertIn('warning', self.command('scope'))
        backup = ledger_integrity.rebuild(self.store)
        self.assertEqual(self.store.entry_months(), ('2025-03',))
        self.assertFalse(self.store.setting('legacy_index'))
        self.assertEqual(self.store.entries(search='借款')[0]['entry_name'], '其他应收款-甲')
        previous = LedgerStore.connect_existing(backup)
        self.addCleanup(previous.close)
        self.assertEqual(previous.setting('legacy_index'), '1')
        self.assertIn('00:00', previous.entries()[0]['entry_date'])

    def test_external_rows_are_text_and_do_not_include_internal_notes(self):
        self.add()
        row = self.store.entries()[0]
        key = save_mark(self.store, row['id'], '内部备注')
        unmark_many(self.store, [key])
        save_mark(self.store, row['id'], '')
        first = issue_store.create_issue_with_vouchers(self.store, '待核借款', [key])
        issue_store.create_issue_with_vouchers(self.store, '第二个问题', [key])
        revision = issue_store.get_issue(self.store, first)['revision']
        issue_store.save_issue(self.store, first, revision, '待核借款', '待补资料', '内部说明', '内部笔记', '=提供流水')
        paper = workpapers.internal(self.store)
        self.assertIn('内部备注', paper)
        self.assertIn('内部笔记', paper)
        self.assertEqual(paper.count('### P001'), 1)
        self.assertNotIn('P002', paper)
        self.assertEqual(self.command('issues')['issues'][0]['count'], 1)
        self.assertEqual(self.command('issue', '--issue-id', str(first))['vouchers'][0]['entry_id'], row['id'])
        rows, skipped = workpapers.external_rows(self.store)
        self.assertEqual((len(rows), skipped), (1, 0))
        self.assertNotIn('内部', str(rows))
        path = self.root / 'materials.xlsx'
        workpapers.save(path, rows)
        exported = load_workbook(path)
        self.addCleanup(exported.close)
        self.assertEqual(exported.active['E2'].data_type, 's')
        self.assertEqual(exported.active['E2'].value, '=提供流水')

    def test_missing_voucher_uses_original_snapshot_for_internal_work_only(self):
        self.add()
        key = voucher_key(self.store.entries()[0])
        issue = issue_store.create_issue_with_vouchers(self.store, '借款核查', [key])
        revision = issue_store.get_issue(self.store, issue)['revision']
        issue_store.save_issue(self.store, issue, revision, '借款核查', '待补资料', '', '', '借款合同')
        self.store.delete_source(self.store.sources()[0]['id'])
        paper = workpapers.internal(self.store, issue)
        self.assertIn('归集时快照', paper)
        self.assertIn('股东转款', paper)
        self.assertNotIn('抽查覆盖情况', paper)
        with self.assertRaises(ValueError):
            workpapers.external_rows(self.store)

    def test_ignored_evidence_is_scoped_to_its_question_and_batch_results(self):
        self.add()
        def result(question):
            batch = jev_review.prepare_batch(self.store, dict(search='股东', question=question, route='deepseek'))
            data = json.dumps(dict(provider='deepseek', decision_mode='prompt',
                                   hits=[{'id': 'one_time', 'evidence': '股东转款'}]))
            with self.store.db:
                self.store.db.execute("UPDATE jev_results SET status='success',response_json=? WHERE batch_id=?",
                                      (data, batch))
                self.store.db.execute("UPDATE jev_batches SET status='completed' WHERE id=?", (batch,))
            return batch

        first = result('核查借款')
        key = jev_review.voucher_results(self.store, first, lane='review')[0]['key']
        jev_review.save_feedback(self.store, key, 'ignore', first)
        self.assertFalse(jev_review.voucher_results(self.store, first, lane='review'))
        self.assertEqual(len(jev_review.voucher_results(self.store, result('核查借款'), lane='ignore')), 1)
        second = result('是否还款')
        self.assertEqual(len(jev_review.voucher_results(self.store, second, lane='review')), 1)
        jev_review.save_feedback(self.store, key, 'linked', second)
        self.assertEqual(len(jev_review.voucher_results(self.store, second, lane='linked')), 1)
        self.assertEqual(len(jev_review.voucher_results(self.store, first, lane='ignore')), 1)

    def test_review_one_question_includes_both_lines_but_no_extra_background(self):
        self.add()
        batch = jev_review.prepare_batch(self.store, {'search': '股东', 'route': 'jev', 'question': '核对借款'})
        info = jev_review.batch_info(self.store, batch)
        scope = json.loads(info['scope_json'])
        self.assertFalse(scope['include_history'] or scope['include_parties'])
        self.assertEqual(json.loads(info['body_json'])['topics'][0]['question'], '核对借款')
        self.assertTrue(snapshot_current(self.store, info))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM jev_results WHERE batch_id=?', (batch,)).fetchone()[0], 2)
        self.store.save_setting('send_policy', 'local')
        # Changing permission must stop queued calls, without invalidating past evidence.
        self.assertTrue(snapshot_current(self.store, info, check_entries=False))
        job = jev_review.ReviewJob(self.store.path, batch, 'test-only')
        with self.assertRaisesRegex(ValueError, '外发'):
            job.start(self.store)
        feature = json.loads(self.store.db.execute('SELECT features_json FROM jev_results LIMIT 1').fetchone()[0])
        def blocked(*args):
            self.assertFalse(args[5]())
            return {'status': 'interrupted', 'attempts': 0}
        with patch.object(jev_review, 'request_review', side_effect=blocked) as attempt:
            job._request_specialist([], json.loads(info['body_json']), feature, [], lambda: True, info)
        attempt.assert_called_once()
        jev_review.refresh_staleness(self.store, batch)
        self.assertEqual(jev_review.batch_counts(self.store, batch)['stale'], 0)

    def test_hidden_sheet_is_flagged_before_review(self):
        workbook = Workbook()
        for page in [workbook.active, workbook.create_sheet('底稿')]:
            page.append(['日期', '科目名称', '借方金额', '贷方金额'])
            page.append(['2025-12-25', '库存现金', 1, 0])
        workbook['底稿'].sheet_state = 'veryHidden'
        path = self.root / '账.xlsx'
        workbook.save(path)
        workbook.close()
        sheets, skipped, errors = inventory([path], [], Event(), lambda _: None)
        self.assertEqual((skipped, errors, sheets.hidden), ([], {}, {1}))

    def test_report_mapping_uses_source_and_side_and_does_not_mutate_plan(self):
        self.add()
        plan = json.dumps(dict(mappings=[dict(kind='balance_sheet', source_id=7, row_no=2,
                                               side='left', accounts=['C:1221'])]))
        self.store.save_setting('reconciliation_plan', plan)
        def match(source, side, label):
            return resolve_accounts(self.store, 'balance_sheet', source, 2, side, label)[1]
        self.assertEqual(match(7, 'left', '货币资金'), ['C:1221'])
        self.assertEqual(match(7, 'right', '货币资金'), ['C:1002'])
        self.assertEqual(match(8, 'left', '一、货币资金'), ['C:1002'])
        self.assertEqual(match(8, 'left', '资产总计'), [])
        self.assertEqual(self.store.setting('reconciliation_plan'), plan)

    def test_amount_click_stays_in_place_and_subject_click_follows(self):
        app = Mock(store=self.store, report_views={'balance_sheet': Mock()})
        app.summary_view.item.return_value = ['1002', '银行存款']
        AccountLinks._account_click(app, 'accounts', 'C:1002', 'closing_debit')
        AccountLinks._account_click(app, 'balance_sheet', '15', 'left_amount1')
        app._follow_accounts.assert_not_called()
        AccountLinks._account_click(app, 'accounts', 'C:1002', 'code')
        app._follow_accounts.assert_called_once_with('accounts', 'C:1002', ['C:1002'], '1002 银行存款')
