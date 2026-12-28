"""Desktop project navigation. A project owns links, never ledger connections."""

import json
import sqlite3
import tkinter as tk
from collections import defaultdict
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import investments
from .background import BackgroundTasks
from .detail_filters import EntryCondition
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


class GroupPanel(ttk.Frame):
    def __init__(self, workbench):
        super().__init__(workbench, padding=(5, 6))
        self.app = workbench.app
        self.workbench = workbench
        self.project = None
        self.previous = None
        self.search = tk.StringVar()
        self.search.trace_add('write', lambda *_: self.refresh())
        top = bar(self)
        self.caption = ttk.Label(top, text='集团项目', style='Title.TLabel', width=1)
        self.caption.pack(side='left', fill='x', expand=True)
        action(top, '管理架构', self.manage)
        action(top, '×', workbench.hide)
        pairs = bar(self)
        action(pairs, '新建', lambda: self.open(True))
        action(pairs, '打开', self.open)
        action(pairs, '双边核对', self.compare)
        self.back = ttk.Button(self, style='Ghost.TButton', command=guard(self, self.go_back))
        self.find = ttk.Entry(self, textvariable=self.search)
        self.find.pack(fill='x', padx=8, pady=4)
        self.view = ttk.Treeview(self, show='tree', selectmode='browse')
        self.view.column('#0', width=360)
        self.view.bind('<ButtonRelease-1>', guard(self, self.clicked))
        self.view.bind('<Button-2>', guard(self, self.popup))
        self.view.bind('<Button-3>', guard(self, self.popup))
        tools = bar(self, True)
        action(tools, '新窗口对照', lambda: self.activate(True))
        action(tools, '关联旧账', self.attach)
        action(tools, '导入', self.start_import)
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
            self.project = project
        elif self.project:
            self.project = Project(self.project.path)
        self.refresh()
        wb.mode, wb.visible = 'group', True
        self.app._resize_workspace()

    def open(self, create=False):
        ask = filedialog.asksaveasfilename if create else filedialog.askopenfilename
        path = ask(
            parent=self.app, title='集团项目', defaultextension='.dudgroup', filetypes=[('集团项目', '*.dudgroup')]
        )
        if path:
            self.show(Project(path, create))
            if create:
                self.manage()

    def refresh(self):
        self.view.delete(*self.view.get_children())
        self.nodes.clear()
        p = self.project
        if not p:
            self.view.insert('', 'end', text='新建项目，或打开已有集团项目')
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
            self.back.pack(fill='x', before=self.find, padx=8)
        parents = {}
        for cid, chain, edge, cycle in p.tree():
            c = p.companies[cid]
            query = self.search.get().strip().lower()
            if query and query not in ' '.join([c['name'], c['code'], *c['aliases']]).lower():
                continue
            books = self.books(cid)
            years = sorted({m[:4] for b in books.values() for m in b['periods']})
            status = '、'.join(years) or ('无期间' if books else '待导入')
            if books and any(not {'balance_sheet', 'income_statement'} <= set(b['kinds']) for b in books.values()):
                status += ' · 缺表'
            if not c['included']:
                status = '范围外'
            label = ('↻ ' if cycle else '') + ('分支 · ' if edge.get('kind') == '分支' else '') + c['name']
            item = self.view.insert(parents.get(chain, ''), 'end', text=label + '   ' + status, open=True)
            parents[(*chain, cid)] = item
            self.nodes[item] = cid

    def books(self, cid):
        return {k: b for k, b in self.project.books.items() if b['company'] == cid}

    def selected(self):
        cid = self.nodes.get(next(iter(self.view.selection()), ''))
        if not cid:
            raise ValueError('请先在集团树中选择公司')
        return cid

    def clicked(self, event):
        if self.view.identify_row(event.y) in self.nodes and 'indicator' not in self.view.identify_element(
            event.x, event.y
        ):
            self.activate()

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
            ('导入', self.start_import),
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

    def activate(self, separate=False, cid=None, bid=None):
        cid = cid or self.selected()
        p = self.project
        company = p.companies[cid]
        if not company['included']:
            raise ValueError('该主体尚未纳入项目，请在管理架构确认')
        if not self.books(cid):
            answer = messagebox.askyesnocancel(
                company['name'], '尚无账套。是 → 新建并导入，否 → 关联已有账套。', parent=self.app
            )
            if answer is not None:
                self.start_import(cid=cid) if answer else self.attach(cid)
            return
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


