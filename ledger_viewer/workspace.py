"""Two task tabs over the existing account, voucher and review views."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import ledger_integrity as integrity, workpapers
from .agent_query import handoff
from .detail_filters import make_condition
from .voucher_summary import summaries_for_keys


class Workspace:
    def _task_bar(self, toolbar):
        self.book_picker = ttk.Button(toolbar, text='账套 ▾', style='Ghost.TButton',
                                      width=0, command=self.open_book_menu)
        self.book_picker.pack(side='left', padx=(0, 12))
        self.task_buttons = {}
        self.navigation_tooltip.attach(self.book_picker, lambda: '账套 · 追加导入、备份和核对')
        self.task = tk.StringVar(value='查账')
        for label, page in [('查账', 'entries'), ('核查记录', 'marks')]:
            button = ttk.Radiobutton(toolbar, text=label, value=label, variable=self.task,
                style='Segment.TRadiobutton', command=lambda p=page: self._choose_task(p))
            button.pack(side='left', padx=2)
            self.task_buttons[page] = button
        self.record_menu = ttk.Menubutton(toolbar, text='已关注', width=0)
        choices = tk.Menu(self.record_menu, tearoff=False)
        for label, page in [('已关注', 'marks'), ('核查问题', 'issues'), ('AI 线索', 'review')]:
            choices.add_command(label=label, command=lambda p=page: self._choose_task(p))
        self.record_menu.configure(menu=choices)
        self.export_menu = ttk.Menubutton(toolbar, text='导出', width=0)
        menu = tk.Menu(self.export_menu, tearoff=False)
        menu.add_command(label='内部核查底稿 · Markdown…', command=self.export_workpaper)
        menu.add_command(label='复制内部底稿', command=lambda: self.export_workpaper(copy=True))
        menu.add_command(label='对外补充材料清单 · Excel…', command=lambda: self.export_workpaper(external=True))
        menu.add_command(label='关注凭证 · Markdown…', command=lambda: self.export_marks(as_new=True))
        self.export_menu.configure(menu=menu)
        self.integrity_button = ttk.Button(toolbar, command=self.inspect_integrity, width=0, style='Ghost.TButton')
        self.book_name.trace_add('write', lambda *_: self._sync_tasks())

    def _issues_open(self):
        # A pending Tk map event must not reset the active task's label.
        workbench = self.workbench
        if getattr(workbench, 'detached', False):
            return workbench.window.state() != 'withdrawn'
        return workbench.visible and workbench.mode == 'issues'

    def _sync_tasks(self):
        active = self.current_page()
        self.book_picker.configure(text=self.book_name.get() + ' ▾')
        if not self.store:
            self.main_toolbar.pack_forget()
            return
        if not self.main_toolbar.winfo_manager():
            self.main_toolbar.pack(fill='x', before=self.workspace.winfo_children()[1])
        records = active in ('marks', 'review')
        self.task.set('核查记录' if records else '查账')
        if records:
            self.record_menu.configure(text='AI 线索' if active == 'review' else
                                       '核查问题' if self._issues_open() else '已关注')
            self.record_menu.pack(side='left', padx=10)
            self.export_menu.pack(side='right')
        else:
            self.record_menu.pack_forget()
            self.export_menu.pack_forget()

    def _choose_task(self, page):
        if not self.store:
            return
        if page == 'issues':
            self.select_page('marks')
            self.workbench.show()
        else:
            if self._issues_open() and not self.workbench.hide_issues():
                self._sync_tasks()
                return
            self.select_page(page)
            if page == 'marks':
                self.refresh_marks()
        self._sync_tasks()

    def show_book_home(self):
        kinds = {row['kind'] for row in self.store.sources()}
        if 'entry' in kinds:
            self.select_page('accounts' if self.store.setting('home_view', 'detail') == 'summary' else 'entries')
        elif 'balance' in kinds:
            self.select_page('accounts')
        elif kinds:
            self.report_kind.set('balance_sheet' if 'balance_sheet' in kinds else 'income_statement')
            self.switch_report()
            self.select_page('reports')
        else:
            self.select_page('entries')

    def _more_actions(self, menu):
        tables = tk.Menu(menu, tearoff=False)
        for title, page in [('明细账', 'entries'), ('科目总览（余额表）', 'accounts'), ('财务报表', 'reports')]:
            tables.add_command(label=title, command=lambda p=page: self.select_page(p))
        tables.add_separator()
        tables.add_command(label='显示或收起科目树', command=self.toggle_detail_accounts)
        tables.add_command(label='选择显示列…', command=lambda: self._open_columns(self, 'detail'))
        tables.add_command(label='恢复日期顺序', command=self.reset_detail_sort)
        menu.add_cascade(label='切换账表', menu=tables)
        menu.add_command(label='批量选择', command=self.toggle_batch)
        ai = tk.Menu(menu, tearoff=False)
        ai.add_command(label='抽查当前范围…', command=self.begin_review)
        ai.add_command(label='复制所选凭证给 Agent…', command=self.copy_agent_query)
        menu.add_cascade(label='AI 抽查', menu=ai)
        exports = tk.Menu(menu, tearoff=False)
        exports.add_command(label='全部匹配分录 · CSV…', command=self.export_csv)
        exports.add_command(label='所选凭证完整分录 · CSV…', command=lambda: self.export_csv(selected=True))
        menu.add_cascade(label='导出', menu=exports)
        menu.add_command(label='设置…', command=self.open_settings)
        self.detail_menu = menu

    def toggle_batch(self):
        selection = self.detail_selection
        selection.set_batch(not selection.batch)
        self.detail_menu.entryconfigure(1, label='结束批量选择' if selection.batch else '批量选择')
        self.table_fit.schedule()

    def toggle_mark_batch(self):
        selection = self.mark_selection
        selection.set_batch(not selection.batch)
        self.mark_menu.entryconfigure(0, label='结束批量选择' if selection.batch else '批量选择')

    def expand_search(self):
        self.by_voucher = not self.by_voucher
        self.refresh_details()

    def amount_search(self, column):
        query = self.detail_search
        try:
            condition = make_condition(column, 'eq', query)
        except ValueError as exc:
            self.status.set(str(exc))
            return
        self.search.set('')
        self.detail_search = ''
        self.by_voucher = False
        self._set_detail_filter(column, condition)

    def begin_review(self, issue_id=None, *, retry=None):
        if not self.store or not self.workbench.flush():
            return
        if issue_id is not None:
            keys = [r[0] for r in self.store.db.execute(
                'SELECT voucher_key FROM dd_issue_vouchers WHERE issue_id=?', (issue_id,))]
            if not keys or any(r['status'] != '正常' for r in summaries_for_keys(self.store, keys).values()):
                messagebox.showinfo('先核对关联凭证', '请先添加凭证，并复核未匹配或内容变化的关联项。', parent=self)
                return
            scope = dict(selected_keys=keys, origin=f'本问题 · {len(keys)} 张')
        elif retry is not None:
            scope = retry
        else:
            checked = sorted(self.detail_selection.checked)
            if checked:
                scope = dict(selected_keys=checked, origin=f'已勾选 · {len(checked)} 张')
            else:
                if self.search.get().strip() != self.detail_search:
                    self.submit_detail_search()
                scope = {k:v for k,v in self._detail_query_filters().items() if v and k not in ('sort_by', 'descending')}
                scope['origin'] = '当前筛选' if scope else '全账专项科目'
                if self.detail_search:
                    scope['origin'] += f' · “{self.detail_search[:22]}”'
        self.review_panel.configure_request(scope)

    def copy_agent_query(self):
        try:
            text, count = handoff(self.store, self.detail_selection.action_keys())
            if messagebox.askokcancel('复制查账任务', f'将复制 {count} 行分录及原表出处。包括摘要、往来和金额，不含本机路径或笔记。请核对后再交给外部 Agent。',
                                      parent=self, default='cancel'):
                self.clipboard_clear()
                self.clipboard_append(text)
                self.status.set(f'已复制查账任务 · {count} 行，未发送')
        except ValueError as exc:
            messagebox.showinfo('复制查账任务', str(exc), parent=self)

    def export_workpaper(self, issue_id=None, *, external=False, copy=False):
        if not self.store or not self.workbench.flush():
            return
        try:
            if external:
                content, skipped = workpapers.external_rows(self.store, issue_id)
                preview = '\n'.join(f'{title} · {number} · {materials}' for title, _, number, _, materials in content[:4])
                if not messagebox.askokcancel('核对对外材料清单',
                        f'共 {len(content)} 行，另有 {skipped} 条待复核未列入。请确认问题名称和需补材料适合对外提供。\n\n{preview[:550]}',
                        parent=self, default='cancel'):
                    return
            else:
                content = workpapers.internal(self.store, issue_id)
            if copy:
                self.clipboard_clear()
                self.clipboard_append(content)
                self.status.set('已复制内部核查底稿')
                return
            suffix = '.xlsx' if external else '.md'
            title = '补充材料清单' if external else '内部核查底稿'
            target = filedialog.asksaveasfilename(parent=self, title='保存' + title,
                defaultextension=suffix, initialfile=title + suffix, filetypes=[(title, '*'+suffix)])
            if target:
                if Path(target).suffix.lower() != suffix or self.protected_file(target):
                    raise ValueError('请另选导出文件名，不能覆盖账套或原始材料。')
                workpapers.save(target, content)
                self.status.set('已保存 ' + target)
        except Exception as exc:
            messagebox.showinfo('导出核查记录', str(exc), parent=self)

    def protected_file(self, target):
        path = Path(target).resolve()
        return path == self.store.path.resolve() or any(Path(s['original_path']).resolve() == path for s in self.store.sources())

    def backup_book(self):
        if self.store and self.workbench.flush():
            try:
                path = integrity.backup(self.store)
                messagebox.showinfo('已备份账套', str(path), parent=self)
            except (OSError, sqlite3.Error) as exc:
                messagebox.showerror('备份失败', str(exc), parent=self)

    def refresh_integrity(self):
        self.integrity_button.pack_forget()
        if not self.store:
            return
        db = self.store.db
        if self.store.setting('legacy_index') == '1':
            label = '旧账套 · 核对索引'
        elif db.execute('SELECT 1 FROM entries WHERE voucher_pending=1 LIMIT 1').fetchone():
            label = '同号凭证待核'
        else:
            from .detail_filters import VALID_DATE_SQL
            invalid = db.execute(f"SELECT count(*) FROM entries e WHERE NOT coalesce(({VALID_DATE_SQL}),0)").fetchone()[0]
            if not invalid:
                return
            label = f'日期待核 {invalid} 行'
        self.integrity_button.configure(text=label)
        self.integrity_button.pack(side='right', padx=6)

    def inspect_integrity(self):
        if not self.store or not self.workbench.flush():
            return
        from .jev_review import active_job
        if self.import_busy or self.review_panel.preparing or active_job(self.store.path) or self.voucher_windows or self.review_windows:
            messagebox.showinfo('请先结束当前操作', '请关闭凭证和线索详情，并等待导入或审查结束。', parent=self)
            return
        store = self.store
        try:
            path = None
            if store.setting('legacy_index') == '1':
                n = sum(1 for _ in integrity.legacy_repairs(store))
                m, i, b = store.db.execute('SELECT (SELECT count(*) FROM voucher_marks), (SELECT count(*) FROM dd_issue_vouchers), (SELECT count(*) FROM jev_batches)').fetchone()
                if messagebox.askokcancel('更新旧账套索引',
                        f'{n} 行可恢复原科目名或规范日期。将核对同号归属，保留 {m} 条关注及备注、{i} 条问题关联，'
                        f'原有 {b} 个 AI 批次转为历史记录。归属改变时原记录可能显示未匹配，需重新复核。\n\n'
                        '先在同目录备份，可打开备份回退。原 Excel 保持不变。', parent=self, default='cancel'):
                    path = integrity.rebuild(store)
            else:
                first = next(integrity.conflicts(store), None)
                if first:
                    stamp, label, locations = first
                    decision = messagebox.askyesnocancel(label, '\n'.join(locations[:10]) +
                        '\n\n是否分为独立凭证？\n“是”分开，“否”合并成一张，“取消”保留待核。'
                        '\n操作前自动备份。归属改变时请复核原关注及问题关联。', parent=self, default='cancel')
                    if decision is not None:
                        path = integrity.resolve(store, stamp, 'split' if decision else 'merge')
                else:
                    from .detail_filters import VALID_DATE_SQL
                    rows = store.db.execute(f"""SELECT s.filename,s.sheet,e.row_no,e.entry_date FROM entries e
                        JOIN sources s ON s.id=e.source_id WHERE NOT coalesce(({VALID_DATE_SQL}),0) LIMIT 15""")
                    samples = [f"{r[0]} / {r[1]} 第 {r[2]} 行    {r[3] or '空白'}" for r in rows]
                    messagebox.showinfo('日期核对', '下列分录不进入日期筛选（最多显示 15 行）。请核对原表。\n' +
                        '\n'.join(samples) if samples else '未发现待核日期或同号凭证。', parent=self)
            if path:
                self.detail_selection.clear()
                self.mark_selection.clear()
                self.refresh_all()
                self.review_panel.refresh()
                self.refresh_integrity()
                messagebox.showinfo('已更新', f'已保留更新前备份，可直接打开回查。\n{path}', parent=self)
        except Exception as exc:
            messagebox.showerror('未完成核对', str(exc), parent=self)
