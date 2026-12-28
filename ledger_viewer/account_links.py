"""Local browsing links. Never modify the user's reconciliation mappings."""
import json
import re
from tkinter import messagebox

from .reconciliation import load_plan


# Common captions are only hints for browsing, never a reconciliation formula.
GROUPS = {
    '货币资金': ('库存现金', '现金', '银行存款', '其他货币资金'),
    '存货': ('原材料', '库存商品', '在途物资', '材料采购', '周转材料', '生产成本', '委托加工物资', '发出商品', '存货跌价准备'),
    '营业收入': ('主营业务收入', '其他业务收入'),
    '营业成本': ('主营业务成本', '其他业务成本'),
    '营业总收入': ('主营业务收入', '其他业务收入', '营业收入', '利息收入', '手续费及佣金收入'),
    '实收资本': ('股本',), '股本': ('实收资本',),
    '预付账款': ('预付款项',), '预付款项': ('预付账款',),
    '预收款项': ('预收账款',), '预收账款': ('预收款项',),
    '应收账款': ('应收帐款',), '应付账款': ('应付帐款',),
    '销售费用': ('营业费用',), '税金及附加': ('营业税金及附加',),
    '资产处置收益': ('资产处置损益',),
    '固定资产': ('累计折旧', '固定资产减值准备', '固定资产清理'),
    '无形资产': ('累计摊销', '无形资产减值准备'),
    '未分配利润': ('本年利润', '利润分配'),
}


def clean_label(text):
    text = re.sub(r'\s+', '', text or '')
    text = re.sub(r'^(?:[（(][一二三四五六七八九十百\d]+[）)]|[一二三四五六七八九十百\d]+[、.．：:])', '', text)
    text = re.sub(r'^(?:其中|加|减)[：:]', '', text)
    if text in ('实收资本(股本)', '实收资本（股本）', '股本(实收资本)', '股本（实收资本）'):
        return '实收资本'
    return re.sub(r'[（(](?:损失|亏损|净亏损|净损失|减少|或股本|或实收资本).*?[）)]$', '', text)


def account_index(accounts):
    """Index names and hierarchical captions once for a full statement."""
    result = {}
    for account in accounts:
        name = clean_label(account['name'])
        labels = {name, account['code']}
        labels.update(name[:m.start()] for m in re.finditer(r'[/—_－·：:-]', name))
        for label in labels:
            if label:
                result.setdefault(label, []).append(account)
    return result


def resolve_accounts(store, kind, source_id, row_no, side, title, *, accounts=None, plan=None, index=None):
    """Map the selected source, side and original row, never a display position."""
    if accounts is None:
        accounts = [dict(r) for r in store.db.execute('SELECT key,code,name FROM accounts ORDER BY code,name')]
    if plan is None:
        plan = load_plan(store)
    explicit = [k for link in plan['mappings'] if link.get('kind') == kind and link.get('source_id') == source_id
                and link.get('row_no') == row_no and link.get('side') == side for k in link.get('accounts', [])]
    if explicit:
        catalogue = {a["key"] for a in accounts}
        usable = list(dict.fromkeys(k for k in explicit if k in catalogue))
        return accounts, usable, '已设置映射' if set(usable) == set(explicit) else ''
    title = clean_label(title)
    if not title:
        return accounts, [], ''
    names = {title, *GROUPS.get(title, ())}
    if index is None:
        index = account_index(accounts)
    matches = [account for name in sorted(names) for account in index.get(name, ())]
    # Parent links already include their descendants. Keep independent accounts.
    codes = {a['code'] for a in matches if a['code']}
    keys = [a['key'] for a in matches if not any(a['code'][:n] in codes for n in range(1, len(a['code'])))]
    return accounts, list(dict.fromkeys(keys)), ('相关科目' if title in GROUPS else '同名科目') if keys else ''


