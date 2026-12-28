"""Desktop project navigation. A project owns links, never ledger connections."""

import json
import sqlite3
import tkinter as tk
from collections import defaultdict
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .detail_filters import EntryCondition
from .group_drag import CompanyDrag
from .group_project import Project, inspect_book, verify_book
from .store import LedgerStore


def guard(owner, command):
    def run(*args):
        try:
            return command(*args)
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, IndexError) as exc:
            messagebox.showerror('请核对', str(exc), parent=owner if owner.winfo_exists() else None)

    return run


def window(parent, title, size='820x510', modal=True):
    win = tk.Toplevel(parent)
    win.title(title)
    win.transient(parent)
    win.geometry(size)
    if modal:
        prior = parent.grab_current()
        win.grab_set()
        if prior:
            win.bind('<Destroy>', lambda e: prior.grab_set() if e.widget is win and prior.winfo_exists() else None)
    return win


def bar(parent, bottom=False):
    frame = ttk.Frame(parent, padding=(8, 5))
    frame.pack(fill='x', side='bottom' if bottom else 'top')
    return frame


def action(parent, label, command, primary=False):
    button = ttk.Button(
        parent,
        text=label,
        width=0,
        command=guard(parent, command),
        style='Accent.TButton' if primary else 'Quiet.TButton',
    )
    button.pack(side='left', padx=3)
    return button


def table(parent, headings, height=8):
    frame = ttk.Frame(parent, padding=6)
    frame.pack(fill='both', expand=True)
    view = ttk.Treeview(frame, columns=list(range(len(headings))), show='headings', height=height)
    for i, (name, width) in enumerate(headings):
        view.heading(i, text=name)
        view.column(i, width=width, minwidth=width, anchor='w')
    for orient, side, fill in [('horizontal', 'bottom', 'x'), ('vertical', 'right', 'y')]:
        axis = fill + 'view'
        scroll = ttk.Scrollbar(frame, orient=orient, command=getattr(view, axis))
        view.configure(**{fill + 'scrollcommand': scroll.set})
        scroll.pack(side=side, fill=fill)
    view.pack(fill='both', expand=True)
    return view


def choose(parent, title, labels):
    if not labels:
        raise ValueError('没有可选记录')
    win = window(parent, title, '540x310')
    result = []
    view = table(win, [(title, 470)])
    for key, label in labels.items():
        view.insert('', 'end', iid=str(key), values=(label,))

    def select(event=None):
        if view.selection():
            result.append(view.selection()[0])
            win.destroy()

    view.bind('<Double-1>', select)
    action(bar(win), '选择', select, True)
    win.wait_window()
    return result[0] if result else None


def position(app):
    view = app.detail_view
    return dict(
        account=app.account,
        title=app.account_label.get(),
        descendants=app.include_descendants,
        search=app.detail_search,
        conditions=list(app.detail_conditions.values()),
        start=app.period_from.get(),
        end=app.period_to.get(),
        offset=app.detail_offset,
        by_voucher=app.by_voucher,
        sort=app.detail_sort,
        desc=app.detail_descending,
        x=view.xview()[0],
        y=view.yview()[0],
        row=next(iter(view.selection()), ''),
        checked=list(app.detail_selection.checked),
        revision=app.store.setting('data_revision'),
    )


def restore(app, state):
    if state['revision'] != app.store.setting('data_revision'):
        raise ValueError('账套数据已变化，原位置需复核')
    app.account = state['account']
    app.account_label.set(state['title'])
    app.include_descendants = state['descendants']
    app.search.set(state['search'])
    app.detail_search = state['search']
    app.detail_conditions = {k: EntryCondition(k, op, tuple(values)) for k, op, values in state['conditions']}
    app.period_from.set(state['start'])
    app.period_to.set(state['end'])
    app.by_voucher = state['by_voucher']
    app.detail_sort, app.detail_descending = state['sort'], state['desc']
    app._detail_scope = json.dumps(app._detail_query_filters(), sort_keys=True)
    app.detail_offset = state['offset']
    app._back_position = dict(state, page='entries', panel=None, view=app.detail_view)
    app.select_page('entries')
    app.refresh_details()


