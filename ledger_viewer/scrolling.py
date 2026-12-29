"""Coalesce wheel input and scrollbar drags before Tk repaints the table."""

from math import ceil
from time import monotonic


class WheelScroll:
    FRAME_SECONDS = 0.016

    def __init__(self, view):
        self.view = view
        self.aqua = view.tk.call('tk', 'windowingsystem') == 'aqua'
        self.job = None
        self.controller = None
        self.next_frame = 0
        self.units = [0, 0]
        self.targets = [None, None]
        self.remainder = [0, 0]
        for event in ('<Destroy>', '<Unmap>', '<ButtonPress-1>'):
            view.bind(event, self.cancel, add='+')

    def cancel(self, event=None):
        if self.job is not None:
            self.view.after_cancel(self.job)
            self.job = None
        self.units = [0, 0]
        self.targets = [None, None]
        self.remainder = [0, 0]
        self.next_frame = 0

    def tree_wheel(self, event):
        if not event.delta:
            return None
        horizontal = bool(event.state & 1)
        mode = getattr(self.controller, 'scroll_mode', 'system')
        if not horizontal and mode != 'system':
            units = (-1 if event.delta > 0 else 1) * (1 if mode == 'gentle' else 5)
        elif self.aqua:
            # Tk/Aqua sends horizontal trackpad motion as Shift+MouseWheel.
            units = -event.delta * (10 if event.state & 16 else 1)
        else:
            # Accumulate partial Windows wheel notches separately for each axis.
            axis = int(horizontal)
            delta = self.remainder[axis] - event.delta
            units = int(delta / 120)
            self.remainder[axis] = delta - units * 120
        return self.add(units, horizontal)

    def add(self, units, horizontal=False):
        if units:
            self.units[int(horizontal)] += units
            self._schedule()
        return 'break'

    def scrollbar(self, horizontal, action, *args):
        axis = int(horizontal)
        if action == 'moveto':
            # The latest thumb position supersedes older input on this axis.
            self.targets[axis] = args[0]
            self.units[axis] = self.remainder[axis] = 0
            self._schedule()
        else:
            # Arrow/page clicks are discrete and must keep their ordering.
            if self.job is not None:
                self.view.after_cancel(self.job)
                self.flush()
            scroll = self.view.xview if horizontal else self.view.yview
            scroll(action, *args)

    def _schedule(self):
        if self.job is None:
            # Start promptly after a pause, then pace from the last applied frame.
            delay = max(1, ceil((self.next_frame - monotonic()) * 1000))
            self.job = self.view.after(delay, self.flush)

    def flush(self):
        self.job = None
        self.next_frame = monotonic() + self.FRAME_SECONDS
        for axis in (0, 1):
            target, units = self.targets[axis], self.units[axis]
            self.targets[axis], self.units[axis] = None, 0
            if target is not None:
                move = self.view.xview_moveto if axis else self.view.yview_moveto
                move(target)
            if units:
                scroll = self.view.xview_scroll if axis else self.view.yview_scroll
                scroll(units, 'units')