class AccountLinks:
    def _bind_links(self):
        self._history = []
        self._browse_links = {}
        self.balance_tools.link_action = lambda row, col: self._account_click('accounts', row, col)
        for kind, tools in self.report_tools.items():
            tools.link_action = lambda row, col, k=kind: self._account_click(k, row, col)
        for tools in (self.balance_tools, *self.report_tools.values()):
            view = tools.view
            def hover(event, v=view):
                display = v.identify_column(event.x)
                if v.identify_region(event.x,event.y) == 'cell' and display and display != '#0':
                    field = v.column(display,'id')
                    linked = field in ('code','name','left_item','right_item')
                else:
                    linked = False
                cursor = 'hand2' if linked else ''
                if str(v.cget('cursor')) != cursor:
                    v.configure(cursor=cursor)
            view.bind('<Motion>', hover, add='+')

    def _reset_links(self):
        self._history.clear()
        self._browse_links.clear()
        self._back_position = None
        self._restored_detail_row = None
        self._clear_report_link()
        self._back_label()

    def _account_click(self, page, row, column):
        if not self.store:
            return
        if page == 'accounts' and column in ('code', 'name'):
            values = self.summary_view.item(row, 'values')
            self._follow_accounts(page, row, [row], f'{values[0]} {values[1]}'.strip())
        elif page in self.report_views and column in ('left_item','right_item'):
            title = self.report_views[page].set(row, column).strip()
            if not title:
                return
            source = self.report_options[page].get(self.report_source[page].get())
            side = column.split('_')[0]
            identity = (page,source,int(row),side,title)
            accounts, keys, basis = resolve_accounts(self.store, *identity)
            if not accounts:
                messagebox.showinfo('还没有科目明细', '请先从账套菜单追加同一主体的序时账或明细账。', parent=self)
                return
            previous = self._browse_links.get(identity)
            if previous and basis != '已设置映射' and set(previous) <= {a['key'] for a in accounts}:
                keys, basis = previous, '本次选择'
            if basis:
                self._report_scope(identity, accounts, keys, basis)
            else:
                self._pick_report_accounts(identity, accounts, keys)

    def _pick_report_accounts(self, identity, accounts, keys):
        from .ui import ReportAccountsDialog
        def apply(chosen):
            self._browse_links[identity] = chosen
            self._report_scope(identity, accounts, chosen, '本次选择')
        ReportAccountsDialog(self, identity[-1], accounts, keys, apply)

    def _report_scope(self, identity, accounts, keys, basis, *, panel=None, period=None):
        names = {a['key']: a['name'] or a['code'] for a in accounts}
        selected = '、'.join(names[k] for k in keys)
        if len(selected) > 40:
            selected = f'{len(keys)} 个科目 · 点击查看'
        title = clean_label(identity[-1])
        caption = title if title == selected else title + ' · ' + basis + ' ' + selected
        self._follow_accounts('reports', str(identity[2]), keys, caption,
                              report=(identity, accounts, keys), panel=panel, period=period)

    def _set_report_link(self, identity, accounts, keys):
        self.detail_scope.configure(cursor='hand2')
        self.detail_scope.bind('<Button-1>', lambda _: self._pick_report_accounts(identity, accounts, keys))
        self._linked_report = (identity, accounts, keys)

    def _clear_report_link(self):
        if getattr(self, '_linked_report', False):
            self.detail_scope.unbind('<Button-1>')
            self.detail_scope.configure(cursor='')
            self._linked_report = False

    def _follow_accounts(self, page, row, keys, title, report=None, *, panel=None, period=None):
        if not keys:
            return
        if not self.store.db.execute('SELECT 1 FROM entries LIMIT 1').fetchone():
            messagebox.showinfo('还没有明细账', '请先从账套菜单追加同一主体的序时账或明细账。', parent=self)
            return
        previous_report = getattr(self, '_linked_report', None)
        self._clear_report_link()
        if report:
            self._set_report_link(*report)
        if panel or page != 'reports' or self.current_page() == 'reports':
            if panel:
                page = self.current_page()
                view = {'entries': self.detail_view, 'accounts': self.summary_view, 'marks': self.mark_view,
                        'reports': self.report_views[self.report_kind.get()], 'review': self.review_panel.view}[page]
                row = next(iter(view.selection()), '')
            else:
                view = self.summary_view if page == 'accounts' else self.report_views[self.report_kind.get()]
            source = self.report_source[self.report_kind.get()] if page == 'reports' else self.balance_source
            self._history.append(dict(
                panel=panel.snapshot() if panel else None, source=source.get(), page=page, row=row,
                view=view, kind=self.report_kind.get(), report=previous_report,
                account=self.account, title=self.account_label.get(), descendants=self.include_descendants,
                search=self.search.get(), submitted=self.detail_search, conditions=self.detail_conditions.copy(),
                start=self.period_from.get(), end=self.period_to.get(), offset=self.detail_offset,
                by_voucher=self.by_voucher, checked=set(self.detail_selection.checked),
                sort=self.detail_sort, desc=self.detail_descending, x=view.xview()[0], y=view.yview()[0]))
            if len(self._history) > 12:
                expired = self._history.pop(0)
                if expired['panel']:
                    self.workbench.statement.resume(expired['panel'])
            if panel:
                panel.begin_drill(report[0])
        self.detail_selection.clear()
        self.account = keys[0] if len(keys) == 1 else list(keys)
        self.include_descendants = any(k.startswith('C:') for k in keys)
        subtitle = ' · 含下级' if self.include_descendants else ''
        self.account_label.set(title + subtitle + (' ▾' if report else ''))
        previous_bounds = self.period_from.get(), self.period_to.get()
        self._reset_detail_filters()
        if report and not panel and page == 'reports' and self.current_page() == 'entries':
            self.period_from.set(previous_bounds[0])
            self.period_to.set(previous_bounds[1])
        if period and period.start:
            for variable, pair in ((self.period_from, period.start), (self.period_to, period.end)):
                label = f'{pair[0]}年{pair[1]}期'
                self.period_options[label] = pair
                variable.set(label)
        self.detail_offset = 0
        self._back_label()
        self.select_page('entries')
        self.refresh_details()

    def _back_label(self):
        if not self._history:
            self.link_back.pack_forget()
        else:
            item = self._history[-1]
            name = '' if item['panel'] else ('余额表' if item['page'] == 'accounts' else self.report_labels[item['kind']])
            self.link_back.configure(text='‹ 返回' + name)
            self.link_back.pack(side='left', before=self.detail_scope, padx=(0,5))

    def return_to_source(self):
        if not self._history:
            return
        if self._history[-1]['panel'] and not self.workbench.flush():
            return
        self._clear_report_link()
        origin = self._history.pop()
        self._back_label()
        if origin['report']:
            self._set_report_link(*origin['report'])
        self.account = origin['account']
        self.include_descendants = origin['descendants']
        self.account_label.set(origin['title'])
        self.detail_search = origin['submitted']
        self.search.set(origin['search'])
        self.detail_conditions = origin['conditions']
        self.by_voucher = origin['by_voucher']
        self.period_from.set(origin['start'])
        self.period_to.set(origin['end'])
        self.detail_sort, self.detail_descending = origin['sort'],origin['desc']
        self._detail_scope = json.dumps(self._detail_query_filters(),sort_keys=True)
        self.detail_offset = origin['offset']
        if origin['page'] == 'reports':
            kind = origin['kind']
            self.report_kind.set(kind)
            if origin['source'] != self.report_source[kind].get() and origin['source'] in self.report_options[kind]:
                self.report_source[kind].set(origin['source'])
                self.refresh_report(kind)
            self.switch_report()
        elif origin['page'] == 'accounts' and origin['source'] != self.balance_source.get() and origin['source'] in self.balance_options:
            self.balance_source.set(origin['source'])
            self.refresh_summary()
        self._back_position = origin
        self.select_page(origin['page'])
        if origin['panel']:
            self.workbench.statement.restore(origin['panel'])
        self.refresh_details()

    def _restore_position(self):
        state = getattr(self, '_back_position', None)
        if not state:
            return
        self._back_position = None
        self.detail_selection.checked.clear()
        self.detail_selection.checked.update(state['checked'])
        self.detail_selection.refresh()
        view, row = state['view'], state['row']
        active_store = self.store
        def restore():
            if self.store is active_store and self.store and self.current_page() == state['page']:
                if row and view.exists(row):
                    if state['panel'] and view is self.detail_view:
                        # Treeview queues a selection event even for a programmatic restore.
                        self._restored_detail_row = row
                    view.focus(row)
                    view.selection_set(row)
                view.xview_moveto(state['x'])
                view.yview_moveto(state['y'])
                if not state['panel'] and row and view.exists(row):
                    view.see(row)
                if state['panel']:
                    self.workbench.statement.resume(state['panel'])
                else:
                    view.focus_set()
        self.after_idle(restore)
