"""Shared pointer gestures for the company tree and the structure editor."""

import tkinter as tk
from tkinter import font

from . import theme
from .group_project import PLACEMENT_KINDS


ROLES = tuple(PLACEMENT_KINDS)


class CompanyDrag:
    def __init__(self, view, hint, rows, name, open_company, move, *, names_only=False):
        self.view, self.hint, self.rows = view, hint, rows
        self.name, self.open_company, self.move = name, open_company, move
        self.names_only = names_only
        self.help = hint.cget('text')
        self.font = font.nametofont('TkDefaultFont', root=view)
        self.start = self.timer = None
        self.band = tk.Frame(view, bg=theme.BORDER_STRONG)
        self.zones = []
        for i, label in enumerate(ROLES):
            zone = tk.Label(self.band, text=label, font='TkDefaultFont', bd=0, padx=0, pady=0)
            zone.place(relx=i / 3, relwidth=1 / 3, relheight=1, width=-1)
            self.zones.append(zone)
        view.bind('<ButtonPress-1>', self.press)
        view.bind('<B1-Motion>', self.motion)
        view.bind('<ButtonRelease-1>', self.release)
        view.bind('<Escape>', self.cancel)
        view.bind('<Unmap>', self.cancel)

    def press(self, event):
        self.cancel()
        v = self.view
        item = v.identify_row(event.y)
        if (item not in self.rows or v.identify_region(event.x, event.y) not in ('tree', 'cell')
                or 'indicator' in v.identify_element(event.x, event.y)):
            return
        v.focus_set()
        v.focus(item)
        v.selection_set(item)
        self.start = (item, event.x, event.y)
        self.dragged = False
        self.highlight = None
        return 'break'

    def motion(self, event):
        if not self.start:
            return
        _, x, y = self.start
        if self.dragged or max(abs(x - event.x), abs(y - event.y)) >= 5:
            self.dragged = True
            self.preview(event.x, event.y)
        return 'break'

    def target(self, x, y):
        v = self.view
        if not (0 <= x < v.winfo_width() and 0 <= y < v.winfo_height()):
            return
        item = v.identify_row(y)
        if (item in self.rows and self.rows[item][0] != self.rows[self.start[0]][0]
                and v.identify_region(x, y) in ('tree', 'cell') and v.bbox(item)):
            return item, x * len(ROLES) // v.winfo_width()

    def preview(self, x, y):
        self.stop_scroll()
        v = self.view
        hit = self.target(x, y)
        if hit and hit == self.highlight:
            return
        self.highlight = hit
        if not hit:
            self.band.place_forget()
            self.hint.configure(text='拖到另一家公司，选择关系后松开 · Esc 取消')
            if 0 <= x < v.winfo_width() and (y < 0 or y >= v.winfo_height()):
                def scroll():
                    v.yview_scroll(-1 if y < 0 else 1, 'units')
                    self.preview(x, y)
                self.timer = v.after(100, scroll)
            return
        item, index = hit
        _, top, _, height = v.bbox(item)
        self.band.place(x=0, y=top, relwidth=1, height=height)
        for i, zone in enumerate(self.zones):
            zone.configure(bg=theme.FOCUS_RING if i == index else theme.ACCENT_SOFT,
                           fg=theme.SURFACE if i == index else theme.INK)
        source = self.name(self.rows[self.start[0]][0])
        target = self.name(self.rows[item][0])
        role = ROLES[index]
        preview = f'{source} 成为「{target}」的{role}'
        width = self.hint.winfo_width() - 6
        if self.font.measure(preview) > width:
            preview = f'成为「{target}」的{role}'
            if self.font.measure(preview) > width:
                space = width - self.font.measure(f'成为「…」的{role}')
                prefix = target[:24]
                while prefix and self.font.measure(prefix) > space:
                    prefix = prefix[:-1]
                preview = f'成为「{prefix}…」的{role}'
        self.hint.configure(text=preview)

    def stop_scroll(self):
        if self.timer:
            self.view.after_cancel(self.timer)
            self.timer = None

    def cancel(self, event=None):
        if self.start:
            self.start = None
            self.stop_scroll()
            self.band.place_forget()
            self.hint.configure(text=self.help)
            return 'break'

    def release(self, event):
        if not self.start:
            return
        item, x, y = self.start
        hit = self.target(event.x, event.y)
        self.cancel()
        cid, _, edge = self.rows[item]
        if self.dragged:
            if hit and hit == self.highlight:
                dest, index = hit
                self.move(cid, self.rows[dest][0], ROLES[index], edge)
        elif (self.view.identify_row(event.y) == item and abs(event.x - x) < 5 and abs(event.y - y) < 5
              and (not self.names_only or self.view.identify_column(x) == '#1')):
            self.open_company(cid)
        return 'break'
