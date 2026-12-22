"""UI checks limited to the AI sampling page and its prompt settings."""
import json
import tkinter as tk
import unittest
from tkinter import ttk
from unittest.mock import patch

import test_jev_ui as legacy_ui
from ledger_viewer.ui import SettingsDialog
from ledger_viewer.jev_review import ReviewJob, prepare_batch, batch_counts, batch_info
from ledger_viewer.jev_ui import ConsentDialog, ReviewDetail, ReviewRulesDialog
from ledger_viewer.specialist_rules import ACCOUNTS, load_rules


class SpecialistUITest(unittest.TestCase):
    setUp = legacy_ui.ReviewUITest.setUp
    tearDown = legacy_ui.ReviewUITest.tearDown

    def test_account_selection_defaults_and_only_selected_scope(self):
        self.app.account = 'C:1002'
        self.app.search.set('不会影响抽查')
        self.assertEqual(tuple(self.panel.review_accounts), ACCOUNTS)
        with patch('ledger_viewer.jev_ui.ConsentDialog') as consent:
            self.panel.new_batch(preview=True)
        batch = consent.call_args.args[1]
        self.assertEqual(batch_counts(self.app.store, batch)['total'], 2)
        self.assertEqual(json.loads(batch_info(self.app.store, batch)['scope_json'])['review_accounts'], list(ACCOUNTS))
        self.panel.review_accounts['其他应付款'].set(True)
        with patch.object(self.panel, 'prepare') as prepare:
            self.panel.new_batch()
            prepare.assert_called_once_with({'review_accounts': ['其他应付款']})

    def test_prompt_editor_changes_question_and_base_preserving_internal_fields(self):
        batch = prepare_batch(self.app.store, {})
        old_rules = json.loads(batch_info(self.app.store, batch)['body_json'])
        editor = ReviewRulesDialog(self.app)
        self.root.update()
        self.assertEqual(len(editor.outline.get_children()), len(ACCOUNTS))
        editor.common_editor.insert('end', '\n用户自定义基础边界。')
        editor.editor.insert('end', ' 用户的OR01补充问题。')
        self.assertFalse(hasattr(editor, 'advice'))
        self.assertFalse(hasattr(editor, 'insufficient_editor'))
        editor._save()
        self.root.update()
        new_id, rules = load_rules(self.app.store)
        self.assertGreater(new_id, batch_info(self.app.store, batch)['rule_id'])
        self.assertTrue(rules['common'].endswith('用户自定义基础边界。'))
        self.assertTrue(rules['topics'][0]['question'].endswith('用户的OR01补充问题。'))
        self.assertEqual(rules['topics'][0]['advice'], old_rules['topics'][0]['advice'])
        self.assertEqual(rules['insufficient'], old_rules['insufficient'])
        self.assertNotIn('bailian_criteria', rules['topics'][0])
        self.assertEqual(rules['model'], 'jev-1.14.0')
        self.assertEqual(json.loads(batch_info(self.app.store, batch)['body_json']), old_rules)
        reopened = ReviewRulesDialog(self.app)
        self.assertIn('用户自定义基础边界。', reopened.common_editor.get('1.0', 'end'))
        reopened.destroy()

    def test_add_account_and_prompt_then_reopen_and_select_for_review(self):
        editor = ReviewRulesDialog(self.app)
        editor._add_account('银行存款')
        editor.topic_label.set('异常银行摘要')
        editor.editor.insert('1.0', '凭证摘要是否出现需要核查的异常描述？')
        editor.codes.set('1002')
        editor._save()
        self.root.update()
        self.assertIn('银行存款', self.panel.review_accounts)
        _, rules = load_rules(self.app.store)
        topic = rules['topics'][-1]
        self.assertEqual(topic['account'], '银行存款')
        self.assertEqual(rules['account_codes']['银行存款'], ['1002'])
        self.assertEqual(topic['advice'], '')
        reopened = ReviewRulesDialog(self.app)
        reopened.outline.selection_set(topic['id'])
        reopened._choose()
        self.assertIn('异常描述', reopened.editor.get('1.0', 'end'))
        reopened._add_topic()
        reopened.topic_label.set('第二个银行问题')
        reopened.editor.insert('1.0', '是否需要索取银行流水？')
        reopened._save()
        self.assertEqual(len([t for t in load_rules(self.app.store)[1]['topics'] if t['account'] == '银行存款']), 2)
        self.panel.review_accounts['银行存款'].set(True)
        with patch('ledger_viewer.jev_ui.ConsentDialog') as consent:
            self.panel.new_batch(preview=True)
        self.assertEqual(batch_counts(self.app.store, consent.call_args.args[1])['vouchers'], 1)

    def test_empty_prompt_cannot_be_saved_and_unmodified_cancel_needs_no_confirmation(self):
        editor = ReviewRulesDialog(self.app)
        with patch('ledger_viewer.review_rules_ui.messagebox.askyesno') as confirm:
            editor._cancel()
            confirm.assert_not_called()
        editor = ReviewRulesDialog(self.app)
        editor._add_account('银行存款')
        editor.topic_label.set('新问题')
        with patch('ledger_viewer.review_rules_ui.messagebox.showerror') as error:
            editor._save()
            error.assert_called_once()
        self.assertTrue(editor.winfo_exists())
        self.assertNotIn('银行存款', self.panel.review_accounts)
        editor.destroy()

    def test_delete_account_removes_its_prompts_and_preserves_other_accounts(self):
        editor = ReviewRulesDialog(self.app)
        with patch('ledger_viewer.review_rules_ui.messagebox.askyesno', return_value=True):
            editor._delete(account=True)
        editor._save()
        self.assertNotIn('其他应收款', self.panel.review_accounts)
        self.assertIn('其他应付款', self.panel.review_accounts)

    def test_prompt_is_shared_and_provider_specific_controls_are_removed(self):
        editor = ReviewRulesDialog(self.app)
        self.assertEqual([editor.tabs.tab(tab, 'text') for tab in editor.tabs.tabs()],
                         ['条目内容', '科目匹配', '通用提示词'])
        for name in ('model', 'criteria_true', 'criteria_false'):
            self.assertFalse(hasattr(editor, name))
        topic = next(t for t in editor.rules['topics'] if t['id'] == 'OR03')
        editor.outline.selection_set(topic['id'])
        editor._choose()
        editor.editor.insert('end', ' 按新的条件核查。')
        editor._save()
        _, rules = load_rules(self.app.store)
        saved = next(t for t in rules['topics'] if t['id'] == topic['id'])
        self.assertNotIn('bailian_criteria', saved)
        self.assertNotIn('criteria_mode', saved)
        reopened = ReviewRulesDialog(self.app)
        reopened.outline.selection_set(topic['id'])
        reopened._choose()
        self.assertIn('新的条件', reopened.editor.get('1.0', 'end'))
        reopened.destroy()

    def test_flash_confirm_results_and_full_voucher_details(self):
        batch = prepare_batch(self.app.store, {'review_accounts': ['其他应付款']})
        dialog = ConsentDialog(self.panel, batch)
        self.root.update()
        self.assertIn('股东借款', dialog.preview.get('1.0', 'end'))
        self.assertIn('history', dialog.preview.get('1.0', 'end'))
        self.assertEqual(dialog.total, 2)
        original = ReviewJob.__init__
        def flash(key, payload):
            return {'model': 'deepseek-flash', 'choices': [{'message': {'content': json.dumps({
                'hits': [{'id': 'OP01', 'evidence': '股东借款'}], 'insufficient': False})}}]}
        def factory(job, path, batch_id, api_key, **options):
            original(job, path, batch_id, api_key, deepseek_chat=flash, **options)
        with patch('ledger_viewer.jev_ui.get_api_key', return_value=''), patch('ledger_viewer.jev_ui.get_deepseek_key', return_value='fictional-key'), patch.object(ReviewJob, '__init__', factory):
            dialog._confirm()
            self.panel.job.thread.join(5)
        self.panel.refresh()
        self.root.update()
        self.assertEqual(batch_info(self.app.store, batch)['status'], 'completed')
        self.assertEqual(len(self.panel.rows), 1)
        group = next(iter(self.panel.rows.values()))
        self.assertIsNone(group['score'])
        self.assertEqual(group['priority'], '明确命中')
        self.assertFalse(group['partial'])
        detail = ReviewDetail(self.panel, group)
        self.root.update()
        self.assertEqual(len(detail.voucher_view.get_children()), 2)
        content = detail._json_content()
        self.assertIn('DeepSeek 明确命中', content)
        self.assertIn('原文依据：股东借款', content)
        self.assertIn('OP01', content)
        self.assertNotIn('相关度', content)
        with patch.object(self.app.workbench, 'choose_issue') as choose:
            detail.issue_button.invoke()
        choose.assert_called_once_with([group['key']])
        detail.destroy()

    def test_jev_result_shows_prompt_decisions_without_probability(self):
        batch = prepare_batch(self.app.store, {'review_accounts': ['其他应付款']})
        from test_specialist_review import JevClient
        job = ReviewJob(self.app.store.path, batch, 'fictional-key', JevClient)
        job.start(self.app.store)
        job.thread.join(5)
        self.panel.batch_id = batch
        self.panel.refresh()
        self.root.update()
        group = next(iter(self.panel.rows.values()))
        self.assertEqual(group['provider'], 'jev')
        self.assertIsNone(group['score'])
        detail = ReviewDetail(self.panel, group)
        self.assertIn('jev-1.14.0', detail._json_content())
        self.assertIn('Jev', detail._json_content())
        self.assertIn('OP01 股东及关联方借款：命中', detail._json_content())
        self.assertNotIn('概率', detail._json_content())
        self.assertNotIn('相关度', detail._json_content())
        detail.destroy()

    def test_retired_service_is_absent_from_settings(self):
        dialog = SettingsDialog(self.app, ai=True)
        self.assertFalse(hasattr(dialog, 'bailian_entry'))
        self.assertFalse(hasattr(dialog, 'review_preferred'))
        dialog.destroy()

    def test_specialist_minimum_layout_keeps_controls_visible(self):
        self.app.select_page('review')
        self.app.geometry('820x600')
        self.root.update()
        self.assertTrue(self.panel.start_button.winfo_ismapped())
        self.assertTrue(self.panel.progress_bar.winfo_ismapped())
        editor = ReviewRulesDialog(self.app)
        editor.geometry('820x720')
        self.root.update()
        self.assertGreater(editor.editor.winfo_height(), 80)
        editor.destroy()
        dialog = ConsentDialog(self.panel, prepare_batch(self.app.store, {}))
        dialog.geometry('670x560')
        self.root.update()
        self.assertTrue(dialog.confirm.winfo_ismapped())
        self.assertGreater(dialog.preview.winfo_height(), 50)
        dialog._cancel()

    def test_ai_settings_have_no_tiers_or_numeric_filters_and_menu_is_renamed(self):
        editor = ReviewRulesDialog(self.app)
        self.root.update()
        self.assertEqual(editor.title(), 'AI审查设置 · 当前账套')
        for name in ('thresholds', 'bailian_thresholds', 'filter_vars', 'basis_vars', 'percentile'):
            self.assertFalse(hasattr(editor, name))
        editor.destroy()
        self.assertFalse(hasattr(self.panel, 'tier'))
        self.assertNotIn('priority', self.panel.view.cget('columns'))
        self.assertNotIn('score', self.panel.view.cget('columns'))
        menu = self.app.nametowidget(self.app.cget('menu'))
        settings = self.app.nametowidget(menu.entrycget(menu.index('设置'), 'menu'))
        labels = [settings.entrycget(index, 'label') for index in range(settings.index('end') + 1)
                  if settings.type(index) != 'separator']
        self.assertIn('AI审查设置', labels)
        self.assertNotIn('Jev 审查…', labels)


if __name__ == '__main__':
    unittest.main()
