"""Temporarily fit workspace columns while a side tool is open."""


# These are reading widths, not global Treeview minima: original widths are
# restored when the tool closes.  Other columns may shrink to their own minima
# first, and the horizontal scrollbar handles any remaining overflow.
READABLE_MINIMA = {
    'summary': 220,
    'counterparty': 160,
}
AMOUNT_COLUMNS = {
    'amount', 'debit', 'credit', 'original',
    'od', 'oc', 'pd', 'pc', 'yd', 'yc', 'cd', 'cc',
    'left_amount_1', 'left_amount_2', 'left_amount_3',
    'right_amount_1', 'right_amount_2', 'right_amount_3',
    'left_a', 'left_b', 'left_c', 'right_a', 'right_b', 'right_c', 'a', 'b',
}


def readable_minimum(key, minimum):
    """Protect narrative, counterparty and money columns differently."""
    protected = 112 if key in AMOUNT_COLUMNS else READABLE_MINIMA.get(key, 0)
    return max(minimum, protected)


class WorkspaceTableFit:
    def __init__(self, app, views):
        self.app = app
        self.views = views
        self.entry_order = None
        self.saved = {}
        self.applied = {}
        self.scroll = {}
        self.job = None
        for view in views:
            view.bind('<Configure>', self.schedule, add='+')

    @staticmethod
    def columns(view):
        columns = tuple(view.cget('displaycolumns'))
        if columns == ('#all',):
            columns = tuple(view.cget('columns'))
        return (('#0',) if 'tree' in tuple(map(str, view.cget('show'))) else ()) + columns

    def schedule(self, _event=None):
        if self.job is None:
            self.job = self.app.after_idle(self.fit)

    def _statement_columns(self):
        view = self.app.detail_view
        current = tuple(view.cget('displaycolumns'))
        if not self.app.workbench.statement.visible:
            if self.entry_order:
                if set(current) == set(self.entry_order):
                    view.configure(displaycolumns=self.entry_order)
                self.entry_order = None
            return
        if not self.entry_order or set(current) != set(self.entry_order):
            self.entry_order = current
        width = view.winfo_width()
        if width < 510:
            priority = ('voucher', 'name', 'debit', 'credit', 'summary', 'date')
        elif width < 660:
            priority = ('voucher', 'summary', 'name', 'debit', 'credit', 'date')
        else:
            priority = ('date', 'voucher', 'summary', 'name', 'debit', 'credit')
        ordered = tuple(k for k in priority if k in current) + tuple(k for k in self.entry_order if k not in priority)
        if ordered != current:
            view.configure(displaycolumns=ordered)
            view.dashed_grid.schedule()
            view.cell_tools.schedule()

    def fit(self):
        self.job = None
        if hasattr(self.app, 'detail_view'):
            self._statement_columns()
        if not self.app.workbench.visible:
            for view, widths in self.saved.items():
                for key, width in widths.items():
                    view.column(key, width=width)
                view.xview_moveto(self.scroll[view])
            self.saved.clear()
            self.applied.clear()
            self.scroll.clear()
            return
        for view in self.views:
            if not view.winfo_ismapped() or view.winfo_width() <= 1:
                continue
            keys = self.columns(view)
            if view not in self.saved:
                self.scroll[view] = view.xview()[0]
            saved = self.saved.setdefault(view, {})
            previous = self.applied.setdefault(view, {})
            for key in keys:
                current = view.column(key, 'width')
                if key not in saved or (key in previous and current != previous[key]):
                    saved[key] = current
            minima = {key: readable_minimum(key, view.column(key, 'minwidth')) for key in keys}
            if self.entry_order and view is self.app.detail_view:
                # Keep both amounts close together. Every other field remains horizontally reachable.
                width = view.winfo_width()
                minima['name'] = max(78, min(140, width // 6))
                minima['summary'] = max(100, min(220, width - 450 if width < 660 else width - 565))
                for key in ('debit', 'credit'):
                    minima[key] = max(100, getattr(self.app, 'entry_amount_width', 0))
                minima = {key: minima[key] for key in keys}
            space = max(0, view.winfo_width() - 2 - sum(minima.values()))
            flexible = {key: max(0, saved[key] - minima[key]) for key in keys}
            total = sum(flexible.values())
            # Keep original widths when they already fit; otherwise distribute
            # the remaining space without shrinking fonts or hiding columns.
            fraction = min(1, space / total) if total else 0
            for key in keys:
                width = minima[key] + int(flexible[key] * fraction)
                if self.entry_order and view is self.app.detail_view and key in ('name', 'summary', 'debit', 'credit'):
                    width = max(width, view.column(key, 'minwidth'))
                view.column(key, width=width)
                previous[key] = width
            if sum(view.column(key, 'width') for key in keys) <= view.winfo_width() - 2:
                view.xview_moveto(0)