def switch(app, book, company, separate=False):
    from .jev_review import active_job

    if app.import_busy or app.review_panel.preparing or (app.store and active_job(app.store.path)):
        raise ValueError('当前正在导入或审查，请完成后切换')
    if not app.workbench.flush():
        return
    current = verify_book(book)
    path = Path(current['path'])
    existing = app.controller.book_windows.get(path)
    if existing and existing.winfo_exists():
        if existing.import_busy or (current['uid'] and existing.store.setting('book_uid') != current['uid']):
            raise ValueError('目标正在写入或已被替换，请核对后再试')
        existing.deiconify()
        existing.lift()
        existing.focus_force()
        return existing
    ready = LedgerStore(path, existing_only=True)
    try:
        if current['uid'] and ready.setting('book_uid') != current['uid']:
            raise ValueError('账套已更换，请重新定位')
        target = app.controller.new_window() if separate else app
        if target.store:
            state = position(target)
            active = target.workbench.statement.active
            if active not in target.voucher_windows:
                active = next((v for v in target.voucher_windows if v.winfo_exists()), None)
            if active and active.winfo_exists():
                state['voucher'] = (active.voucher_entry_id, active.voucher_key)
            target.group_positions[target.store.setting('book_uid')] = state
            target.close_book()
            if target.store:
                return
        target.group_company = company
        target._use_book(path, prepared=ready)
        app.controller.book_windows[path] = target
        ready = None
        target.title(f'DudLedger · {company} · {path.name}')
        state = target.group_positions.get(target.store.setting('book_uid'))
        if state and state['revision'] == target.store.setting('data_revision'):
            restore(target, state)
            if state.get('voucher'):
                from .voucher_notes import voucher_key

                entry, key = state['voucher']
                row = target.store.entry(entry)
                if row and voucher_key(row) == key:
                    target.open_voucher(entry_id=entry)
        return target
    finally:
        if ready is not None:
            ready.close()


def create_project(owner):
    path = filedialog.asksaveasfilename(
        parent=owner, title='保存集团项目', initialfile='集团项目.dudgroup',
        defaultextension='.dudgroup', filetypes=[('集团项目', '*.dudgroup')]
    )
    if not path:
        return
    if Path(path).exists():
        raise ValueError('文件已存在，请换一个项目名称，或用「打开」继续编辑')
    return Project(path, True)


class StructureTools:
    """The same add, move and undo operations in both group views."""

    def __init__(self, panel, manager=None):
        self.panel, self.manager = panel, manager
        self.owner = manager.win if manager else panel
        line = bar(self.owner)
        ttk.Label(line, text='公司名称').pack(side='left', padx=(0, 5))
        self.entry = ttk.Entry(line, width=10)
        self.entry.bind('<Return>', guard(line, self.add))
        add = action(line, '添加', self.add, True)
        self.entry.pack(side='left', fill='x', expand=True, before=add)
        if manager:
            action(line, '粘贴名单', manager.paste)
        tips = bar(self.owner)
        if manager:
            self.undo_button = action(line, '撤销拖动', self.undo)
        else:
            self.filter_bar = bar(panel)
            ttk.Label(self.filter_bar, text='搜索').pack(side='left', padx=(0, 5))
            self.find = ttk.Entry(self.filter_bar, textvariable=panel.search, width=10)
            self.find.pack(side='left', fill='x', expand=True)
            self.undo_button = action(self.filter_bar, '撤销拖动', self.undo)
        help_text = ('点名称导账或查账，点其他列选中。拖到另一家公司，选择上层股东、子公司或分公司。'
                     if manager else '点名称导账或查账，拖动设置关系')
        self.hint = ttk.Label(tips, text=help_text, style='Hint.TLabel', width=1)
        self.hint.pack(side='left', fill='x', expand=True, padx=3)

    def connect(self, view, rows):
        self.view, self.rows = view, rows
        self.drag = CompanyDrag(
            view, self.hint, rows, lambda cid: self.panel.project.companies[cid]['name'],
            guard(self.owner, lambda cid: self.panel.activate(cid=cid, manager=self.manager)),
            guard(self.owner, self.move), names_only=bool(self.manager),
        )
        self.reset()

    def reset(self):
        self.drag.cancel()
        prior = self.panel.last_move
        p = self.panel.project
        enabled = prior and p and prior[0] == p.id and prior[2] == p.edges
        self.undo_button.configure(state='normal' if enabled else 'disabled')

    def refresh(self, cid, parent=None):
        if self.panel.search.get():
            self.panel.search.set('')
        if self.manager:
            self.manager.refresh()
        else:
            self.panel.refresh()
        for item, (key, _, edge) in self.rows.items():
            if key == cid and (not parent or edge.get('parent') == parent):
                self.view.selection_set(item)
                self.view.focus(item)
                self.view.see(item)
                break

    def add(self, event=None):
        p = self.panel.project
        rows = company_rows(self.entry.get(), p.companies.values() if p else ())
        if not rows:
            raise ValueError('请填写公司名称')
        if not p:
            p = create_project(self.owner)
            if not p:
                return
        added = []
        try:
            for row in rows:
                added.append(p.company(*row))
            p.save()
        except Exception:
            for cid in added:
                del p.companies[cid]
            raise
        if not self.panel.project:
            self.panel.show(p)
        self.refresh(added[-1])
        self.entry.delete(0, 'end')
        self.entry.focus_set()

    def save_structure(self, before, history_length):
        p = self.panel.project
        try:
            p.save()
        except Exception:
            p.edges[:] = before
            del p.data['history'][history_length:]
            raise

    def move(self, cid, target, role, edge):
        p = self.panel.project
        before, length = p.edges.copy(), len(p.data['history'])
        if not p.place_company(cid, target, role, edge):
            return
        self.save_structure(before, length)
        self.panel.last_move = p.id, before, p.edges.copy(), cid
        if role == '上层股东':
            self.refresh(target, cid)
        else:
            self.refresh(cid, target)

    def undo(self):
        p = self.panel.project
        pid, before, after, cid = self.panel.last_move
        if p.id != pid or p.edges != after:
            raise ValueError('关系已变化，无法撤销上次拖动')
        history = p.data['history']
        length = len(history)
        history.extend(e for e in after if e not in before)
        p.edges[:] = before
        self.save_structure(after, length)
        self.panel.last_move = None
        self.refresh(cid)


