"""Exercise import and settings behavior with no native Tk window or real network."""
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ledger_viewer.importer import guess_mapping
from ledger_viewer.jev_mapping import MappingSuggestion
from ledger_viewer.review_providers import order_description, provider_order
from ledger_viewer.store import LedgerStore
from ledger_viewer.ui import BatchImportDialog, SettingsDialog


class Variable:
    def __init__(self, *args, value='', **kwargs):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class InlineTasks:
    """Complete the real import review synchronously behind fake display widgets."""
    def cancel(self, *_args):
        pass

    def busy(self, *_args):
        return False

    def submit(self, key, work, done, error, progress):
        from threading import Event
        try:
            result = work(Event(), progress)
        except Exception as exc:
            error(exc)
        else:
            done(result)


class ImportDefaultsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.path = base / 'fictional.csv'
        self.path.write_text('科目编码,科目名称,借方金额,贷方金额\n1002,银行存款,10,0\n', encoding='utf-8')
        self.store = LedgerStore(base / 'book.sqlite')
        self.addCleanup(self.store.close)
        self.parent = SimpleNamespace(store=self.store, controller=SimpleNamespace(preferences={}), import_busy=False)
        stack = self.enterContext(ExitStack())
        stack.enter_context(patch('ledger_viewer.ui.tk.Toplevel.__init__', return_value=None))
        for name in ('title', 'geometry', 'minsize', 'transient', 'grab_set', 'protocol', 'bind', 'after_idle'):
            stack.enter_context(patch.object(BatchImportDialog, name))
        for name, value in (('winfo_exists', True), ('winfo_screenwidth', 1440), ('winfo_screenheight', 900)):
            stack.enter_context(patch.object(BatchImportDialog, name, return_value=value))
        for name in ('Frame', 'Entry', 'Label', 'Progressbar', 'Button', 'Menubutton', 'LabelFrame', 'Scrollbar'):
            stack.enter_context(patch('ledger_viewer.ui.ttk.' + name, side_effect=lambda *a, **kw: Mock()))
        for name in ('StringVar', 'BooleanVar'):
            stack.enter_context(patch('ledger_viewer.ui.tk.' + name, Variable))
        stack.enter_context(patch('ledger_viewer.ui.tk.Text'))
        stack.enter_context(patch('ledger_viewer.ui.tk.Menu'))
        stack.enter_context(patch('ledger_viewer.ui.tree', return_value=Mock()))
        stack.enter_context(patch('ledger_viewer.ui.BackgroundTasks', return_value=InlineTasks()))
        stack.enter_context(patch.object(BatchImportDialog, '_show_sheet_status'))
        self.key = stack.enter_context(patch('ledger_viewer.ui.deepseek_get_api_key', return_value='fictional-key'))
        self.suggest = stack.enter_context(patch('ledger_viewer.ui.deepseek_suggest_mapping', side_effect=self.suggestion))
        self.confirm = stack.enter_context(patch('ledger_viewer.ui.messagebox.askyesno'))
        self.consent = stack.enter_context(patch('ledger_viewer.ui.messagebox.askokcancel', return_value=True))
        self.dialog = BatchImportDialog(self.parent, [self.path])

    @staticmethod
    def suggestion(preview, key):
        row = preview['rows'][0]
        return MappingSuggestion('entry', row['row'], guess_mapping(row['cells'], 'entry'), {}, (), 'fake-model')

    def test_default_local_review_is_ready_without_cloud_or_early_write(self):
        self.assertTrue(self.dialog.local_mode)
        self.dialog._start_review()
        self.suggest.assert_not_called()
        self.consent.assert_not_called()
        self.assertTrue(self.dialog.reviews[0].ready)
        self.assertEqual(self.store.sources(), [])
        self.confirm.assert_not_called()

    def test_cancel_send_reverts_to_local_preview(self):
        self.consent.return_value = False
        self.dialog._use_ai_mode()
        self.consent.assert_called_once()
        self.suggest.assert_not_called()
        self.assertTrue(self.dialog.local_mode)
        self.assertTrue(self.dialog.reviews[0].ready)
        self.assertEqual(self.store.sources(), [])

    def test_key_entry_resumes_review_and_only_shows_confirm_on_success(self):
        self.key.return_value = ''
        dialog = self.dialog
        dialog._use_ai_mode()
        dialog.key_row.pack.assert_called_once()
        dialog.import_button.pack.assert_not_called()
        self.assertIn('DeepSeek API Key', dialog.ai_status.get())
        dialog.key_entry.get.return_value = 'example-key'
        with patch('ledger_viewer.ui.deepseek_save_api_key', side_effect=ValueError('invalid')):
            dialog._save_import_key()
        self.suggest.assert_not_called()
        self.assertTrue(dialog._needs_key)
        self.key.return_value = 'example-key'
        with patch('ledger_viewer.ui.deepseek_save_api_key') as save, patch('ledger_viewer.ui.deepseek_memory_only', return_value=False):
            dialog._save_import_key()
        save.assert_called_once_with('example-key')
        dialog.key_entry.delete.assert_called_once_with(0, 'end')
        self.suggest.assert_called_once()
        self.assertFalse(dialog._needs_key)
        dialog.import_button.pack.assert_called_once()
        self.assertEqual(dialog.agent_button.method_calls[-1][0], 'pack_forget')
        self.assertEqual(self.store.sources(), [])

    def test_retry_only_resends_failed_sheet_and_keeps_passed_result(self):
        dialog = self.dialog
        other = self.path.with_name('another.csv')
        other.write_bytes(self.path.read_bytes())
        dialog.items.append((other, 'CSV', None))
        dialog.selected.add(1)
        good = self.suggestion({'rows': [{'row': 1, 'cells': self.path.read_text().splitlines()[0].split(',')}]}, '')
        self.suggest.side_effect = [good, ValueError('失败'), good]
        dialog._use_ai_mode()
        first = dialog.reviews[0]
        dialog.view.see.assert_called_with('1')
        dialog.import_button.pack.assert_not_called()
        dialog._retry_review()
        self.assertIs(dialog.reviews[0], first)
        self.assertEqual(self.suggest.call_count, 3)
        dialog.import_button.pack.assert_called_once()
        self.assertEqual(self.store.sources(), [])

    def test_failed_sheet_is_selected_and_agent_is_primary_until_retry(self):
        dialog = self.dialog
        self.suggest.side_effect = ValueError('识别失败')
        dialog._use_ai_mode()
        dialog.view.see.assert_called_with('0')
        dialog.import_button.pack.assert_not_called()
        dialog.agent_button.configure.assert_called_with(text='复制任务给 Agent', style='Accent.TButton')
        dialog.agent_button.pack.assert_called_once()
        self.assertIn('Agent', dialog.ai_status.get())
        with patch('ledger_viewer.ui.copy_agent_task') as copy:
            dialog._copy_agent()
        copy.assert_called_once_with(dialog, [(self.path, 'CSV')])
        self.suggest.side_effect = self.suggestion
        dialog._retry_review()
        self.assertTrue(dialog.reviews[0].ready)
        dialog.import_button.pack.assert_called_once()
        self.assertEqual(self.store.sources(), [])

    def test_manual_mode_runs_locally_then_can_resume_ai(self):
        self.dialog._use_local_mode()
        self.assertTrue(self.dialog.local_mode)
        self.suggest.assert_not_called()
        self.assertTrue(self.dialog.reviews[0].ready)
        self.dialog._use_ai_mode()
        self.assertFalse(self.dialog.local_mode)
        self.suggest.assert_called_once()
        self.assertTrue(self.dialog.reviews[0].ready)
        self.consent.assert_called_once()
        self.confirm.assert_not_called()

    def test_missing_key_shows_setup_or_manual_path_and_does_not_send(self):
        self.key.return_value = ''
        self.dialog._use_ai_mode()
        self.suggest.assert_not_called()
        self.assertIn('手动设置当前表…', [c.kwargs['label'] for c in self.dialog.menu.add_command.call_args_list])
        self.assertTrue(self.dialog._needs_key)
        self.assertFalse(self.dialog.reviews)
        self.dialog._use_local_mode()
        self.assertTrue(self.dialog.reviews[0].ready)
        self.suggest.assert_not_called()

    def test_ai_failure_keeps_import_blocked_until_manual_correction(self):
        self.suggest.side_effect = ValueError('列识别失败')
        self.dialog._use_ai_mode()
        self.assertIn('列识别失败', self.dialog.review_errors[0])
        self.assertEqual(self.store.sources(), [])
        self.dialog._use_local_mode()
        self.assertTrue(self.dialog.reviews[0].ready)

    def test_explicit_manual_mapping_is_preserved_when_ai_is_enabled(self):
        self.dialog._use_local_mode()
        reviewed = self.dialog.reviews[0]
        self.dialog.manual.add(0)
        self.dialog._use_ai_mode()
        self.assertIs(self.dialog.reviews[0], reviewed)
        self.suggest.assert_not_called()


    def test_local_only_from_file_picker_never_reads_key_or_sends(self):
        dialog = BatchImportDialog(self.parent, [self.path], local_only=True)
        self.key.reset_mock()
        dialog._start_review()
        self.assertTrue(dialog.reviews[0].ready)
        self.key.assert_not_called()
        self.suggest.assert_not_called()


class ProviderSettingsTest(unittest.TestCase):
    def test_only_active_credentials_are_tracked(self):
        dialog = SimpleNamespace(shortcut_vars={}, api_key=Variable(), deepseek_key=Variable())
        self.assertEqual(set(SettingsDialog._deferred_state(dialog)), {'shortcuts', 'api_key', 'deepseek_key'})

    def test_preview_description_matches_runtime_fallback_order(self):
        self.assertEqual(provider_order(), ('jev', 'deepseek'))
        self.assertEqual(order_description(), 'Jev → DeepSeek Flash')


if __name__ == '__main__':
    unittest.main()
