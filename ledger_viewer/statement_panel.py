"""Docked financial statements, reading state and links to the active voucher."""
import hashlib
import tkinter as tk
from tkinter import messagebox, ttk

from .statements import Statement
from .statement_paper import StatementPaper


class StatementPanel(ttk.Frame):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.app = host, host.app
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self.top = ttk.Frame(self, padding=(4, 4))
        self.top.grid(row=0, column=0, columnspan=2, sticky='ew')
        self.kinds = {}
        for kind, name in [('balance_sheet', '资产负债表'), ('income_statement', '利润表')]:
            self.kinds[kind] = self.button(self.top, name, lambda k=kind: self.choose(k))
        self.button(self.top, '×', host.hide, 'right', '关闭报表')
        self.expand = self.button(self.top, '放大', self.zoom, 'right', '放大或还原报表')
        self.period_options = tk.Menu(self, tearoff=False)
        self.period_button = self.button(self.top, '期间 ▾', self.period_menu, 'right')
        self.app.navigation_tooltip.attach(self.period_button, self.description)
        self.top.bind('<Configure>', self.fit_toolbar)
        self.locator = ttk.Frame(self, padding=(5, 2))
        self.locator.grid(row=1, column=0, columnspan=2, sticky='ew')
        self.pin = self.button(self.locator, '锁定', self.lock, 'right', '锁定或解锁当前报表项目')
        self.column_button = self.button(self.locator, '金额列', self.cycle, 'right', '切换原表金额列')
        self.parts = [self.button(self.locator, name, lambda i=i: self.jump(i)) for i, name in
                      enumerate(('资产', '负债和所有者权益'))]
        self.caption = ttk.Label(self.locator, style='Hint.TLabel', width=1)
        self.paper = StatementPaper(self, self)
        self.bind("<Configure>", lambda _: self.schedule())
        self.paper.grid(row=2, column=0, sticky='nsew')
        self.scroll = ttk.Scrollbar(self, orient='vertical',
                                    command=lambda *args: self.paper.wheel_scroll.scrollbar(False, *args))
        self.scroll.grid(row=2, column=1, sticky='ns')
        self.paper.configure(yscrollcommand=self.paper.scroll)
        self.footer = ttk.Frame(self, padding=(8, 4))
        self.footer.grid(row=3, column=0, columnspan=2, sticky='ew')
        self.source = self.button(self.footer, '原表', self.show_source, 'right')
        self.analyze = self.button(self.footer, '分析', self.analyze_current, 'right', '查看当前报表的基础指标，仅供参考')
        self.app.navigation_tooltip.attach(self.source, self.description)
        self.summary = ttk.Label(self.footer, style='Hint.TLabel', width=1)
        self.summary.pack(side='left', fill='x', expand=True)
        self.empty = ttk.Frame(self)
        self.missing = ttk.Label(self.empty, wraplength=255, justify='center', anchor='center')
        self.missing.pack(pady=15)
        ttk.Button(self.empty, text='导入报表', command=self.app.import_file, style='Accent.TButton').pack()
        self.button(self.empty, '选择其他期间 ▾', self.period_menu, 'bottom')
        self.job = None
        self.reset()

    def button(self, parent, text, command, side='left', hint=''):
        button = ttk.Button(parent, text=text, command=command, style='Report.Ghost.TButton', width=0)
        button.pack(side=side)
        if hint:
            self.app.navigation_tooltip.attach(button, lambda: hint)
        return button

    def fit_toolbar(self, event):
        compact = event.width < 365 and self.app.controller.font_size > 15
        for kind, button in self.kinds.items():
            button.configure(text='资产负债' if compact and kind == 'balance_sheet' else self.app.report_labels[kind])
        self.expand.configure(text=('↙' if self.full else '↗') if compact else ('还原' if self.full else '放大'))

    @property
    def visible(self):
        return self.host.visible and self.host.mode == 'statement'

    def reset(self):
        self.paper.wheel_scroll.cancel()
        if self.job:
            self.after_cancel(self.job)
            self.job = None
        self.kind = 'balance_sheet'
        self.docs = {}
        self.doc = self.focus_item = self.locked = self.active = None
        self.minor = set()
        self.account_keys = ()
        self.full = False
        self.pending_reveal = None
        self.width = 0
        self.column = 0
        self.positions = {}
        self.period = ''
        self.book = None
        self.opened = False
        self.source_id = None
        self.period_options.delete(0, 'end')
        self.paper.delete('all')
        self.paper.drawn_key = None
        self.paper.boxes.clear()
        self.paper.headings = []
        self.summary.configure(text='')
        self.source.configure(text='原表')

    def refresh(self):
        store = self.app.store
        if not store:
            self.reset()
            return
        self.remember()
        book = hashlib.sha256(str(store.path.resolve()).encode()).hexdigest()
        if self.book != book:
            self.reset()
            self.book = book
            state = self.app.controller.preferences.get('statements', {}).get(book, {})
            if state.get('kind') in self.kinds:
                self.kind = state['kind']
            self.source_id = state.get('source')
            self.width = state.get('width', 0)
            self.positions = state.get('positions', {}).copy()
            self.period = state.get('period', '')
            self.column = state.get('column', 0)
        self.docs = {r['id']: Statement(store, r) for r in store.sources() if r['kind'] in self.kinds}
        companies = {doc.company for doc in self.docs.values() if doc.company}
        company = next(iter(companies)) if len(companies) == 1 else '多家编制单位' if companies else ''
        periods = list(self.app.period_options)
        coverage = ' — '.join(dict.fromkeys((periods[0], periods[-1]))) if periods else ''
        self.app.book_context.set('   /   '.join(filter(None, (getattr(self.app,'group_company','') or company, store.path.stem, coverage))))
        if not self.period and self.source_id not in self.docs:
            preferred = [doc for doc in self.docs.values() if doc.kind == self.kind] or list(self.docs.values())
            self.period = max((doc.period.key for doc in preferred), key=period_order, default='')
        self.select_source(self.source_id)

    def select_source(self, source_id=None):
        matches = [i for i, doc in self.docs.items() if doc.kind == self.kind and doc.period.key == self.period]
        self.source_id = source_id if source_id in matches else matches[-1] if matches else None
        self.doc = self.docs.get(self.source_id)
        self.pending_reveal = None
        if not self.doc or (self.locked and self.locked[:2] != (self.kind, self.source_id)):
            self.locked = None
        self.focus_item = None
        self.minor = set()
        if self.visible:
            self.display()

    def remember(self):
        if self.doc and self.paper.boxes and self.paper.drawn_key == self.page_key() and not self.job:
            self.positions[self.page_key()] = self.paper.yview()[0]

    def page_key(self):
        return f'{self.source_id}/{int(self.full)}'

    def save(self):
        if self.book and self.opened:
            self.remember()
            state = dict(kind=self.kind, source=self.source_id, width=self.width, period=self.period,
                         positions=self.positions.copy(), column=self.column)
            states = self.app.controller.preferences.setdefault('statements', {})
            if states.get(self.book) != state:
                states[self.book] = state
                self.app.controller._save_preferences()

    def choose(self, kind, period=None, source_id=None):
        if kind == self.kind and period is None:
            return
        self.remember()
        self.kind = kind
        if period is not None:
            self.period = period
        self.column = 0
        self.locked = None
        self.select_source(source_id)

    def period_menu(self):
        menu = self.period_options
        menu.delete(0, 'end')
        periods = {d.period.key for d in self.docs.values()} | {
            f'{p[0]}-{int(p[1]):02}' for p in self.app.period_options.values() if all(x.isdigit() for x in p)}
        for period in sorted(periods, key=period_order, reverse=True):
            options = [doc for doc in self.docs.values() if doc.period.key == period and doc.kind == self.kind]
            for doc in options or [None]:
                label = (f"{doc.period.label}  ·  {doc.source['filename']} / {doc.source['sheet']}"
                         if doc else (period or '期间未注明') + '  ·  未导入')
                source_id = doc.source['id'] if doc else None
                menu.add_command(label=label, command=lambda p=period, i=source_id: self.choose(self.kind, p, i))
        menu.add_separator()
        menu.add_command(label='追加导入报表…', command=self.app.import_file)
        try:
            menu.tk_popup(self.period_button.winfo_rootx(),
                          self.period_button.winfo_rooty() + self.period_button.winfo_height())
        finally:
            menu.grab_release()

    def zoom(self):
        self.remember()
        self.full = not self.full
        self.expand.configure(text='还原' if self.full else '放大')
        self.host.layout()
        self.schedule()

    def display(self):
        self.paper.wheel_scroll.cancel()
        self.opened = True
        for kind, button in self.kinds.items():
            button.state(['selected' if kind == self.kind else '!selected'])
        self.expand.configure(text='还原' if self.full else '放大')
        self.period_button.configure(text=(self.period or '期间') + ' ▾')
        if not self.doc:
            self.paper.delete('all')
            self.paper.boxes.clear()
            self.paper.headings = []
            for widget in (self.footer, self.locator, self.paper, self.scroll):
                widget.grid_remove()
            self.empty.grid(row=2, column=0, columnspan=2)
            self.missing.configure(text=f'本公司未导入{self.period or "该期"}{self.app.report_labels[self.kind]}')
            return
        self.empty.grid_remove()
        for widget in (self.footer, self.locator, self.paper, self.scroll):
            widget.grid()
        if not hasattr(self.doc, 'links'):
            self.doc.load(self.app.store)
        if self.locked not in self.doc.links:
            self.locked = None
        linked = getattr(self.app, '_linked_report', None)
        if not self.account_keys and linked and linked[0] in self.doc.links and not self.locked:
            self.mark(linked[0], set())
        else:
            self.highlight(False)
        self.schedule()

    def schedule(self):
        if self.visible and self.doc and not self.job:
            # Let the grid settle before measuring columns, including during sash drags.
            self.job = self.after(12, self.draw)

    def draw(self):
        self.job = None
        if not self.visible or not self.doc or self.paper.winfo_width() < 100:
            return
        self.paper.draw(self.doc, self.full, self.column)
        self.paper.drawn_key = self.page_key()
        self.paper.yview_moveto(self.positions.get(self.page_key(), 0))
        if self.pending_reveal:
            self.paper.reveal(self.pending_reveal)
            self.pending_reveal = None
        self.paper.scroll(*self.paper.yview())

    def set_columns(self, doc, selected, dual):
        self.caption.pack_forget()
        for part in self.parts:
            part.pack_forget()
        for side, fields in doc.columns.items():
            if len(fields) > len(selected[side]):
                label = doc.label(fields[selected[side][0]])
                self.column_button.configure(text=(label if len(label) <= 6 else '金额列') + ' ⇄')
                self.column_button.pack(side='right')
                break
        else:
            self.column_button.pack_forget()
        if len(doc.sections) == 2 and not dual:
            self.parts[1].configure(text='负债及权益' if self.winfo_width() < 390 else '负债和所有者权益')
            for part in self.parts:
                part.pack(side='left')
        else:
            self.caption.configure(text=doc.period.label)
            self.caption.pack(fill='x', expand=True)

    def cycle(self):
        self.remember()
        self.column += 1
        self.schedule()

    def jump(self, index):
        self.paper.wheel_scroll.cancel()
        if index < len(self.paper.anchors):
            self.paper.yview_moveto(self.paper.anchors[index] / self.paper.extent)

    def mark_section(self, index):
        for i, part in enumerate(self.parts):
            part.state(['selected' if i == index else '!selected'])

    def lock(self):
        self.locked = None if self.locked else self.focus_item
        self.highlight(False)

    def follow(self, keys, window=None, scroll=True):
        changed = self.active is not window or self.account_keys != tuple(keys)
        self.account_keys, self.active = tuple(keys), window
        if not changed and window:
            return
        if self.visible and self.doc and not self.locked:
            self.highlight(scroll)

    def highlight(self, scroll):
        matches = list(filter(None, map(self.doc.match, self.account_keys)))
        focus = self.locked or next(iter(matches), None)
        self.mark(focus, set(matches[1:]) - {focus} if not self.locked else set())
        if scroll and focus:
            self.paper.reveal(focus)

    def mark(self, focus, minor):
        old = self.minor | {self.focus_item}
        self.focus_item, self.minor = focus, minor
        self.paper.paint(old | minor | {focus})
        self.pin.configure(text='解锁' if self.locked else '锁定', state='normal' if focus else 'disabled')
        self.pin.state(['selected' if self.locked else '!selected'])
        label = ('已锁定 · ' if self.locked else '') + focus[-1] if focus else '选择项目查看明细'
        self.summary.configure(text=label)
        cell = self.doc.cell(focus[3] + '_item', focus[2]) + ' · ' if focus else ''
        self.source.configure(text=cell + '原表 ↗')

    def description(self):
        if not self.doc:
            return '选择期间或导入报表'
        doc = self.doc
        parts = [f"{doc.source['filename']} / {doc.source['sheet']}", *doc.title_rows]
        if self.focus_item:
            _, _, row, side, _ = self.focus_item
            for field in [side + '_item', *doc.columns[side]]:
                parts.append(f'{doc.label(field)}  {doc.cell(field, row)}')
        return '\n'.join(parts)

    def analyze_current(self):
        from .group_ui import guard

        guard(self, self.app.analyze_report)(self.source_id)

    def show_source(self):
        app = self.app
        kind = self.kind
        item = self.focus_item
        if not self.host.hide():
            return
        app.report_kind.set(kind)
        app.report_source[kind].set(next(k for k, v in app.report_options[kind].items() if v == self.source_id))
        app.refresh_report(kind)
        app.switch_report()
        app.select_page('reports')
        if item:
            view = app.report_views[kind]
            row = str(item[2])
            view.selection_set(row)
            view.focus(row)
            view.see(row)
            view.xview_moveto(1 if item[3] == 'right' else 0)

    def drill(self, identity):
        from .ui import ReportAccountsDialog
        if not self.doc or identity not in self.doc.links or not self.host.flush():
            return
        doc = self.doc
        keys, basis = doc.links[identity]
        if not doc.accounts:
            messagebox.showinfo('还没有明细账', '请先追加导入同一主体的序时账或明细账。', parent=self.app)
            return
        period = doc.period
        if not period.start and not messagebox.askokcancel('确认查询期间', '原表期间不明确，查看全部期间的发生额？',
                                                           parent=self.app, default='cancel'):
            return

        def apply(chosen):
            if doc is self.doc:
                self.app._report_scope(identity, doc.accounts, chosen,
                                       basis if set(chosen) == set(keys) and basis else '本次选择',
                                       panel=self, period=period)

        if len(keys) == 1 and basis:
            apply(keys)
        else:
            ordered = sorted(doc.accounts, key=lambda a: a['key'] not in keys)
            ReportAccountsDialog(self.app, identity[-1], ordered, keys, apply, basis=basis or '未确定映射')

    def snapshot(self):
        self.remember()
        windows = [w for w in self.app.voucher_windows if w.winfo_exists() and not getattr(w, 'suspended', False)]
        return dict(kind=self.kind, period=self.period, source=self.source_id, full=self.full,
                    position=self.positions.get(self.page_key(), 0), column=self.column, locked=self.locked,
                    focus=self.focus_item, minor=self.minor, keys=self.account_keys, active=self.active, windows=windows)

    def begin_drill(self, identity):
        for window in self.app.voucher_windows:
            if window.winfo_exists() and not getattr(window, 'suspended', False):
                window.suspended = True
                window.withdraw()
        self.active = self.locked = None
        self.account_keys = ()
        if self.full:
            self.zoom()
        self.mark(identity, set())
        self.pending_reveal = identity
        self.schedule()

    def restore(self, state):
        self.remember()
        self.kind, self.period, self.full = state['kind'], state['period'], state['full']
        self.column, self.locked = state['column'], state['locked']
        self.active, self.account_keys = state['active'], state['keys']
        self.select_source(state['source'])
        self.positions[self.page_key()] = state['position']
        self.host.show_statement()
        if self.doc and state['focus'] in self.doc.links:
            self.mark(state['focus'], state['minor'])

    def resume(self, state):
        for window in state['windows']:
            if window.winfo_exists():
                window.suspended = False
                window.deiconify()
        if state['active'] and state['active'].winfo_exists():
            state['active'].lift()


def period_order(key):
    return tuple(map(int, key.split('-'))) if key else ()
