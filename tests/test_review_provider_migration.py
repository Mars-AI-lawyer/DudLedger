"""Retired provider preferences must not alter live review or historical data."""
import json
import unittest

from ledger_viewer.jev_review import ReviewJob, batch_info, prepare_batch, voucher_results
from ledger_viewer.specialist_rules import default_rules, load_rules, save_rules
import test_specialist_review as existing


class ReviewProviderMigrationTest(unittest.TestCase):
    setUp = existing.SpecialistReviewTest.setUp
    tearDown = existing.SpecialistReviewTest.tearDown
    flash = existing.SpecialistReviewTest.flash

    def run_case(self, scope=None, jev='jev-key'):
        batch = prepare_batch(self.store, scope or {'review_accounts': ['其他应付款']})
        job = ReviewJob(self.store.path, batch, jev, existing.JevClient,
                        deepseek_key='flash-key', deepseek_chat=self.flash)
        job.start(self.store)
        job.thread.join(10)
        self.assertFalse(job.thread.is_alive())
        self.assertEqual(batch_info(self.store, batch)['status'], 'completed', list(job.events.queue))
        return batch

    def test_retired_provider_is_ignored_even_with_obsolete_endpoint(self):
        batch = self.run_case({'review_accounts': ['其他应付款'], 'preferred_provider': 'bailian',
                               'bailian_endpoint': 'obsolete', 'bailian_free_confirmed': True})
        self.assertEqual(voucher_results(self.store, batch)[0]['provider'], 'jev')
        self.assertNotIn('bailian', batch_info(self.store, batch)['scope_json'])
        self.assertFalse(self.flash_calls)

    def test_unavailable_jev_uses_flash(self):
        class MissingModel(Exception):
            status_code = 404
        existing.JevClient.error = MissingModel()
        self.addCleanup(setattr, existing.JevClient, 'error', None)
        batch = self.run_case()
        self.assertEqual(voucher_results(self.store, batch)[0]['provider'], 'deepseek')
        self.assertEqual(len(self.flash_calls), 1)

    def test_related_party_context_reaches_each_provider_and_excludes_notes(self):
        self.store.save_related_party('虚构股东甲', ['甲先生'], '内部备注不发送', None, ['股东'], '持股30%')
        expected = {'parties': [{'name': '虚构股东甲', 'aliases': ['甲先生'], 'roles': ['股东'], 'relation': '持股30%'}]}
        for provider in ('jev', 'deepseek'):
            with self.subTest(provider=provider):
                self.run_case(jev='key' if provider == 'jev' else '')
                if provider == 'jev':
                    state = existing.JevClient.calls[-1][0]
                else:
                    state = json.loads(self.flash_calls[-1]['messages'][1]['content'])
                self.assertEqual(state['related_parties'], expected)
                self.assertNotIn('内部备注不发送', json.dumps(state, ensure_ascii=False))

    def test_old_threshold_settings_do_not_override_prompt_decisions(self):
        _, rules = load_rules(self.store)
        rules['thresholds'] = {'谨慎': 95, '中': 97, '宽松': 99}
        rules['bailian_thresholds'] = {'谨慎': 95, '中': 97, '宽松': 99}
        save_rules(self.store, rules)
        batch = self.run_case()
        group = voucher_results(self.store, batch)[0]
        self.assertIn('OP01', [item[0] for item in group['categories']])
        self.assertIsNone(group['score'])
        saved = load_rules(self.store)[1]
        self.assertNotIn('thresholds', saved)
        self.assertNotIn('bailian_thresholds', saved)

    def test_older_rules_migrate_without_overwriting_custom_prompts_or_history(self):
        rules = default_rules()
        rules.pop('decision_mode')
        rules['thresholds'] = {'谨慎': 50, '中': 65, '宽松': 85}
        rules['bailian_thresholds'] = {'谨慎': 40, '中': 60, '宽松': 80}
        rules['common'] += ' 用户原有提示词。'
        rules['topics'][0]['question'] += ' 用户补充事项。'
        with self.store.db:
            old = self.store.db.execute('INSERT INTO jev_rules(body_json) VALUES(?)', (json.dumps(rules),)).lastrowid
        new, updated = load_rules(self.store)
        self.assertGreater(new, old)
        self.assertEqual(updated['common'], rules['common'])
        self.assertEqual(updated['topics'], rules['topics'])
        self.assertEqual(updated['decision_mode'], 'prompt')
        self.assertNotIn('thresholds', updated)
        self.assertNotIn('bailian_thresholds', updated)
        self.assertEqual(json.loads(self.store.db.execute('SELECT body_json FROM jev_rules WHERE id=?', (old,)).fetchone()[0]), rules)
        self.assertEqual(load_rules(self.store)[0], new)
