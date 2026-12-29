"""A scrollable typeset statement. Canvas coordinates are independent of the entry grid."""
import tkinter as tk
from tkinter import font as tkfont

from . import theme
from .scrolling import WheelScroll


class StatementPaper(tk.Canvas):
    def __init__(self, parent, panel):
        super().__init__(parent, width=1, height=1, background=theme.SURFACE,
                         highlightthickness=0, yscrollincrement=1)
        self.panel = panel
        self.boxes = {}
        self.headings = []
        self.hover = None
        self.heading_y = self.heading_height = 0
        self.anchors = []
        self.bind('<Configure>', lambda _: panel.schedule())
        self.wheel_scroll = WheelScroll(self)
        self.bind('<MouseWheel>', self.wheel)
        self.bind('<Button-4>', lambda _: self.wheel_scroll.add(-60))
        self.bind('<Button-5>', lambda _: self.wheel_scroll.add(60))
        self.bind('<Motion>', lambda e: self.point(self.hit(e)))
        self.bind('<Leave>', lambda _: self.point(None))
        self.bind('<Button-1>', self.click, add='+')
        for key, offset in (('Prior', -1), ('Next', 1)):
            self.bind('<' + key + '>', lambda _, n=offset: self.yview_scroll(n, 'pages'))

    def wheel(self, event):
        # The typeset paper fits its width. Ignore the horizontal part of a swipe.
        if getattr(event, 'state', 0) & 1:
            return 'break'
        if event.delta:
            units = -event.delta * 9 if self.wheel_scroll.aqua else -round(event.delta / 2)
            self.wheel_scroll.add(units or (-1 if event.delta > 0 else 1))
        return 'break'

    def hit(self, event):
        y = self.canvasy(event.y)
        if y > self.heading_y and event.y < self.heading_height and self.canvasy(0) > self.heading_y:
            return None
        for item, (left, top, right, bottom, *_) in self.boxes.items():
            if left <= event.x <= right and top <= y < bottom and item[-1]:
                return item
        return None

    def click(self, event):
        self.focus_set()
        identity = self.hit(event)
        if identity:
            self.panel.drill(identity)

    def point(self, item):
        if item != self.hover:
            old, self.hover = self.hover, item
            self.configure(cursor='hand2' if item else '')
            self.paint((old, item))

    def paint(self, items):
        for item in items:
            if item not in self.boxes:
                continue
            *_, bg, marker = self.boxes[item]
            fill = theme.TABLE_SELECTED if item == self.panel.focus_item else theme.SUNKEN if item == self.hover else ''
            self.itemconfigure(bg, fill=fill)
            self.itemconfigure(marker, text='↗' if item == self.hover else '•' if item in self.panel.minor else '')

    def reveal(self, item):
        if item not in self.boxes:
            return
        _, top, _, bottom, *_ = self.boxes[item]
        start = self.canvasy(0)
        if top < start + self.heading_height or bottom > start + self.winfo_height():
            self.yview_moveto(max(0, top - self.winfo_height() * .4) / self.extent)

    def scroll(self, first, last):
        self.panel.scroll.set(first, last)
        self.point(None)
        if not self.headings:
            return
        if self.drawn_key and self.panel.visible and not self.panel.job:
            self.panel.positions[self.drawn_key] = float(first)
        y = self.canvasy(0)
        index = int(len(self.headings) > 1 and y + self.heading_height >= self.headings[-1][0])
        if index != self.active_heading:
            self.active_heading = index
            self.panel.mark_section(index)
        for i, (top, tag) in enumerate(self.headings):
            target = max(top, y) if i == index else top
            if target != self.pinned[i]:
                self.move(tag, 0, target - self.pinned[i])
                self.pinned[i] = target

    def text_height(self, x, y, text, font, width, **options):
        token = self.create_text(x, y, text=text, font=font, width=max(1, width), anchor='nw',
                                 fill=theme.INK, **options)
        return self.bbox(token)[3] - y if text else 0

    def draw(self, doc, full, column):
        self.delete('all')
        self.drawn_key = None
        self.boxes.clear()
        self.headings = []
        self.active_heading = None
        self.pinned = []
        self.hover = None
        self.configure(cursor='')
        w = self.winfo_width()
        # Allow a signed 64-bit cent amount with all separators even at the narrowest dock width.
        size = max(12, min(19, (w - 20) // 17, self.panel.app.controller.font_size + (2 if full else 0)))
        # Pixel sizes are stable across the platform-specific Tk point scales.
        if getattr(self, '_size', None) != size:
            self._size = size
            families = set(tkfont.families())
            family = next((f for f in ('Songti SC', 'SimSun', 'Noto Serif CJK SC') if f in families),
                          tkfont.nametofont('TkDefaultFont').cget('family'))
            self.body = tkfont.Font(family=family, size=-size)
            self.bold = tkfont.Font(family=family, size=-size, weight='bold')
            self.number = tkfont.Font(family=theme._mono_family(), size=-size)
            self.strong = tkfont.Font(family=theme._mono_family(), size=-size, weight='bold')
            self.title = tkfont.Font(family=family, size=-int(size * 1.65), weight='bold')
        pad = 10 if w < 370 else 18 if not full else max(26, (w - (1250 if doc.kind == 'balance_sheet' else 800)) // 2)
        right = w - pad
        x0 = pad
        self.heading_y = 0
        name = self.panel.app.report_labels[doc.kind]
        self.create_text(w/2, 18, text=' '.join(name), font=self.title, anchor='n', fill=theme.INK)
        y = 24 + self.title.metrics('linespace')
        self.create_text(w/2, y, text=doc.period.label, font=self.body, anchor='n', fill=theme.INK)
        if doc.form and self.body.measure(doc.form) * 2 + self.title.measure(' '.join(name)) + 30 < right - pad:
            self.create_text(right, 25, text=doc.form, font=self.body, anchor='ne', fill=theme.MUTED)
        y += self.body.metrics('linespace') + 13
        unit_width = min(self.body.measure(doc.unit) + 4, (right - pad) // 2)
        company = '编制单位  ' + (doc.company or '未注明')
        y += max(self.text_height(pad, y, company, self.body, right - pad - unit_width - 8),
                 self.text_height(right - unit_width, y, doc.unit, self.body, unit_width, justify='right')) + 6
        self.heading_y = y
        dual = full and w >= 880 and len(doc.sections) == 2
        gap = 28
        span = (right - pad - gap) // 2 if dual else right - pad
        widths = {}
        selected = {}
        self.heading_height = self.bold.metrics('linespace') + 12
        for side, fields in doc.columns.items():
            widths[side] = [max([self.bold.measure(doc.label(field))] +
                                [self.strong.measure(line.amounts[i]) for line in doc.sections[side]]) + 10
                            for i, field in enumerate(fields)]
            selected[side] = list(range(len(fields)))
            if fields and (w < 330 or sum(widths[side]) + size * 7 + 12 > span):
                selected[side] = [column % len(fields)]
        if any(len(selected[k]) < len(doc.columns[k]) for k in selected):
            for k, fields in doc.columns.items():
                if fields:
                    selected[k] = [column % len(fields)]
        self.panel.set_columns(doc, selected, dual)
        # A common baseline for the two halves, including wrapped captions.
        self.anchors = []
        tails = {}
        for index, (side, lines) in enumerate(doc.sections.items()):
            x = x0 + (span + gap) * index if dual else x0
            top = self.heading_y if dual else y
            self.anchors.append(top)
            tag = 'header' + str(0 if dual else index)
            if not dual or not index:
                self.headings.append((top, tag))
                self.pinned.append(top)
            cols = selected[side]
            numbers = [(i, x + span - sum(widths[side][j] for j in cols if j > i)) for i in cols]
            remaining = span - sum(widths[side][i] for i in cols)
            # Very large amounts occupy a separate baseline, never a shortened label or amount.
            stacked = remaining < size * 4
            h = self.heading_height
            self.create_rectangle(x-3, top, x+span+3, top+h, outline='', fill=theme.SURFACE, tags=tag)
            self.create_line(x, top, x+span, top, fill=theme.INK, tags=tag)
            self.create_line(x, top+h-1, x+span, top+h-1, fill=theme.MUTED, tags=tag)
            label = '资产' if side == 'left' and len(doc.sections) == 2 else '负债和所有者权益' if side == 'right' else '项目'
            if self.bold.measure(label) > remaining:
                label = '负债及权益' if side == 'right' and self.bold.measure('负债及权益') <= remaining else '项目'
            if not stacked:
                self.create_text(x, top+h/2, text=label, anchor='w', font=self.bold, fill=theme.INK, tags=tag)
            for i, end in numbers:
                self.create_text(end, top+h/2, text=doc.label(doc.columns[side][i]), font=self.bold,
                                 fill=theme.INK, anchor='e', tags=tag)
            y = top + h + 3
            for line in lines:
                style = line.style
                strong = style in ('subtotal', 'total', 'section')
                font = self.bold if strong else self.body
                indent = 14 if strong else 24 if style == 'ordinary' else 34
                indent = min(indent, max(14, remaining - size*3))
                start = y
                group = 'row' + str(len(self.boxes))
                bg = self.create_rectangle(x, y, x + span, y, outline='', tags=group)
                if style in ('subtotal', 'total'):
                    self.create_line(x, y, x+span, y, fill=theme.BORDER_STRONG if style == 'subtotal' else theme.INK, tags=group)
                y += 8 if strong else 5
                marker = self.create_text(x, y, anchor='nw', text='', fill=theme.FOCUS_RING, font=self.body, tags=group)
                ht = self.text_height(x+indent, y, line.title, font, (span if stacked else remaining) - indent, tags=group)
                if stacked and any(line.amounts):
                    y += ht + 2
                    ht = 0
                for i, end in numbers:
                    self.create_text(end, y, anchor='ne', text=line.amounts[i], font=self.strong if strong else self.number,
                                     fill=theme.INK, tags=group)
                y += max(ht, self.strong.metrics('linespace')) + 5
                if style == 'total':
                    for offset in (0, 3):
                        self.create_line(x, y+offset, x+span, y+offset, fill=theme.INK, tags=group)
                    y += 6
                    if dual:
                        tails[side] = start
                self.coords(bg, x-2, start+1, x+span+2, y-1)
                self.boxes[line.identity] = (x, start, x+span, y, bg, marker)
            if dual and index == 0:
                first_end = y
            y += 20
        if dual:
            y = max(y, first_end + 20)
            if len(tails) == 2:
                baseline = max(tails.values())
                for side, start in tails.items():
                    delta = baseline - start
                    if delta:
                        for item, box in list(self.boxes.items()):
                            if item[3] == side and box[1] >= start:
                                left, top, right, bottom, bg, mark = box
                                self.move(self.gettags(bg)[0], 0, delta)
                                self.boxes[item] = (left, top+delta, right, bottom+delta, bg, mark)
                                y = max(y, bottom+delta+20)
        for _, tag in self.headings:
            self.tag_raise(tag)
        self.paint(self.boxes)
        self.extent = max(y, 1)
        self.configure(scrollregion=(0, 0, w, self.extent))
