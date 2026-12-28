"""Combine high-frequency vertical wheel events into one Tk update per frame."""


class WheelScroll:
    def __init__(self, view):
        self.view = view
        self.aqua = view.tk.call('tk', 'windowingsystem') == 'aqua'
        self.pending = 0
        self.job = None
        self.controller = None
        for event in ('<Destroy>', '<Unmap>', '<ButtonPress-1>'):
            view.bind(event, self.cancel, add='+')

    def cancel(self, event=None):
        if self.job is not None:
            self.view.after_cancel(self.job)
            self.job = None
        self.pending = 0

    def tree_wheel(self, event):
        if not event.delta or event.state & 1:
            return None
        mode = getattr(self.controller, "scroll_mode", "system")
        if mode == "system":
            # Preserve Aqua's native line count and other platforms' system bindings.
            return self.add(-event.delta) if self.aqua else None
        return self.add((-1 if event.delta > 0 else 1) * (1 if mode == "gentle" else 5))

    def add(self, units):
        self.pending += units
        if self.job is None:
            self.job = self.view.after(12, self.flush)
        return 'break'

    def flush(self):
        units = self.pending
        self.pending = 0
        self.job = None
        if units:
            self.view.yview_scroll(units, 'units')