class Manager:
    def __init__(self, panel):
        self.panel, self.p = panel, panel.project
        self.win = window(panel.app, '管理架构 · ' + self.p.path.stem, '950x550')
        top = bar(self.win)
        action(top, '添加公司', self.edit, True)
        action(top, '粘贴名单', self.paste)
        action(top, '修改公司', lambda: self.edit(self.selected()))
        action(top, '设置关系', self.relate)
        action(top, '关系图', self.graph)
        action(top, '关联旧账', lambda: self.link(False))
        action(top, '重新定位', lambda: self.link(True))
        action(top, '文件夹分配', self.folder)
        tools = bar(self.win)
        for provider in (investments.YUAN, investments.QCC):
            action(tools, provider + '密钥', lambda s=provider: configure(self.win, s))
            action(tools, provider + '查一层', lambda s=provider: self.lookup(s))
        action(tools, '关系历史', self.history)
        action(tools, '同步至尽调主体', self.sync_party)
        self.status = tk.StringVar(value='选中公司后设置上级或查询。直接持股仅作线索，请单独确认纳入范围。')
        ttk.Label(bar(self.win), textvariable=self.status).pack(side='left')
        self.jobs = BackgroundTasks(self.win)
        action(tools, '取消查询', self.cancel)
        self.view = table(
            self.win,
            [
                ('公司', 185),
                ('信用代码', 165),
                ('范围', 60),
                ('上级', 120),
                ('关系', 75),
                ('比例原值', 85),
                ('有效期', 100),
                ('来源 / 日期', 150),
                ('账套', 180),
            ],
        )
        self.queries = 0
        self.refresh()

    def refresh(self):
        self.view.delete(*self.view.get_children())
        self.keys = {}
        for cid, chain, edge, cycle in self.p.tree():
            c = self.p.companies[cid]
            parent = self.p.companies[chain[-1]]['name'] if chain else ''
            label = '   ' * len(chain) + ('↻ ' if cycle else '') + c['name']
            books = '、'.join(b['name'] for b in self.panel.books(cid).values())
            iid = self.view.insert(
                '',
                'end',
                values=(
                    label,
                    c['code'],
                    '纳入' if c['included'] else '待定',
                    parent,
                    edge.get('kind', ''),
                    edge.get('ratio', ''),
                    edge.get('valid', ''),
                    edge.get('source', '') + ' ' + edge.get('checked', ''),
                    books,
                ),
            )
            self.keys[iid] = (cid, chain, edge)
        self.panel.refresh()

    def save(self):
        self.p.save()
        self.refresh()

    def selected(self):
        if not self.view.selection():
            raise ValueError('请先选择公司')
        return self.keys[self.view.selection()[0]][0]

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
        win = window(self.win, '粘贴公司名单', '620x380')
        ttk.Label(bar(win), text='每行一家公司，可从表格复制两列（名称、信用代码），不含标题。').pack()
        text = tk.Text(win, height=10, width=40)
        text.pack(fill='both', expand=True, padx=10)

        def save():
            data = [s.split('\t') for s in text.get('1.0', 'end').splitlines() if s.strip()]
            if any(len(r) > 2 or not r[0].strip() for r in data):
                raise ValueError('请检查列数和公司名称')
            for row in data:
                self.p.company(*row)
            self.save()
            win.destroy()

        action(bar(win), '添加名单', save, True)

    def relate(self):
        child = self.selected()
        parent = choose(
            self.win,
            '选择上级',
            {k: v['name'] + ' ' + v['code'] for k, v in self.p.companies.items() if k != child},
        )
        if parent:
            fields = simpledialog.askstring(
                '投资或其他关系',
                '类型、比例、有效期、出处，用 | 分隔。相同上级与类型将保留旧记录。',
                initialvalue='投资|||手工',
                parent=self.win,
            )
            if fields:
                params = [x.strip() for x in fields.split('|')]
                if len(params) != 4 or not params[0]:
                    raise ValueError('请按四项填写')
                self.p.relate(parent, child, *params)
                self.save()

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

    def cancel(self):
        self.jobs.cancel('invest')
        self.status.set('已取消，不保存本次结果')

    def lookup(self, provider):
        cid = self.selected()
        c = self.p.companies[cid]
        _, chain, _ = self.keys[self.view.selection()[0]]
        if cid in chain or len(chain) >= 5 or self.queries >= 30 or self.jobs.busy('invest'):
            raise ValueError('循环关系、层级或请求达到上限，或正在查询')
        key = c['code'] or c['name']
        limit = min(30 - self.queries, investments.LIMIT)
        if not messagebox.askokcancel(
            '确认接口已获授权 · 可能计费',
            f'{provider} 仅提交 {key}，查下一层，预计 1 至 {limit} 次请求。请确认授权及费用。',
            parent=self.win,
            default='cancel',
        ):
            return
        try:
            values = investments.credentials(provider)
        except Exception:
            raise ValueError('请先设置密钥并检查系统钥匙串') from None

        def failed(exc):
            self.status.set('查询失败，请检查接口授权、密钥和额度。未变更项目。')

        def fetch(identifier):
            self.queries += limit

            def work(stop, progress):
                return investments.fetch(provider, values, identifier, stop, progress, limit=limit)

            def done(result):
                self.queries -= limit - min(limit, result['pages'] + int(not result['complete']))
                self.preview(provider, cid, result)

            self.jobs.submit('invest', work, guard(self.win, done), failed, self.status.set)

        if provider == investments.YUAN and not c['code']:
            self.queries += 1
            limit = min(limit - 1, 30 - self.queries)

            def confirm(data):
                idx = choose(
                    self.win,
                    '确认元典主体',
                    {str(i): r['企业名称'] + '  ' + r.get('统一社会信用代码', '') for i, r in enumerate(data)},
                )
                if idx and self.queries < 30:
                    fetch({'id': data[int(idx)]['id']})

            self.jobs.submit(
                'invest',
                lambda *_: investments.request(provider, values, key, 1, True),
                guard(self.win, confirm),
                failed,
            )
        else:
            fetch({'tyshxydm': key} if provider == investments.YUAN else key)

    def preview(self, provider, cid, result):
        from datetime import date

        status = f'{provider} · {date.today()} · 已读 {result["pages"]} 页 · ' + (
            '完整' if result['complete'] else result['error'] + '，结果不完整'
        )
        changes = list(investments.changes(self.p, cid, provider, result))
        self.status.set(status + f' · {len(changes)} 条待核变更')
        if not changes:
            return
        win = window(self.win, self.p.companies[cid]['name'] + ' · 关系变更')
        ttk.Label(bar(win), text=status).pack(side='left')
        view = table(win, [('变更', 190), ('企业名称', 245), ('信用代码', 190), ('比例原值', 100)])
        for n, row in enumerate(changes):
            view.insert('', 'end', iid=str(n), values=tuple(row[k] for k in ('change', 'name', 'code', 'ratio')))

        def apply():
            for i in view.selection():
                row = changes[int(i)]
                if row['change'].startswith('本次未见'):
                    continue
                child = row['cid']
                if not child and not row['code']:
                    matches = {
                        k: c['name'] + ' ' + c['code']
                        for k, c in self.p.companies.items()
                        if c['name'] == row['name']
                    }
                    if matches:
                        child = choose(win, '同名待确认，选择已有主体或另建', dict(matches, new='另建同名主体'))
                        if not child:
                            continue
                        if child == 'new':
                            child = None
                child = child or self.p.company(row['name'], row['code'], included=False)
                self.p.relate(
                    cid, child, ratio=row['ratio'], source=provider, external=row['external'], original=row['name']
                )
            self.save()
            win.destroy()

        action(bar(win), '记录所选关系 · 新公司待确认范围', apply, True)


def configure(owner, provider):
    labels = ['API Key'] if provider == investments.YUAN else ['AppKey', 'SecretKey']
    values = [
        simpledialog.askstring(provider, label + ' · 仅保存到系统钥匙串', show='•', parent=owner)
        for label in labels
    ]
    if all(values):
        try:
            investments.credentials(provider, values)
        except Exception:
            raise ValueError('保存失败，请检查系统钥匙串') from None
        messagebox.showinfo(provider, '已保存至系统钥匙串', parent=owner)