class GroupPanel(ttk.Frame):
    def __init__(self, workbench):
        super().__init__(workbench, padding=(5, 6))
        self.app = workbench.app
        self.workbench = workbench
        self.project = None
        self.last_move = None
        self.previous = None
        self.search = tk.StringVar()
        self.search.trace_add('write', lambda *_: self.refresh())
        top = bar(self)
        self.caption = ttk.Label(top, text='集团项目', style='Title.TLabel', width=1)
        self.caption.pack(side='left', fill='x', expand=True)
        action(top, '管理架构', self.manage)
        action(top, '×', workbench.hide)
        pairs = bar(self)
        action(pairs, '新建集团', lambda: self.open(True))
        action(pairs, '打开', self.open)
        action(pairs, '双边核对', self.compare)
        self.back = ttk.Button(self, style='Ghost.TButton', command=guard(self, self.go_back))
        self.tools = StructureTools(self)
        self.view = ttk.Treeview(self, show='tree', selectmode='browse')
        self.view.column('#0', width=300)
        self.occurrences = {}
        self.tools.connect(self.view, self.occurrences)
        self.view.bind('<Button-2>', guard(self, self.popup))
        self.view.bind('<Button-3>', guard(self, self.popup))
        tools = bar(self, True)
        action(tools, '新窗口对照', lambda: self.activate(True))
        action(tools, '关联旧账', self.attach)
        action(tools, '导账', self.start_import)
        for orient, side, fill in [('horizontal', 'bottom', 'x'), ('vertical', 'right', 'y')]:
            scroll = ttk.Scrollbar(self, orient=orient, command=getattr(self.view, fill + 'view'))
            self.view.configure(**{fill + 'scrollcommand': scroll.set})
            scroll.pack(side=side, fill=fill)
        self.view.pack(fill='both', expand=True)
        self.nodes = {}

    def show(self, project=None):
        wb = self.workbench
        if not wb.flush():
            return
        if project:
            if not self.project or self.project.id != project.id:
                self.previous = None
                self.last_move = None
            self.project = project
        elif self.project:
            self.project = Project(self.project.path)
        self.refresh()
        wb.mode, wb.visible = 'group', True
        self.app._resize_workspace()

    def open(self, create=False):
        if create:
            return company_form(self)
        path = filedialog.askopenfilename(
            parent=self.app, title='打开集团项目', filetypes=[('集团项目', '*.dudgroup')]
        )
        if path:
            self.search.set('')
            self.show(Project(path))

    def refresh(self):
        self.view.delete(*self.view.get_children())
        self.nodes.clear()
        self.occurrences.clear()
        self.tools.reset()
        p = self.project
        if not p:
            self.view.insert('', 'end', text='输入公司名称按回车，或新建集团粘贴名单')
            return
        self.caption.configure(text=p.path.stem)
        self.back.pack_forget()
        if (
            self.previous in p.books
            and self.app.store
            and p.books[self.previous]['uid'] != self.app.store.setting('book_uid')
        ):
            prior = p.books[self.previous]
            self.back.configure(text='‹ 返回 ' + p.companies[prior['company']]['name'] + ' · ' + prior['name'])
            self.back.pack(fill='x', before=self.tools.filter_bar, padx=8)
        parents = {}
        column_width = 220
        measure = self.app.controller.font_body.measure
        query = self.search.get().strip().lower()
        for cid, chain, edge, cycle in p.tree():
            c = p.companies[cid]
            if query and query not in ' '.join([c['name'], c['code'], *c['aliases']]).lower():
                continue
            books = self.books(cid)
            years = sorted({m[:4] for b in books.values() for m in b['periods']})
            status = '、'.join(years) or ('已关联' if books else '未导账')
            if books and any(not {'balance_sheet', 'income_statement'} <= set(b['kinds']) for b in books.values()):
                status += ' · 缺表'
            if not c['included']:
                status = '范围外'
            role = {'子公司': '子公司 · ', '分支': '分公司 · '}.get(edge.get('kind'), '')
            label = ('↻ ' if cycle else '') + role + c['name']
            text = label + '   ' + status
            column_width = max(column_width, measure(text) + 20 * len(chain) + 36)
            item = self.view.insert(parents.get(chain, ''), 'end', text=text, open=True)
            parents[(*chain, cid)] = item
            self.nodes[item] = cid
            self.occurrences[item] = (cid, chain, edge)
        self.view.column('#0', minwidth=column_width, width=column_width)

    def books(self, cid):
        return {k: b for k, b in self.project.books.items() if b['company'] == cid}

    def selected(self):
        cid = self.nodes.get(next(iter(self.view.selection()), ''))
        if not cid:
            raise ValueError('请先在集团树中选择公司')
        return cid

    def popup(self, event):
        iid = self.view.identify_row(event.y)
        if iid not in self.nodes:
            return
        self.view.selection_set(iid)
        menu = tk.Menu(self, tearoff=False)
        for label, func in [
            ('新窗口对照', lambda: self.activate(True)),
            ('关联旧账', self.attach),
            ('重新定位', lambda: self.attach(relocate=True)),
            ('导账', self.start_import),
        ]:
            menu.add_command(label=label, command=guard(self, func))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def pick_book(self, cid):
        books = self.books(cid)
        if not books:
            return
        if len(books) == 1:
            return next(iter(books))
        year = self.app.period_from.get()[:4]
        if not year.isdigit() and self.app.store:
            years = {y for y, _ in self.app.store.periods()}
            year = next(iter(years)) if len(years) == 1 else ''
        if year.isdigit():
            same = {k: b for k, b in books.items() if any(m.startswith(year) for m in b['periods'])}
            if not same and not messagebox.askokcancel(
                '未找到同年度', f'未找到 {year} 年账，仍要打开其他期间？', parent=self.app
            ):
                return
            books = same or books
        if len(books) == 1:
            return next(iter(books))
        return choose(
            self.app,
            '选择账套',
            {k: b['path'] + '  ' + '、'.join(sorted({m[:4] for m in b['periods']})) for k, b in books.items()},
        )

    def go_back(self):
        if self.previous in self.project.books:
            self.activate(cid=self.project.books[self.previous]['company'], bid=self.previous)

    def activate(self, separate=False, cid=None, bid=None, manager=None):
        cid = cid or self.selected()
        p = self.project
        company = p.companies[cid]
        if not company['included']:
            raise ValueError('该主体尚未纳入项目，请在管理架构确认')
        if not self.books(cid):
            win = window(manager.win if manager else self.app, '公司账套', '490x195')
            ttk.Label(bar(win), text=company['name'], style='Title.TLabel', wraplength=435).pack(anchor='w')
            ttk.Label(bar(win), text='尚未导账。可以导入 Excel / CSV，也可以以后再导。').pack(anchor='w')
            buttons = bar(win, True)

            def proceed(command):
                win.destroy()
                if manager:
                    manager.win.destroy()
                guard(self, command)(cid)

            action(buttons, '导账', lambda: proceed(self.start_import), True)
            action(buttons, '关联已有账套', lambda: proceed(self.attach))
            action(buttons, '暂不导账', win.destroy)
            return
        if manager:
            manager.win.destroy()
        bid = bid or self.pick_book(cid)
        if not bid:
            return
        old = next(
            (
                k
                for k, v in p.books.items()
                if self.app.store
                and v['path'] == str(self.app.store.path.resolve())
                and v['uid'] == self.app.store.setting('book_uid')
            ),
            None,
        )
        target = switch(self.app, p.books[bid], company['name'], separate)
        if target is self.app and old and old != bid:
            self.previous = old
        if target:
            target.group_company = company['name']
            target.title(f'DudLedger · {company["name"]} · {target.store.path.name}')
            target.workbench.statement.refresh()
            info = dict(inspect_book(target.store.path), company=cid)
            if p.books[bid] != info:
                p.books[bid] = info
                p.save()
            target.workbench.group.show(p)
            for item, key in target.workbench.group.nodes.items():
                if key == cid:
                    target.workbench.group.view.selection_set(item)
                    target.workbench.group.view.see(item)
                    break
        return target

    def attach(self, cid=None, relocate=False):
        cid = cid or self.selected()
        bid = choose(self.app, '重新定位', {k: b['path'] for k, b in self.books(cid).items()}) if relocate else None
        if relocate and not bid:
            return
        path = filedialog.askopenfilename(
            parent=self.app, title=self.project.companies[cid]['name'], filetypes=[('已有账套', '*.sqlite *.db')]
        )
        if path:
            self.project.bind(cid, path, bid)
            self.project.save()
            self.refresh()

    def start_import(self, cid=None, paths=None):
        cid = cid or self.selected()
        company = self.project.companies[cid]
        if not company['included']:
            raise ValueError('请先确认纳入项目范围')
        new = True
        if self.books(cid):
            new = messagebox.askyesnocancel(
                company['name'], '是 → 新建账套，否 → 追加至已有账套。', parent=self.app
            )
            if new is None:
                return
        if not paths:
            paths = filedialog.askopenfilenames(
                parent=self.app,
                title='导入至 ' + company['name'],
                filetypes=[('账簿', '*.xlsx *.xlsm *.xls *.csv')],
            )
        if not paths:
            return
        target = self.app
        if new and target.store:
            target = target.controller.new_window()
        if not new:
            target = self.activate(cid=cid)
        if not target or target.import_busy:
            return
        from .ui import BatchImportDialog

        target.group_company = company['name']
        panel = target.workbench.group
        panel.project = self.project
        regular, auxiliary = [], []
        for path in map(Path, paths):
            (auxiliary if any(v in path.stem for v in ('逐户余额', '辅助余额', '往来余额')) else regular).append(
                path
            )
        if regular:
            dialog = BatchImportDialog(target, regular)
            if dialog.winfo_exists():
                target.wait_window(dialog)
        elif not target.store:
            target.new_book()
        if target.store:
            from .analysis_ui import import_aux

            for path in auxiliary:
                dialog = import_aux(target, path, follow=False)
                if dialog:
                    target.wait_window(dialog)
        if target.store and target.store.sources():
            if new:
                self.project.bind(cid, target.store.path)
            panel.sync(target.store)
            panel.show(self.project)
            self.refresh()
        elif target is not self.app and not target.store:
            target._close()
        elif not target.store:
            target.group_company = ''

    def sync(self, store):
        if self.project:
            for b in self.project.books.values():
                if b['path'] == str(store.path.resolve()) and b['uid'] == store.setting('book_uid'):
                    b.update(inspect_book(store.path))
                    templates = self.project.data.setdefault('templates', [])
                    for candidate in store.template_candidates():
                        # Only structural signatures and column numbers cross company boundaries.
                        if candidate not in templates:
                            templates.insert(0, candidate)
                    del templates[100:]
                    self.project.save()
                    self.refresh()
                    break

    def compare(self):
        from .analysis_ui import compare

        compare(self)

    def manage(self):
        if not self.project:
            return self.open(True)
        Manager(self)


