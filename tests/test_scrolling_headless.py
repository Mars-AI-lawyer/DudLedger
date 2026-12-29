"""Scroll the actual Tk controls without mapping a window or touching a book."""
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ledger_viewer.table_tools import TableTools
from ledger_viewer.ui import tree


class ScrollTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            if 'display' in str(exc):
                self.skipTest(str(exc))
            raise
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args[1])
        self.view = tree(self.root, [('pd', '借方', 120), ('pc', '贷方', 120)])
        self.view.configure(show='tree headings')
        self.wheel = self.view.wheel_scroll
        self.tools = TableTools(self.view, {'pd', 'pc'})
        self.root.update_idletasks()

    def tearDown(self):
        self.assertEqual(self.root.state(), 'withdrawn')
        if self.errors:
            raise self.errors.pop()

    def wait(self, ms=35):
        self.root.after(ms, self.root.quit)
        self.root.mainloop()

    def test_thumb_drag_supersedes_only_its_own_axis_and_can_be_cancelled(self):
        bar = self.view.master.grid_slaves(row=1, column=0)[0]
        with patch.object(self.view, 'xview_moveto') as move, patch.object(self.view, 'yview_scroll') as scroll:
            self.wheel.add(3)
            self.wheel.add(2, horizontal=True)
            for position in ('.15', '.33', '.80'):
                bar.tk.call(bar.cget('command'), 'moveto', position)
            self.wait()
            move.assert_called_once_with('.80')
            scroll.assert_called_once_with(3, 'units')
            self.wheel.scrollbar(True, 'moveto', '.5')
            self.wheel.add(7)
            self.wheel.cancel()
            self.wait()
            self.assertEqual((move.call_count, scroll.call_count), (1, 1))

    def test_fractional_wheel_and_speed_settings(self):
        self.wheel.aqua = False
        self.wheel.controller = SimpleNamespace(scroll_mode='system')
        with patch.object(self.view, 'xview_scroll') as x, patch.object(self.view, 'yview_scroll') as y:
            for state in (0, 1):
                self.wheel.tree_wheel(SimpleNamespace(state=state, delta=-60))
            self.assertIsNone(self.wheel.job)
            self.wheel.tree_wheel(SimpleNamespace(state=1, delta=-60))
            self.wheel.tree_wheel(SimpleNamespace(state=0, delta=180))
            self.wait()
            x.assert_called_once_with(1, 'units')
            y.assert_called_once_with(-1, 'units')
            self.wheel.controller.scroll_mode = 'quick'
            self.wheel.tree_wheel(SimpleNamespace(state=0, delta=-120))
            self.wait()
            y.assert_called_with(5, 'units')

    def test_repaint_uses_viewport_and_collapse_invalidates_selection(self):
        v, tools = self.view, self.tools
        v.insert('', 'end', iid='parent', open=True, values=('1', '2'))
        for i in range(1000):
            v.insert('parent', 'end', iid=str(i), values=('1', '2'))
        v.insert('', 'end', iid='end', values=('1', '2'))
        tools.select('parent', 'pd')
        tools.select('end', 'pd', extend=True)
        self.root.update_idletasks()
        self.assertEqual(tools.selection_total.get(), '1,002.00')
        # Unmapped Treeviews have no native bounding boxes. Supply three middle rows.
        v.winfo_width = lambda: 200
        v.winfo_height = lambda: 100
        v.identify_row = lambda y: str(400 + (y - 25) // 25) if y >= 25 else ''
        v.bbox = lambda row, col=None: (-10, 25 + (int(row) - 400) * 25, 120, 25)
        with patch.object(tools, 'visible_rows', side_effect=AssertionError('full traversal')), \
                patch.object(tools, '_update_summary', side_effect=AssertionError('recalculation')):
            tools._draw()
            self.assertEqual(int(tools.borders[0].place_info()['x']), 1)
            self.assertEqual(int(tools.borders[0].place_info()['width']), 109)
            self.assertEqual(int(tools.borders[2].place_info()['height']), 74)
        v.item('parent', open=False)
        tools.structure_changed()
        self.root.update_idletasks()
        self.assertEqual(tools.selection_total.get(), '2.00')
        self.assertFalse(any(border.place_info() for border in tools.borders))

    def test_grid_is_restored_once_and_forwards_horizontal_wheel(self):
        v, grid = self.view, self.view.dashed_grid
        v.winfo_width = lambda: 210
        v.winfo_height = lambda: 100
        v.identify_row = lambda y: str(y // 25) if y >= 25 else ''
        v.bbox = lambda row, col=None: (100 if col == '#2' else 0, int(row) * 25, 100, 25)
        grid.schedule()
        with patch.object(grid, 'draw', wraps=grid.draw) as draw:
            for _ in range(30):
                grid.schedule_scroll()
                grid.schedule()
            self.root.update_idletasks()
            draw.assert_not_called()
            self.wait(140)
            draw.assert_called_once()
        self.assertEqual([int(line.place_info()['y']) for line in grid.horizontal], [49, 74, 99])
        with patch.object(v, 'xview_scroll') as scroll:
            v.winfo_id()
            grid.horizontal[0].winfo_id()
            grid.horizontal[0].event_generate('<Shift-MouseWheel>', delta=-1 if self.wheel.aqua else -120)
            self.wait()
            scroll.assert_called_once_with(1, 'units')

    def test_disjoint_ranges_keep_holes_and_recalculate_with_new_values(self):
        v, tools = self.view, self.tools
        v.insert('', 'end', iid='a', values=('1', '90'))
        v.insert('', 'end', iid='b', values=('80', '2'))
        tools.select('a', 'pd')
        tools.select('b', 'pc', additive=True)
        self.root.update_idletasks()
        self.assertEqual(tools.selection_total.get(), '3.00')
        v.set('b', 'pc', '5')
        with patch.object(tools, '_copy') as copy:
            tools.copy_cell()
            copy.assert_called_once_with('1\t\n\t5')
        tools.calculate(1)
        self.assertEqual(tools.result.get(), '6.00')
        self.assertEqual(tools.summary.cells, 2)
        tools.select('a', 'pd', additive=True)
        self.assertEqual(tools.summary.cells, 2)
        self.assertEqual(tools.selection_total.get(), '6.00')