def company_labels(project, ids):
    return ['  '.join(filter(None, (project.companies[k]['name'], project.companies[k]['code']))) for k in ids]


def company_rows(text, existing=()):
    names = {c['name'] for c in existing}
    codes = {c['code'] for c in existing if c['code']}
    rows = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        parts = [v.strip() for v in line.split('\t')]
        if len(parts) > 2 or not parts[0]:
            raise ValueError(f'第 {n} 行请填写公司名称，可在第二列填写信用代码')
        if not rows and parts[0] in ('公司名称', '企业名称', '公司全称') and (
            len(parts) == 1 or parts[1] in ('信用代码', '统一社会信用代码')
        ):
            continue
        name, code = parts[0], parts[1].upper() if len(parts) == 2 else ''
        if name in names or code in codes:
            raise ValueError(f'第 {n} 行「{name}」名称或信用代码重复，请核对。已有公司可直接设置关系。')
        names.add(name)
        if code:
            codes.add(code)
        rows.append((name, code))
    return rows


def company_form(panel, manager=None):
    win = window(manager.win if manager else panel.app, '添加公司名单' if manager else '新建集团', '600x420')
    ttk.Label(bar(win), text='公司名单', style='Title.TLabel').pack(anchor='w')
    ttk.Label(win, text='每行一个公司名称，无需导账。也可从 Excel 粘贴名称和信用代码两列。', wraplength=565).pack(anchor='w', padx=10)
    controls = bar(win, True)
    body = ttk.Frame(win, padding=(10, 6))
    body.pack(fill='both', expand=True)
    box = tk.Text(body, height=7, wrap='char', undo=True)
    scrollbar = ttk.Scrollbar(body, command=box.yview)
    scrollbar.pack(side='right', fill='y')
    box.configure(yscrollcommand=scrollbar.set)
    box.pack(fill='both', expand=True)
    ttk.Label(bar(win), text='上级公司（选填）', style='Title.TLabel').pack(anchor='w')
    if manager:
        ids = list(manager.p.companies)
        parent = ttk.Combobox(win, state='readonly', values=['不设上级', *company_labels(manager.p, ids)])
        parent.current(0)
    else:
        parent = ttk.Entry(win)
    parent.pack(fill='x', padx=10)
    ttk.Label(bar(win), text='留空可在建好后拖动调整。填写上级后，名单中的公司会列为其直接投资企业。', wraplength=565).pack(anchor='w')
    box.focus_set()

    def save():
        name = parent.get().strip() if not manager else ''
        existing = manager.p.companies.values() if manager else [{'name': name, 'code': ''}]
        rows = company_rows(box.get('1.0', 'end'), existing)
        if not name and not rows:
            raise ValueError('请填写公司名称')
        if manager:
            project = manager.p
            index = parent.current()
            root = ids[index - 1] if index > 0 else None
        else:
            project = create_project(win)
            if not project:
                return
            root = project.company(name) if name else None
        for row in rows:
            child = project.company(*row)
            if root:
                project.relate(root, child)
        if manager:
            manager.save()
        else:
            project.save()
            panel.search.set('')
            panel.show(project)
        win.destroy()

    action(controls, '添加名单' if manager else '创建集团', save, True)
    action(controls, '取消', win.destroy)
    return win


class Manager:
    def __init__(self, panel):
        self.panel, self.p = panel, panel.project
        self.win = window(panel.app, '管理架构 · ' + self.p.path.stem, '950x550')
        self.tools = StructureTools(panel, self)
        top = bar(self.win)
        action(top, '修改公司', lambda: self.edit(self.selected()))
        action(top, '设置关系', self.relate)
        action(top, '关系图', self.graph)
        action(top, '关系历史', self.history)
        action(top, '同步至尽调主体', self.sync_party)
        tools = bar(self.win, True)
        action(tools, '关联旧账', lambda: self.link(False))
        action(tools, '重新定位', lambda: self.link(True))
        action(tools, '文件夹分配', self.folder)
        self.view = table(
            self.win,
            [
                ('公司名称', 245),
                ('关系', 85),
                ('上级公司', 165),
                ('账套', 155),
                ('范围', 65),
                ('信用代码', 165),
                ('比例原值', 85),
                ('有效期', 100),
                ('来源 / 日期', 150),
            ],
        )
        self.occurrences = {}
        self.tools.connect(self.view, self.occurrences)
        self.refresh()
        self.tools.entry.focus_set()

    def refresh(self):
        self.view.delete(*self.view.get_children())
        self.occurrences.clear()
        self.tools.reset()
        for cid, chain, edge, cycle in self.p.tree():
            c = self.p.companies[cid]
            parent = self.p.companies[chain[-1]]['name'] if chain else ''
            label = ('    ' * (len(chain) - 1) + '└  ' if chain else '') + ('↻ ' if cycle else '') + c['name']
            kind = edge.get('kind', '')
            relation = '分公司' if kind == '分支' else kind
            books = '、'.join(b['name'] for b in self.panel.books(cid).values())
            iid = self.view.insert(
                '',
                'end',
                values=(
                    label,
                    relation,
                    parent,
                    books or '未导账',
                    '纳入' if c['included'] else '待定',
                    c['code'],
                    edge.get('ratio', ''),
                    edge.get('valid', ''),
                    edge.get('source', '') + ' ' + edge.get('checked', ''),
                ),
            )
            self.occurrences[iid] = (cid, chain, edge)
        self.panel.refresh()

    def save(self):
        self.p.save()
        self.refresh()

    def selected(self):
        if not self.view.selection():
            raise ValueError('请先选择公司')
        return self.occurrences[self.view.selection()[0]][0]

    def link(self, relocate):
        self.panel.attach(self.selected(), relocate)
        self.refresh()

    def edit(self, cid=None):
        c = self.p.companies.get(cid, {})
        win = window(self.win, '公司资料', '500x290')
        entries = []
        for label, value in [
            ('公司全称', c.get('name', '')),
            ('信用代码', c.get('code', '')),
            ('已确认别名（逗号分隔）', '，'.join(c.get('aliases', []))),
        ]:
            line = bar(win)
            ttk.Label(line, text=label, width=21).pack(side='left')
            entry = ttk.Entry(line)
            entry.pack(fill='x', expand=True)
            entry.insert(0, value)
            entries.append(entry)
        include = tk.BooleanVar(value=c.get('included', True))
        ttk.Checkbutton(bar(win), text='纳入本项目', variable=include).pack(side='left')

        def save():
            name, code, aliases = [e.get().strip() for e in entries]
            self.p.company(
                name,
                code,
                cid=cid,
                included=include.get(),
                aliases=[v.strip() for v in aliases.replace('，', ',').split(',') if v.strip()],
            )
            self.save()
            win.destroy()

        action(bar(win), '保存', save, True)

    def paste(self):
        return company_form(self.panel, self)

    def relate(self):
        child = self.selected()
        parents = [key for key in self.p.companies if key != child]
        if not parents:
            raise ValueError('请先添加另一家公司作为上级')
        edge = self.occurrences[self.view.selection()[0]][2]
        win = window(self.win, '设置关系 · ' + self.p.companies[child]['name'], '560x340')
        form = bar(win)
        form.columnconfigure(1, weight=1)
        fields = []
        for i, (label, value) in enumerate([
            ('上级公司', ''), ('关系类型', edge.get('kind', '投资')),
            ('比例（选填）', edge.get('ratio', '')), ('有效期（选填）', edge.get('valid', '')),
            ('资料出处', '手工'),
        ]):
            ttk.Label(form, text=label).grid(row=i, column=0, sticky='w', padx=8, pady=8)
            if i == 0:
                field = ttk.Combobox(form, values=company_labels(self.p, parents), state='readonly')
                field.current(parents.index(edge['parent']) if edge.get('parent') in parents else 0)
            elif i == 1:
                field = ttk.Combobox(form, values=['投资', '子公司', '分支', '其他'])
                field.set(value)
            else:
                field = ttk.Entry(form)
                field.insert(0, value)
            field.grid(row=i, column=1, sticky='ew', padx=8)
            fields.append(field)
        ttk.Label(bar(win), text='同一上级与类型将更新原关系并保留历史，其他情况会新增关系。').pack(anchor='w')

        def save():
            kind, ratio, valid, source = [field.get().strip() for field in fields[1:]]
            if not kind:
                raise ValueError('请选择或填写关系类型')
            self.p.relate(parents[fields[0].current()], child, kind, ratio, valid, source or '手工')
            self.save()
            win.destroy()

        action(bar(win, True), '保存关系', save, True)

    def graph(self):
        win = window(self.win, '公司关系 · 虚线为未纳入主体', '900x580')
        canvas = tk.Canvas(win, background='#fafafa', highlightthickness=0)
        for axis, orient, side in [('x', 'horizontal', 'bottom'), ('y', 'vertical', 'right')]:
            scroll = ttk.Scrollbar(win, orient=orient, command=getattr(canvas, axis + 'view'))
            scroll.pack(side=side, fill=axis)
            canvas.configure(**{axis + 'scrollcommand': scroll.set})
        canvas.pack(fill='both', expand=True)
        positions = {}
        counts = defaultdict(int)
        for cid, chain, _, _ in self.p.tree():
            if cid not in positions:
                depth = len(chain)
                positions[cid] = (150 + depth * 360, 85 + counts[depth] * 130)
                counts[depth] += 1
        for edge in self.p.edges:
            x, y = positions[edge['parent']]
            u, v = positions[edge['child']]
            if x == u:
                points = (x + 116, y, x + 155, y, u + 155, v, u + 116, v)
                label = (u + 160, (y + v) / 2)
            else:
                sign = 1 if u > x else -1
                bend = 15 if sign < 0 else -15
                points = (
                    x + 116 * sign,
                    y + bend,
                    x + 180 * sign,
                    y + bend,
                    u - 180 * sign,
                    v + bend,
                    u - 116 * sign,
                    v + bend,
                )
                label = ((x + u) / 2, (y + v) / 2 + bend - 10)
            canvas.create_line(*points, arrow='last', smooth=True, width=1.5, fill='#68717a')
            canvas.create_text(*label, text=edge['kind'] + ' ' + edge['ratio'], fill='#374151')
        for cid, (x, y) in positions.items():
            c = self.p.companies[cid]
            canvas.create_rectangle(
                x - 116,
                y - 39,
                x + 116,
                y + 39,
                fill='white',
                outline='#89919b',
                dash=() if c['included'] else (4, 3),
            )
            canvas.create_text(x, y, text=c['name'], width=216, justify='center')
        canvas.configure(scrollregion=canvas.bbox('all') or (0, 0, 800, 500))

    def history(self):
        win = window(self.win, '历史关系')
        view = table(
            win,
            [
                ('上级', 150),
                ('公司', 160),
                ('类型', 85),
                ('比例', 90),
                ('有效期', 100),
                ('来源', 110),
                ('日期', 95),
            ],
        )
        for e in self.p.data['history']:
            view.insert(
                '',
                'end',
                values=(
                    self.p.companies[e['parent']]['name'],
                    self.p.companies[e['child']]['name'],
                    e['kind'],
                    e['ratio'],
                    e['valid'],
                    e['source'],
                    e['checked'],
                ),
            )

    def sync_party(self):
        c = self.p.companies[self.selected()]
        app = self.panel.app
        if not app.store:
            raise ValueError('请先打开接收名单的账套')
        if messagebox.askokcancel(
            '确认添加至当前账套',
            app.store.path.name + '\n' + '、'.join([c['name'], *c['aliases']]),
            parent=self.win,
        ):
            app.store.save_related_party(c['name'], c['aliases'])
            app.refresh_related_indicators()

    def folder(self):
        folder = filedialog.askdirectory(parent=self.win)
        if not folder:
            return
        win = window(self.win, '按文件名或子目录预分配 · 核对后逐公司预检')
        rows = dict(self.p.assignments(folder))
        view = table(win, [('文件', 460), ('拟导入公司', 260)])

        def refresh():
            view.delete(*view.get_children())
            for f, cid in rows.items():
                view.insert(
                    '',
                    'end',
                    iid=str(f),
                    values=(str(f.relative_to(folder)), self.p.companies[cid]['name'] if cid else '待分配 · 跳过'),
                )

        def assign():
            files = view.selection()
            cid = choose(
                win,
                '分配选中文件',
                {
                    'skip': '跳过',
                    **{k: v['name'] + ' ' + v['code'] for k, v in self.p.companies.items() if v['included']},
                },
            )
            if cid:
                for f in files:
                    rows[Path(f)] = None if cid == 'skip' else cid
                refresh()

        def start():
            groups = defaultdict(list)
            for f, cid in rows.items():
                if cid:
                    groups[cid].append(f)
            if not groups:
                raise ValueError('请先分配文件')
            win.destroy()
            self.win.destroy()
            for cid, files in groups.items():
                self.panel.start_import(cid, files)

        refresh()
        actions = bar(win)
        action(actions, '修改分配', assign)
        action(actions, '按公司确认导入', start, True)
