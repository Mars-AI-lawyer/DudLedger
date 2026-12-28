"""Tk desktop interface for local ledgers and optional AI review."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import tkinter as tk
import webbrowser
from pathlib import Path
from threading import Event
from tkinter import font as tkfont
from tkinter import filedialog, messagebox, ttk

from . import __version__, DISPLAY_VERSION
from . import theme, group_ui, analysis_ui
from .workspace import Workspace
from .account_links import AccountLinks
from .agent_import import handoff_text
from .import_cascade import redact_error
from .import_preview import MAX_PREVIEW_ROWS, PRIVACY_NOTICE
from .import_work import inventory, prepare_sheets, preview_data, requires_background
from .import_review import review_sheet, suggest_columns
from .background import BackgroundTasks, Cancelled, check_cancelled
from .checks import run_checks
from .deepseek_mapping import delete_api_key as deepseek_delete_api_key, get_api_key as deepseek_get_api_key, key_memory_only as deepseek_memory_only, save_api_key as deepseek_save_api_key, suggest_mapping as deepseek_suggest_mapping
from .detail_filters import EntryCondition, FILTER_COLUMNS
from .shortcuts import VoucherShortcuts, configured_shortcuts, validate_shortcuts, SHORTCUT_LABELS, DEFAULT_SHORTCUTS, event_shortcut
from .detail_filter_ui import DetailFilterDialog, filter_arrow, heading_column
from .grid_lines import DashedGrid
from .scrolling import WheelScroll
from .importer import REPORT_KINDS, ImportSpec, classify_sheet, is_cashflow_sheet, file_hash, format_money, guess_header, guess_mapping, header_for_row, rows, sheet_names, text_value
from .jev_mapping import delete_api_key, get_api_key, key_memory_only, save_api_key
from .navigation import NavigationTooltip, navigation_icon
from .empty_state import EmptyState
from .widgets import RoundedButton, RoundedFrame
from .window_position import center_window, center_over_ledger
from .precheck import SEVERITY_CRITICAL, SEVERITY_WARNING, PrecheckStats, precheck
from .reconciliation import empty_plan, load_plan, save_plan
from .related_parties import PARTY_ROLES, parse_party_records, party_records_from_file, build_party_index, indexed_party_match
from .store import ENTRY_SORT_COLUMNS, LedgerStore
from .table_layout import WorkspaceTableFit
from .theme import configure_theme
from .table_tools import TableTools
from .voucher_selection import VoucherSelection, CellTooltip, selection_bar
from .voucher_summary import read_marks, summaries_for_keys
from .workbench import NoteHub, RightWorkbench, VoucherActions
from .account_navigation import AccountNavigation
from . import issue_store
from .voucher_notes import export_marks_md, list_marks, mark_for_entry, mark_status, source_locations, remove_mark, save_mark_by_key, source_account, voucher_key


FIELD_LABELS = {
    "day": "日（拆列）", "signed_amount": "借正贷负", "date": "日期", "fiscal_year": "会计年度", "period": "期间", "voucher_no": "凭证号", "voucher_type": "凭证字", "account_code": "科目编码",
    "account_name": "科目名称", "summary": "摘要", "debit": "借方金额", "credit": "贷方金额", "amount": "金额（单列）",
    "counterparty": "往来单位", "auxiliary": "辅助核算", "opening_debit": "期初借方",
    "opening_credit": "期初贷方", "period_debit": "本期借方", "period_credit": "本期贷方",
    "year_debit": "本年累计借方", "year_credit": "本年累计贷方",
    "closing_debit": "期末借方", "closing_credit": "期末贷方",
    "opening_balance": "期初余额", "closing_balance": "期末余额", "direction": "借贷/余额方向",
    "currency": "币别", "original_amount": "原币金额", "maker": "制单人",
    "left_item": "左侧项目", "left_amount_1": "左侧金额 1", "left_amount_2": "左侧金额 2", "left_amount_3": "左侧金额 3",
    "right_item": "右侧项目", "right_amount_1": "右侧金额 1", "right_amount_2": "右侧金额 2", "right_amount_3": "右侧金额 3",
}

REPORT_LABELS = {"balance_sheet": "资产负债表", "income_statement": "利润表"}

PROVIDER_LABELS = {"deepseek": "DeepSeek Flash"}


def ai_tools(controller) -> tuple[str, object, object]:
    """Import recognition always uses DeepSeek Flash, including old preferences."""
    return "DeepSeek Flash", deepseek_suggest_mapping, deepseek_get_api_key


def suggest_for_import(path, sheet, suggest, api_key, cancelled=lambda: False, *, header_row=None, kind=None):
    return suggest_columns(path, sheet, suggest or deepseek_suggest_mapping, api_key, cancelled,
                           header_row=header_row, kind=kind)


def copy_agent_task(dialog, items):
    if not items:
        messagebox.showinfo("未选择表", "请先选择要交给 Agent 的工作表。", parent=dialog)
        return
    content = handoff_text(items, dialog.parent.controller.import_book_folder(Path(items[0][0])))
    dialog.clipboard_clear()
    dialog.clipboard_append(content)
    messagebox.showinfo("已复制导入任务", "粘贴给能访问本机文件和运行命令的 AI Agent，即可按导入技能检查原表并创建新账套。\n任务包含本机路径和所选工作表名，不包含密钥。", parent=dialog)

VIEW_COLUMNS = {
    "balance": [("code", "科目编码", 125), ("name", "科目名称", 200), ("od", "期初借方", 115), ("oc", "期初贷方", 115), ("pd", "本期借方", 115), ("pc", "本期贷方", 115), ("yd", "本年累计借方", 125), ("yc", "本年累计贷方", 125), ("cd", "期末借方", 115), ("cc", "期末贷方", 115), ("n", "明细行数", 80)],
    "detail": [("marked", "关注", 55), ("date", "日期", 105), ("year", "年度", 70), ("period", "期间", 65), ("voucher", "凭证", 120), ("code", "科目编码", 110), ("name", "科目名称", 180), ("summary", "摘要", 250), ("counterparty", "往来单位", 145), ("related", "用户标注关联方", 145), ("aux", "核算维度", 145), ("currency", "币别", 80), ("original", "原币金额", 100), ("debit", "借方", 105), ("credit", "贷方", 105), ("maker", "制单人", 90), ("source", "来源行", 200)],
    "voucher": [("code", "科目编码", 90), ("name", "科目名称", 125), ("summary", "摘要", 190), ("aux", "核算维度", 140), ("currency", "币别", 75), ("original", "原币金额", 100), ("debit", "借方", 90), ("credit", "贷方", 90), ("source", "来源行", 135), ("counterparty", "往来单位", 145)],
}

DEFAULT_COLUMNS = {
    "balance": ["code", "name", "pd", "pc", "cd", "cc", "n"],
    "detail": ["date", "voucher", "name", "summary", "counterparty", "debit", "credit", "marked"],
    "voucher": ["code", "name", "summary", "debit", "credit"],
}

DETAIL_FILTER_LABELS = {key: title for key, title, _ in VIEW_COLUMNS["detail"] if key in FILTER_COLUMNS}


MONEY_COLUMN_KEYS = {"od", "oc", "pd", "pc", "yd", "yc", "cd", "cc", "debit", "credit", "original", "left_a", "left_b", "left_c", "right_a", "right_b", "right_c", "a", "b"}


def visible_columns(kind: str, saved: list[str] | None) -> list[str]:
    """Keep known columns in table order; use the default for stale preferences."""
    available = [key for key, _, _ in VIEW_COLUMNS[kind]]
    if saved is None:
        return DEFAULT_COLUMNS[kind].copy()
    selected = set(saved)
    result = [key for key in available if key in selected]
    if kind == "detail" and "marked" in result:
        result.remove("marked")
        result.append("marked")
    return result or DEFAULT_COLUMNS[kind].copy()


def amount(cents: int) -> str:
    return format_money(cents, comma=True) if cents else ""


def report_amount(cents: int | None) -> str:
    return format_money(cents, comma=True) if cents is not None else ""


def tree(parent: tk.Widget, columns: list[tuple[str, str, int]]) -> ttk.Treeview:
    holder = ttk.Frame(parent)
    holder.pack(fill="both", expand=True)
    view = ttk.Treeview(holder, columns=[c[0] for c in columns], show="headings", selectmode="browse")
    ybar = ttk.Scrollbar(holder, orient="vertical", command=view.yview)
    xbar = ttk.Scrollbar(holder, orient="horizontal", command=view.xview)
    view.dashed_grid = DashedGrid(view)
    view.wheel_scroll = WheelScroll(view)
    def on_y_scroll(first: str, last: str) -> None:
        ybar.set(first, last)
        view.dashed_grid.schedule_scroll()
        if hasattr(view, "cell_tooltip"):
            view.cell_tooltip.hide()
        if hasattr(view, "cell_tools") and view.cell_tools.anchor:
            view.cell_tools.schedule()
    def on_x_scroll(first: str, last: str) -> None:
        xbar.set(first, last)
        view.dashed_grid.schedule_scroll()
        if hasattr(view, "cell_tooltip"):
            view.cell_tooltip.hide()
        if hasattr(view, "cell_tools") and view.cell_tools.anchor:
            view.cell_tools.schedule()
    view.configure(yscrollcommand=on_y_scroll, xscrollcommand=on_x_scroll)
    view.grid(row=0, column=0, sticky="nsew")
    ybar.grid(row=0, column=1, sticky="ns")
    xbar.grid(row=1, column=0, sticky="ew")
    holder.rowconfigure(0, weight=1)
    holder.columnconfigure(0, weight=1)
    for key, label, width in columns:
        view.heading(key, text=label, anchor="e" if key in MONEY_COLUMN_KEYS else "w")
        view.column(key, width=width, minwidth=65, stretch=False, anchor="e" if key in MONEY_COLUMN_KEYS else "w")
    theme.configure_table_semantics(view)
    owner = parent.winfo_toplevel()
    controller = getattr(owner, "controller", None) or getattr(getattr(owner, "ledger_app", None), "controller", None)
    view.wheel_scroll.controller = controller
    view.bind("<MouseWheel>", view.wheel_scroll.tree_wheel, add="+")
    if controller is not None:
        view.dashed_grid.set_enabled(controller.show_grid)
    return view


class ColumnDialog(tk.Toplevel):
    def __init__(self, parent: tk.Widget, kind: str, selected: list[str], on_change):
        super().__init__(parent)
        self.title("设置显示列")
        self.transient(parent)
        self.resizable(False, False)
        self.on_change = on_change
        columns = list(VIEW_COLUMNS[kind])
        self.vars = {key: tk.BooleanVar(value=key in selected) for key, _, _ in columns}
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="勾选要显示的列，修改后立即生效。", foreground=theme.MUTED).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        for index, (key, label, _) in enumerate(columns):
            ttk.Checkbutton(body, text=label, variable=self.vars[key], command=self._apply).grid(row=1 + index // 2, column=index % 2, sticky="w", padx=(0, 26), pady=4)
        row = 1 + (len(columns) + 1) // 2
        ttk.Button(body, text="全部显示", command=self._show_all).grid(row=row, column=0, sticky="w", pady=(14, 0))
        ttk.Button(body, text="恢复默认", command=lambda: self._select(DEFAULT_COLUMNS[kind])).grid(row=row, column=1, sticky="w", pady=(14, 0))
        ttk.Button(body, text="完成", command=self.destroy).grid(row=row + 1, column=1, sticky="e", pady=(14, 0))
        self.grab_set()

    def _select(self, keys: list[str]) -> None:
        for key, var in self.vars.items():
            var.set(key in keys)
        self._apply()

    def _show_all(self) -> None:
        self._select(list(self.vars))

    def _apply(self) -> None:
        selected = [key for key, var in self.vars.items() if var.get()]
        if not selected:
            messagebox.showinfo("至少保留一列", "请至少保留一列用于查看。", parent=self)
            self.vars[next(iter(self.vars))].set(True)
            selected = [next(iter(self.vars))]
        self.on_change(selected)


class SettingsDialog(tk.Toplevel):
    def __init__(self, parent: "App", *, ai=False):
        super().__init__(parent)
        self.withdraw()
        self.parent = parent
        self.title("设置")
        self.resizable(False, False)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self._request_close)
        tabs = ttk.Notebook(self)
        self.tabs = tabs
        tabs.pack(fill='both', expand=True)
        pref_host = ttk.Frame(tabs)
        tabs.add(pref_host, text='偏好')
        viewport = ttk.Frame(pref_host)
        viewport.pack(fill='both', expand=True)
        canvas = tk.Canvas(viewport, width=610, height=min(640, max(420, self.winfo_screenheight() - 180)), highlightthickness=0)
        scrollbar = ttk.Scrollbar(viewport, orient='vertical', command=canvas.yview)
        scrollbar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        body = ttk.Frame(canvas, padding=16)
        content = canvas.create_window(0, 0, window=body, anchor='nw')
        body.bind('<Configure>', lambda _event: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(content, width=event.width))
        self.bind('<MouseWheel>', lambda event: canvas.yview_scroll(-1 if event.delta > 0 else 1, 'units'))
        ttk.Label(body, text="凭证打开方式 · 即时生效").pack(anchor="w")
        current = parent.store.setting("voucher_open_mode", "replace") if parent.store else "replace"
        self.mode = tk.StringVar(value=current if current in ("replace", "multiple") else "replace")
        for label, value in (("新凭证自动关闭前一张", "replace"), ("连续打开，保留已打开凭证", "multiple")):
            ttk.Radiobutton(body, text=label, variable=self.mode, value=value, command=self._save_mode, state="normal" if parent.store else "disabled").pack(anchor="w", pady=3)
        home_row = ttk.Frame(body)
        home_row.pack(fill="x", pady=(9, 0))
        ttk.Label(home_row, text="打开账套后显示").pack(side="left")
        self.home_view = tk.StringVar(value="明细账" if parent.store and parent.store.setting("home_view", "summary") == "detail" else "科目总览")
        home_combo = ttk.Combobox(home_row, textvariable=self.home_view, values=("科目总览", "明细账"), state="readonly" if parent.store else "disabled", width=11)
        home_combo.pack(side="left", padx=8)
        home_combo.bind("<<ComboboxSelected>>", lambda _event: parent.store.save_setting("home_view", "detail" if self.home_view.get() == "明细账" else "summary"))
        ttk.Separator(body).pack(fill="x", pady=12)
        font_row = ttk.Frame(body)
        font_row.pack(fill="x")
        ttk.Label(font_row, text="字体大小").pack(side="left")
        self.font_size = tk.StringVar(value=str(parent.controller.font_size))
        font_combo = ttk.Combobox(font_row, textvariable=self.font_size, values=tuple(str(size) for size in range(9, 21)), state="readonly", width=5)
        font_combo.pack(side="left", padx=8)
        font_combo.bind("<<ComboboxSelected>>", lambda _event: parent.controller.set_font_size(int(self.font_size.get())))
        ttk.Separator(body).pack(fill="x", pady=12)
        ttk.Label(body, text="浏览体验").pack(anchor="w")
        scroll_row = ttk.Frame(body)
        scroll_row.pack(fill="x", pady=(6, 0))
        ttk.Label(scroll_row, text="滚动速度").pack(side="left")
        self.scroll_mode = tk.StringVar(value={"system": "跟随系统", "gentle": "舒缓", "quick": "快速"}.get(parent.controller.scroll_mode, "跟随系统"))
        scroll_combo = ttk.Combobox(scroll_row, textvariable=self.scroll_mode, values=("跟随系统", "舒缓", "快速"), state="readonly", width=10)
        scroll_combo.pack(side="left", padx=8)
        scroll_combo.bind("<<ComboboxSelected>>", lambda _event: parent.controller.set_scroll_mode({"跟随系统": "system", "舒缓": "gentle", "快速": "quick"}[self.scroll_mode.get()]))
        self.grid_lines = tk.BooleanVar(value=parent.controller.show_grid)
        ttk.Checkbutton(body, text="显示表格虚线（关闭后大表滚动更轻快）", variable=self.grid_lines,
                        command=lambda: parent.controller.set_grid_lines(self.grid_lines.get())).pack(anchor="w", pady=(7, 0))
        ttk.Separator(body).pack(fill='x', pady=12)
        ttk.Label(body, text='Excel 导入 · 新账套保存位置').pack(anchor='w')
        self.book_location_mode = tk.StringVar(value=parent.controller.preferences.get('book_location_mode', 'source'))
        ttk.Radiobutton(body, text='与原 Excel 放在同一目录（默认）', variable=self.book_location_mode,
            value='source', command=self._save_book_location).pack(anchor='w', pady=(6, 0))
        ttk.Radiobutton(body, text='统一保存到指定文件夹', variable=self.book_location_mode,
            value='fixed', command=self._save_book_location).pack(anchor='w')
        location = ttk.Frame(body)
        location.pack(fill='x', pady=4)
        self.book_folder_label = tk.StringVar(value=str(parent.controller.book_folder))
        ttk.Label(location, textvariable=self.book_folder_label, wraplength=410, style='Hint.TLabel').pack(side='left', fill='x', expand=True)
        ttk.Button(location, text='选择文件夹…', command=self._choose_book_folder).pack(side='right')
        ttk.Label(body, text='多文件导入时以第一个文件的目录为准；同名账套自动加序号。', style='Hint.TLabel').pack(anchor='w')
        shortcut_host = ttk.Frame(tabs, padding=16)
        tabs.add(shortcut_host, text='快捷键')
        ttk.Label(shortcut_host, text='凭证操作快捷键', style='Title.TLabel').pack(anchor='w')
        ttk.Label(shortcut_host, text='点击“录制”后按组合键；按 Esc 取消录制。\n适用于明细账、关注凭证和已打开的凭证。编辑文字时不触发。',
                  style='Hint.TLabel', wraplength=550).pack(anchor='w', pady=(6, 14))
        self.shortcut_vars = {}
        self.shortcut_buttons = {}
        for action, value in configured_shortcuts(parent.controller.preferences).items():
            row = ttk.Frame(shortcut_host)
            row.pack(fill='x', pady=6)
            ttk.Label(row, text=SHORTCUT_LABELS[action], width=19).pack(side='left')
            variable = tk.StringVar(self, value)
            self.shortcut_vars[action] = variable
            ttk.Entry(row, textvariable=variable, state='readonly', width=22).pack(side='left', padx=8)
            button = ttk.Button(row, text='录制', command=lambda key=action: self._record_shortcut(key))
            button.pack(side='left')
            self.shortcut_buttons[action] = button
        self.shortcut_status = tk.StringVar(self)
        ttk.Label(shortcut_host, textvariable=self.shortcut_status, style='Hint.TLabel', wraplength=550).pack(anchor='w', pady=8)
        ttk.Button(shortcut_host, text='恢复默认快捷键', command=self._reset_shortcuts).pack(anchor='w', pady=8)
        ai_host = ttk.Frame(tabs)
        self.ai_tab = ai_host
        tabs.add(ai_host, text='AI 服务')
        ai_canvas = tk.Canvas(ai_host, width=610, height=min(600, max(300, self.winfo_screenheight() - 230)), highlightthickness=0)
        ai_scrollbar = ttk.Scrollbar(ai_host, orient='vertical', command=ai_canvas.yview)
        ai_scrollbar.pack(side='right', fill='y')
        ai_canvas.pack(side='left', fill='both', expand=True)
        ai_canvas.configure(yscrollcommand=ai_scrollbar.set)
        ai_tab = ttk.Frame(ai_canvas, padding=16)
        ai_content = ai_canvas.create_window(0, 0, window=ai_tab, anchor='nw')
        ai_tab.bind('<Configure>', lambda _event: ai_canvas.configure(scrollregion=ai_canvas.bbox('all')))
        ai_canvas.bind('<Configure>', lambda event: ai_canvas.itemconfigure(ai_content, width=event.width))
        self.bind('<MouseWheel>', lambda event: (ai_canvas if tabs.select() == str(ai_host) else canvas).yview_scroll(-1 if event.delta > 0 else 1, 'units'))
        self.ai_step_heading = tk.StringVar(value='AI 服务与发送范围')
        connections = group_ui.bar(ai_tab)
        group_ui.action(connections, 'Agent 接入 · 复制配置指令', lambda: analysis_ui.setup(self))
        ttk.Label(ai_tab, textvariable=self.ai_step_heading, style='Title.TLabel').pack(anchor='w')
        ttk.Label(ai_tab, text='导入默认在本机完成。使用 AI 时先预览并确认。仅在明确允许切换时才会尝试另一家服务。',
                  wraplength=545, justify='left').pack(anchor='w', pady=5)
        if parent.store:
            policy = ttk.Frame(ai_tab)
            policy.pack(fill='x', pady=(0,6))
            ttk.Label(policy, text='本账套外发').pack(side='left')
            labels = {'每次确认，默认单一服务':'choose','仅本机':'local','仅 Jev':'jev','仅 DeepSeek Flash':'deepseek'}
            policy_menu = ttk.Combobox(policy, state='readonly', values=tuple(labels), width=25)
            policy_menu.set(next((k for k,v in labels.items() if v == parent.store.setting('send_policy')), next(iter(labels))))
            policy_menu.pack(side='left', padx=6)
            policy_menu.bind('<<ComboboxSelected>>', lambda _: parent.store.save_setting('send_policy', labels[policy_menu.get()]))
        self.provider = tk.StringVar(value=PROVIDER_LABELS["deepseek"])
        provider_tabs = ttk.Notebook(ai_tab)
        provider_tabs.pack(fill='x', pady=5)
        jev_host, deepseek_host = (ttk.Frame(provider_tabs, padding=8) for _ in range(2))
        provider_tabs.add(jev_host, text='Jev（可选）')
        provider_tabs.add(deepseek_host, text='DeepSeek · 导入与抽查')
        self.deepseek_host = deepseek_host
        self.provider_tabs = provider_tabs
        ttk.Button(jev_host, text='打开 Jev 官网申请 API Key（可选）', command=lambda: webbrowser.open('https://console.typesafe.ai/')).pack(anchor='w')
        ttk.Label(jev_host, text="Jev API Key（仅用于凭证尽调筛查）").pack(anchor="w", pady=(7, 0))
        key_row = ttk.Frame(jev_host)
        key_row.pack(fill="x", pady=(5, 0))
        try:
            self.api_key = tk.StringVar(value=get_api_key())
        except Exception:
            self.api_key = tk.StringVar()
        self.key_entry = ttk.Entry(key_row, textvariable=self.api_key, show="•", width=29)
        self.key_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(key_row, text="保存密钥", command=self._save_api_key).pack(side="left", padx=5)
        ttk.Button(key_row, text="删除密钥", command=self._delete_api_key).pack(side="left")
        self.key_status = tk.StringVar()
        ttk.Label(jev_host, textvariable=self.key_status, foreground=theme.MUTED).pack(anchor="w", pady=(4, 0))
        self._refresh_key_status()
        ttk.Button(deepseek_host, text='打开 DeepSeek 开放平台申请 API Key', command=lambda: webbrowser.open('https://platform.deepseek.com/api_keys')).pack(anchor='w')
        ttk.Label(deepseek_host, text='可用于导入识别和凭证抽查。API 调用费用以平台账户为准。', wraplength=510).pack(anchor='w', pady=4)
        ttk.Label(deepseek_host, text="DeepSeek API Key").pack(anchor="w", pady=(7, 0))
        deepseek_row = ttk.Frame(deepseek_host)
        deepseek_row.pack(fill="x", pady=(5, 0))
        try:
            self.deepseek_key = tk.StringVar(value=deepseek_get_api_key())
        except Exception:
            self.deepseek_key = tk.StringVar()
        self.deepseek_entry = ttk.Entry(deepseek_row, textvariable=self.deepseek_key, show="•", width=29)
        self.deepseek_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(deepseek_row, text="保存密钥", command=self._save_deepseek_key).pack(side="left", padx=5)
        ttk.Button(deepseek_row, text="删除密钥", command=self._delete_deepseek_key).pack(side="left")
        self.deepseek_status = tk.StringVar()
        ttk.Label(deepseek_host, textvariable=self.deepseek_status, foreground=theme.MUTED).pack(anchor="w", pady=(4, 0))
        self._refresh_deepseek_status()
        self.show_key = tk.BooleanVar(value=False)
        ttk.Checkbutton(ai_tab, text="显示密钥明文", variable=self.show_key, command=self._toggle_key_visible).pack(anchor="w", pady=(2, 0))
        jev_actions = ttk.Frame(jev_host)
        jev_actions.pack(fill="x", pady=6)
        from .jev_ui import launch_connection_test
        ttk.Button(deepseek_host, text="测试 DeepSeek（虚构内容）", command=lambda: launch_connection_test(
            self, self.deepseek_status, api_key=self.deepseek_key.get(), deepseek=True)).pack(anchor="w", pady=5)
        ttk.Button(jev_actions, text="测试 Jev（虚构内容）", command=lambda: launch_connection_test(self, self.key_status)).pack(side="left")
        ttk.Label(ai_tab, text="AI 建议列使用 DeepSeek Flash。" + PRIVACY_NOTICE
            + "保存密钥后可直接建议列；也可取消 AI 改用手动核对。完整账簿的解析、预检和疑点处理均在本机完成。",
            foreground=theme.MUTED, wraplength=430, justify="left").pack(anchor="w", pady=(7, 0))
        parties_tab = ttk.Frame(tabs)
        tabs.add(parties_tab, text='尽调主体')
        self.parties_panel = RelatedPartiesPanel(parties_tab, parent)
        self.parties_panel.pack(fill='both', expand=True)
        ttk.Label(body, text="字体、滚动和表格线适用于所有窗口；凭证与首页偏好只适用于当前账套。", foreground=theme.MUTED).pack(anchor="w", pady=(14, 0))
        self.storage_toggle = ttk.Button(body, text="› 账套辅助文件说明", style="Quiet.TButton", command=self._toggle_storage_help)
        self.storage_toggle.pack(anchor="w", pady=(12, 0))
        self.storage_help = ttk.Label(body, text=(
            "账套打开时，同目录可能出现 .sqlite-wal 和 .sqlite-shm 两个辅助文件。\n"
            ".sqlite-wal：写入日志，暂存尚未合并到账套主文件的最新修改。\n"
            ".sqlite-shm：共享内存索引，帮助多个读取任务协调访问写入日志。\n"
            "它们由软件自动管理，正常关闭所有使用该账套的窗口后通常会自动清理。"
            "使用中请勿手动删除；复制或移动账套前，请先在软件内关闭该账套，"
            "避免遗漏仍保存在日志中的修改。"), style="Hint.TLabel", wraplength=550, justify="left")
        footer = ttk.Frame(self, padding=(16, 8))
        footer.pack(fill='x')
        self.finish_button = ttk.Button(footer, text="关闭", command=self._finish_if_dirty, style='Primary.TButton')
        self.finish_button.pack(side='right')
        self.discard_button = ttk.Button(footer, text='放弃未保存项', command=self.destroy)
        ttk.Label(footer, text='偏好已即时应用，关闭不会撤销。', style='Hint.TLabel').pack(side='left')
        self._initial_deferred = self._deferred_state()
        for variable in (*self.shortcut_vars.values(), self.api_key, self.deepseek_key):
            variable.trace_add('write', lambda *_: self._refresh_dirty())
        self._refresh_dirty()
        if ai:
            tabs.select(ai_host)
            provider_tabs.select(deepseek_host)
        self.update_idletasks()
        center_window(self, parent, self.winfo_reqwidth(), self.winfo_reqheight())
        self.deiconify()

    def _deferred_state(self):
        return {
            'shortcuts': {key: var.get() for key, var in self.shortcut_vars.items()},
            'api_key': self.api_key.get(), 'deepseek_key': self.deepseek_key.get(),
        }

    def _refresh_dirty(self):
        self.dirty = self._deferred_state() != self._initial_deferred
        self.finish_button.configure(text='保存更改' if self.dirty else '关闭')
        if self.dirty:
            self.discard_button.pack(side='right', padx=(0, 6))
        else:
            self.discard_button.pack_forget()

    def _finish_if_dirty(self):
        if self.dirty:
            self._finish()
        else:
            self.destroy()

    def _request_close(self):
        self._stop_shortcut_recording()
        self._refresh_dirty()
        if not self.dirty:
            self.destroy()
            return True
        choice = messagebox.askyesnocancel('设置尚未保存', '保存快捷键与 AI 配置修改？\n选择“否”仅放弃尚未保存的修改；即时生效的偏好不会回退。', parent=self)
        if choice is True:
            self._finish()
            return not self.winfo_exists()
        if choice is False:
            self.destroy()
            return True
        return False

    def _record_shortcut(self, action):
        self._stop_shortcut_recording()
        self.shortcut_status.set('请按下“' + SHORTCUT_LABELS[action] + '”的新组合键…')
        self.shortcut_buttons[action].configure(text='录制中…')
        self.shortcut_buttons[action].focus_set()
        def capture(event):
            if event.keysym == 'Escape':
                self._stop_shortcut_recording()
                self.shortcut_status.set('已取消录制')
                return 'break'
            pressed = event_shortcut(event, self.tk.call('tk', 'windowingsystem') == 'aqua')
            if not pressed or '+' not in pressed:
                return 'break'
            try:
                value = validate_shortcuts({key: pressed if key == action else var.get()
                                            for key, var in self.shortcut_vars.items()})
            except ValueError as exc:
                self.shortcut_status.set(str(exc))
                return 'break'
            self.shortcut_vars[action].set(value[action])
            self._stop_shortcut_recording()
            self.shortcut_status.set('点击“保存并完成”后生效。')
            return 'break'
        self._shortcut_recording = self.bind('<KeyPress>', capture, add='+')

    def _stop_shortcut_recording(self):
        binding = getattr(self, '_shortcut_recording', None)
        if binding:
            self.unbind('<KeyPress>', binding)
            self._shortcut_recording = None
        for button in self.shortcut_buttons.values():
            button.configure(text='录制')

    def _reset_shortcuts(self):
        self._stop_shortcut_recording()
        for key, value in DEFAULT_SHORTCUTS.items():
            self.shortcut_vars[key].set(value)
        self.shortcut_status.set('已恢复默认，点击“保存并完成”后生效。')

    def _save_book_location(self):
        self.parent.controller.preferences['book_location_mode'] = self.book_location_mode.get()
        self.parent.controller._save_preferences()

    def _choose_book_folder(self):
        self.parent.choose_book_folder()
        self.book_location_mode.set(self.parent.controller.preferences.get('book_location_mode', 'source'))
        self.book_folder_label.set(str(self.parent.controller.book_folder))

    def _toggle_storage_help(self):
        expanded = bool(self.storage_help.winfo_manager())
        self.storage_help.pack_forget() if expanded else self.storage_help.pack(anchor="w", pady=(5, 0))
        self.storage_toggle.configure(text=("›" if expanded else "⌄") + " 账套辅助文件说明")

    def _save_mode(self) -> None:
        if self.parent.store:
            self.parent.store.save_setting("voucher_open_mode", self.mode.get())

    def _save_provider(self) -> None:
        self.parent.controller.set_ai_provider("deepseek")

    def _refresh_key_status(self) -> None:
        try:
            present = bool(get_api_key())
            self.key_status.set(("密钥仅保留在本次运行内存，重启后需重新输入" if key_memory_only() else "密钥已保存到系统安全凭据库（默认以 • 隐藏，可勾选“显示明文”查看）") if present else "尚未保存密钥")
        except Exception:
            self.key_status.set("无法访问系统凭据库")

    def _refresh_deepseek_status(self) -> None:
        try:
            present = bool(deepseek_get_api_key())
            self.deepseek_status.set(("密钥仅保留在本次运行内存，重启后需重新输入" if deepseek_memory_only() else "密钥已保存到系统安全凭据库（默认以 • 隐藏，可勾选“显示明文”查看）") if present else "尚未保存密钥")
        except Exception:
            self.deepseek_status.set("无法访问系统凭据库")

    def _toggle_key_visible(self) -> None:
        show = "" if self.show_key.get() else "•"
        self.key_entry.configure(show=show)
        self.deepseek_entry.configure(show=show)

    def _save_api_key(self) -> bool:
        try:
            save_api_key(self.api_key.get())
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self)
            return False
        self.api_key.set(get_api_key())
        self._refresh_key_status()
        if hasattr(self, '_initial_deferred'):
            self._initial_deferred['api_key'] = self.api_key.get()
            self._refresh_dirty()
        return True

    def _save_deepseek_key(self) -> bool:
        try:
            deepseek_save_api_key(self.deepseek_key.get())
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self)
            return False
        self.deepseek_key.set(deepseek_get_api_key())
        self._refresh_deepseek_status()
        if hasattr(self, '_initial_deferred'):
            self._initial_deferred['deepseek_key'] = self.deepseek_key.get()
            self._refresh_dirty()
        return True

    def _finish(self) -> None:
        try:
            shortcuts = validate_shortcuts({key: var.get() for key, var in self.shortcut_vars.items()})
        except ValueError as exc:
            messagebox.showerror('快捷键无效', str(exc), parent=self)
            return
        self._stop_shortcut_recording()
        if self.api_key.get() and self.api_key.get() != get_api_key() and not self._save_api_key():
            return
        if self.deepseek_key.get() and self.deepseek_key.get() != deepseek_get_api_key() and not self._save_deepseek_key():
            return
        self.parent.controller.preferences.update(voucher_shortcuts=shortcuts)
        self.parent.controller._save_preferences()
        self._initial_deferred = self._deferred_state()
        self.dirty = False
        self.destroy()

    def _delete_api_key(self) -> None:
        try:
            delete_api_key()
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc), parent=self)
            return
        self.api_key.set("")
        self._refresh_key_status()
        if hasattr(self, '_initial_deferred'):
            self._initial_deferred['api_key'] = ''
            self._refresh_dirty()

    def _delete_deepseek_key(self) -> None:
        try:
            deepseek_delete_api_key()
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc), parent=self)
            return
        self.deepseek_key.set("")
        self._refresh_deepseek_status()
        if hasattr(self, '_initial_deferred'):
            self._initial_deferred['deepseek_key'] = ''
            self._refresh_dirty()


class RelatedPartyImportDialog(tk.Toplevel):
    """Paste names or load a spreadsheet; each first non-empty cell becomes one party."""

    def __init__(self, parent: "RelatedPartiesPanel"):
        super().__init__(parent)
        self.dialog = parent
        self.title("批量导入尽调主体")
        self.geometry("600x500")
        self.minsize(500, 400)
        self.transient(parent.winfo_toplevel())
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, foreground=theme.MUTED, wraplength=540, text="每行一个主体，例如“张三｜股东,董事｜持股30%”；也可只填名称，空白行与重复项自动忽略。"
            "支持 Excel/CSV/TXT：名称、身份、与目标公司关系；有表头时按列名识别。身份可留空，关系会保留并用于 AI 抽查。"
            "与现有名单重复或无效的条目导入时跳过。").pack(anchor="w")
        ttk.Label(body, foreground=theme.MUTED, wraplength=540, text=f"可选身份：{'、'.join(PARTY_ROLES)}").pack(anchor="w", pady=(4, 0))
        self.editor = tk.Text(body, height=11, wrap="word", undo=True)
        self.editor.pack(fill="both", expand=True, pady=(8, 6))
        self.status = tk.StringVar()
        ttk.Label(body, textvariable=self.status, foreground=theme.MUTED).pack(anchor="w")
        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="从文件导入…", command=self._load_file).pack(side="left")
        ttk.Button(actions, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(actions, text="导入名单", command=self._import).pack(side="right", padx=6)
        self.editor.bind("<KeyRelease>", lambda _e: self._refresh_count())
        self.grab_set()

    def _entries(self) -> list[tuple[str, list[str], str]]:
        return parse_party_records(self.editor.get("1.0", "end-1c"))

    def _refresh_count(self) -> None:
        self.status.set(f"当前识别到 {len(self._entries())} 个主体")

    def _load_file(self) -> None:
        path = filedialog.askopenfilename(parent=self, title="选择尽调主体清单文件",
            filetypes=[("表格与文本", "*.xlsx *.xlsm *.xls *.csv *.txt"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            entries = party_records_from_file(path)
        except Exception as exc:
            messagebox.showerror("读取失败", str(exc), parent=self)
            return
        if not entries:
            messagebox.showinfo("没有可导入的主体", "文件中没有读到非空内容。", parent=self)
            return
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", "\n".join(name + (f"｜{','.join(roles)}｜{relation}" if roles or relation else "")
                                          for name, roles, relation in entries))
        self._refresh_count()
        self.status.set(f"已从文件读取 {len(entries)} 个主体，可先修改再导入")

    def _import(self) -> None:
        if not self.dialog.parent.store:
            return
        entries = self._entries()
        if not entries:
            messagebox.showinfo("没有可导入的主体", "请先粘贴名称（每行一个，可选“｜身份”）或从文件读取。", parent=self)
            return
        added, skipped = 0, 0
        for name, roles, relation in entries:
            try:
                self.dialog.parent.store.save_related_party(name, [], "", None, roles, relation)
                added += 1
            except ValueError:
                skipped += 1
        self.dialog._refresh()
        messagebox.showinfo("导入完成", f"新增 {added} 条，跳过重复或无效 {skipped} 条。", parent=self)
        self.destroy()


class RelatedPartiesPanel(ttk.Frame):
    """手动维护尽调主体：输入只保留名称与关系；身份／别名经批量导入设置。

    Frame 形态以便同时用于独立对话框与设置对话框标签页。"""

    def __init__(self, master, parent: "App", on_close=None):
        super().__init__(master, padding=12)
        self.parent = parent
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        notice = ttk.Label(self, text="手动输入只需名称与关系。AI 抽查时，当前账套名单中的名称、别名、身份及“与目标公司关系”"
            "会随凭证发送到本次使用的模型（Jev 或 DeepSeek），备注不发送。"
            "名单用于识别交易主体与关联资金往来；客户、供应商等不会仅因入选名单就被认定为关联方。",
            foreground=theme.MUTED, wraplength=620, justify="left")
        notice.grid(row=0, column=0, sticky="ew")
        notice.bind("<Configure>", lambda event: notice.configure(wraplength=max(200, min(620, event.width))))
        table = ttk.Frame(self)
        table.grid(row=1, column=0, sticky="nsew", pady=(8, 10))
        self.view = tree(table, [("name", "名称", 205), ("relation", "与目标公司关系", 245), ("roles", "身份", 140)])
        self.view.configure(height=9)
        self.view.bind("<<TreeviewSelect>>", self._select)
        form = ttk.Frame(self)
        form.grid(row=2, column=0, sticky="ew")
        ttk.Label(form, text="名称").grid(row=0, column=0, sticky="w")
        self.name_var = tk.StringVar()
        self.name_entry = ttk.Entry(form, textvariable=self.name_var)
        self.name_entry.grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Label(form, text="与目标公司关系").grid(row=1, column=0, sticky="w")
        self.relation_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.relation_var).grid(row=1, column=1, sticky="ew", pady=3)
        form.columnconfigure(1, weight=1)
        buttons = ttk.Frame(self)
        buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(buttons, text="新增", command=self._clear).pack(side="left")
        ttk.Button(buttons, text="批量导入", command=lambda: RelatedPartyImportDialog(self)).pack(side="left", padx=6)
        ttk.Button(buttons, text="删除所选", command=self._delete, style="Danger.TButton").pack(side="left")
        if on_close is not None:
            ttk.Button(buttons, text="完成", command=on_close).pack(side="right")
        ttk.Button(buttons, text="保存", command=self._save, style="Accent.TButton").pack(side="right", padx=(0, 6))
        self._refresh()

    def _refresh(self) -> None:
        self.view.delete(*self.view.get_children())
        if not self.parent.store:
            return
        for row in self.parent.store.related_parties():
            roles = "、".join(json.loads(row["roles_json"])) if "roles_json" in row.keys() else ""
            relation = row["relation"].replace("\n", " ")[:60] if "relation" in row.keys() else ""
            self.view.insert("", "end", iid=str(row["id"]), values=(row["name"], relation, roles))
        self.parent.refresh_related_indicators()

    def _select(self, _event: object) -> None:
        if not self.parent.store:
            return
        selected = self.view.selection()
        if not selected:
            return
        row = next((item for item in self.parent.store.related_parties() if item["id"] == int(selected[0])), None)
        if row is None:
            return
        self.name_var.set(row["name"])
        self.relation_var.set(row["relation"] if "relation" in row.keys() else "")

    def _clear(self) -> None:
        selected = self.view.selection()
        if selected:
            self.view.selection_remove(*selected)
        self.name_var.set("")
        self.relation_var.set("")
        self.name_entry.focus_set()

    def _save(self) -> None:
        if not self.parent.store:
            return
        selected = self.view.selection()
        party_id = int(selected[0]) if selected else None
        # 只改名称与关系；身份、别名、备注保留原值（身份与别名可经批量导入维护）。
        roles: list[str] = []
        aliases: list[str] = []
        note = ""
        if party_id is not None:
            row = next((item for item in self.parent.store.related_parties() if item["id"] == party_id), None)
            if row is not None:
                roles = json.loads(row["roles_json"]) if "roles_json" in row.keys() else []
                aliases = json.loads(row["aliases_json"])
                note = row["note"]
        try:
            saved_id = self.parent.store.save_related_party(self.name_var.get(), aliases, note, party_id, roles,
                self.relation_var.get())
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self)
            return
        self._refresh()
        self.view.selection_set(str(saved_id))
        self.view.see(str(saved_id))

    def _delete(self) -> None:
        if not self.parent.store:
            return
        selected = self.view.selection()
        if selected and messagebox.askyesno("删除尽调主体", "确定从当前项目删除这条用户维护的尽调主体记录吗？", parent=self):
            self.parent.store.delete_related_party(int(selected[0]))
            self._clear()
            self._refresh()


class RelatedPartiesDialog(tk.Toplevel):
    """独立窗口形态的尽调主体名单（侧栏入口保留）。"""

    def __init__(self, parent: "App"):
        super().__init__(parent)
        self.withdraw()
        self.parent = parent
        self.title("当前项目 · 尽调主体名单")
        self.transient(parent)
        self.panel = RelatedPartiesPanel(self, parent, on_close=self.destroy)
        self.panel.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda _event: self.destroy())
        self.minsize(530, 315)
        center_window(self, parent, 700, 520)
        self.deiconify()
        self.grab_set()
        self.panel.name_entry.focus_set()


class ReconciliationDialog(tk.Toplevel):
    """Confirm source scope and explicit statement-item/account mappings."""

    LABELS = {"balance_sheet": "资产负债表", "income_statement": "利润表"}

    def __init__(self, parent: "App"):
        super().__init__(parent)
        self.parent = parent
        self.store = parent.store
        self.plan = load_plan(self.store)
        self.sources = {row["id"]: row for row in self.store.sources()}
        self.title("核对范围 · 当前项目")
        self.geometry("940x720")
        self.minsize(760, 580)
        self.transient(parent)
        self.source_options: dict[str, dict[str, int | None]] = {}
        for kind in ("balance", *REPORT_KINDS):
            self.source_options[kind] = {"不参与": None}
            for source in self.sources.values():
                if source["kind"] == kind:
                    self.source_options[kind][f'{source["id"]}: {source["filename"]}/{source["sheet"]}'] = source["id"]
        self.entry_rows = [source for source in self.sources.values() if source["kind"] == "entry"]
        self.year_var = tk.StringVar(value=self.plan.get("year", ""))
        self.period_var = tk.StringVar(value=self.plan.get("period", ""))
        self.balance_var = tk.StringVar(value=self._display_source("balance", self.plan.get("balance_source_id")))
        self.report_vars = {kind: tk.StringVar(value=self._display_source(kind, self.plan.get(kind, {}).get("source_id"))) for kind in REPORT_KINDS}
        self.amount_vars = {kind: tk.StringVar(value="") for kind in REPORT_KINDS}
        self.amount_options: dict[str, dict[str, int]] = {kind: {} for kind in REPORT_KINDS}
        self.amount_combos: dict[str, ttk.Combobox] = {}
        self.map_kind = tk.StringVar(value="资产负债表")
        self.map_row = tk.StringVar()
        self.direction = tk.StringVar(value="debit")
        self.row_options: dict[str, tuple[int, str]] = {}
        self.mappings = [dict(item) for item in self.plan.get("mappings", [])]
        self._layout()
        for kind in REPORT_KINDS:
            self._refresh_amount_choices(kind, self.plan.get(kind, {}).get("amount_column", 1))
        self._refresh_rows()
        self._refresh_mappings()
        self.grab_set()

    def _display_source(self, kind: str, source_id: int | None) -> str:
        return next((label for label, value in self.source_options[kind].items() if value == source_id), "不参与")

    def _selected_source(self, kind: str) -> int | None:
        variable = self.balance_var if kind == "balance" else self.report_vars[kind]
        return self.source_options[kind].get(variable.get())

    def _layout(self) -> None:
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="仅比较您确认的同一期间和来源；差异不会修改或阻止查看账簿。", foreground=theme.MUTED).pack(anchor="w")
        period_row = ttk.Frame(body)
        period_row.pack(fill="x", pady=(10, 5))
        ttk.Label(period_row, text="会计年度").pack(side="left")
        ttk.Entry(period_row, textvariable=self.year_var, width=8).pack(side="left", padx=(5, 18))
        ttk.Label(period_row, text="会计期间").pack(side="left")
        ttk.Entry(period_row, textvariable=self.period_var, width=5).pack(side="left", padx=5)
        ttk.Label(period_row, text="利润表金额列也按此期间比较；累计列请先确认对应口径。", foreground=theme.MUTED).pack(side="left", padx=16)
        ttk.Label(body, text="参与核对的明细来源（可多选）").pack(anchor="w")
        self.entry_list = tk.Listbox(body, selectmode="multiple", exportselection=False, height=3)
        self.entry_list.pack(fill="x", pady=(3, 8))
        for index, source in enumerate(self.entry_rows):
            self.entry_list.insert("end", f'{source["id"]}: {source["filename"]}/{source["sheet"]}')
            if source["id"] in self.plan.get("entry_source_ids", []):
                self.entry_list.selection_set(index)
        for kind, label in (("balance", "科目余额表"), ("balance_sheet", "资产负债表"), ("income_statement", "利润表")):
            row = ttk.Frame(body)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label, width=11).pack(side="left")
            variable = self.balance_var if kind == "balance" else self.report_vars[kind]
            combo = ttk.Combobox(row, textvariable=variable, values=list(self.source_options[kind]), state="readonly", width=20)
            combo.pack(side="left", fill="x", expand=True)
            if kind in REPORT_KINDS:
                combo.bind("<<ComboboxSelected>>", lambda _event, report_kind=kind: (self._refresh_amount_choices(report_kind), self._refresh_rows()))
                ttk.Label(row, text="金额列").pack(side="left", padx=(12, 4))
                amount_combo = ttk.Combobox(row, textvariable=self.amount_vars[kind], state="readonly", width=19)
                amount_combo.pack(side="left")
                self.amount_combos[kind] = amount_combo
        ttk.Separator(body).pack(fill="x", pady=4)
        self.mapping_toggle = ttk.Button(body, command=self._toggle_mapping, style="Ghost.TButton")
        self.mapping_toggle.pack(anchor="w")
        footer = ttk.Frame(body)
        footer.pack(side='bottom', fill='x', pady=(5, 0))
        self.mapping_editor = editor = ttk.Frame(body)
        editor.pack(fill="both", expand=True, pady=5)
        editor.columnconfigure(0, weight=5)
        editor.columnconfigure(1, weight=4)
        editor.rowconfigure(0, weight=1)
        left = ttk.Frame(editor)
        left.grid(row=0, column=0, sticky="nsew")
        left.pack_propagate(False)
        controls = ttk.Frame(left)
        controls.pack(fill="x")
        ttk.Combobox(controls, textvariable=self.map_kind, values=list(self.LABELS.values()), state="readonly", width=18).pack(side="left")
        self.map_kind.trace_add("write", lambda *_: self._refresh_rows())
        self.row_combo = ttk.Combobox(controls, textvariable=self.map_row, state="readonly", width=45)
        self.row_combo.pack(side="left", fill="x", expand=True, padx=(6, 0))
        ttk.Label(left, text="对应科目（点击可逐项多选）").pack(anchor="w", pady=(8, 2))
        self.account_rows = self.store.db.execute("SELECT key,code,name FROM accounts ORDER BY code,name").fetchall()
        self.account_list = tk.Listbox(left, selectmode="multiple", exportselection=False, height=8)
        self.account_list.pack(fill="both", expand=True)
        for row in self.account_rows:
            self.account_list.insert("end", f'{row["code"]} {row["name"]}'.strip())
        action = ttk.Frame(left)
        action.pack(side="bottom", fill="x", before=self.account_list, pady=(5, 0))
        self.direction_example = ttk.Label(left, style="Hint.TLabel")
        self.direction_example.pack(side="bottom", anchor="w", before=self.account_list)
        self.direction.trace_add("write", self._direction_example)
        self.account_list.bind("<<ListboxSelect>>", self._direction_example)
        self._direction_example()
        ttk.Label(action, text="方向").pack(side="left")
        ttk.Radiobutton(action, text="借方－贷方", variable=self.direction, value="debit").pack(side="left", padx=6)
        ttk.Radiobutton(action, text="贷方－借方", variable=self.direction, value="credit").pack(side="left", padx=6)
        ttk.Button(action, text="更新对应", width=0, command=self._add_mapping).pack(side="right")
        right = ttk.Frame(editor)
        right.grid(row=0, column=1, sticky="nsew", padx=(12, 0))
        right.pack_propagate(False)
        ttk.Label(right, text="已确认对应").pack(anchor="w")
        self.mapping_view = ttk.Treeview(right, columns=("report", "item", "accounts", "direction"), show="headings", height=11)
        for key, title, width in (("report", "报表", 95), ("item", "项目／原行", 165), ("accounts", "科目", 210), ("direction", "方向", 85)):
            self.mapping_view.heading(key, text=title)
            self.mapping_view.column(key, width=width, stretch=key == "accounts")
        self.mapping_view.bind("<<TreeviewSelect>>", self._choose_mapping)
        ttk.Button(right, text="删除所选对应", command=self._remove_mapping).pack(anchor="e", pady=(5, 0))
        xscroll = ttk.Scrollbar(right, orient="horizontal", command=self.mapping_view.xview)
        self.mapping_view.configure(xscrollcommand=xscroll.set)
        xscroll.pack(side="bottom", fill="x")
        yscroll = ttk.Scrollbar(right, orient="vertical", command=self.mapping_view.yview)
        self.mapping_view.configure(yscrollcommand=yscroll.set)
        yscroll.pack(side="right", fill="y")
        self.mapping_view.pack(fill="both", expand=True)
        ttk.Button(footer, text="取消", width=0, command=self.destroy).pack(side="right", padx=(6, 0))
        self.mapping_footer = footer
        ttk.Button(footer, text="保存并核对", width=0, style="Accent.TButton", command=self._save).pack(side="right")
        self.scope_hint = ttk.Label(footer, style="Hint.TLabel", wraplength=540)
        self.scope_hint.pack(side="left")
        self.entry_list.bind("<<ListboxSelect>>", self._update_scope_hint)
        for var in (self.year_var, self.period_var, self.balance_var, *self.report_vars.values(), *self.amount_vars.values()):
            var.trace_add("write", self._update_scope_hint)
        self._update_scope_hint()

    def _direction_example(self, *_):
        count = len(self.account_list.curselection())
        formula = "100 − 30 = 70" if self.direction.get() == "debit" else "30 − 100 = −70"
        self.direction_example.configure(text=f"已选 {count} 个科目 · 示例：借 100、贷 30，取值 {formula}")

    def _toggle_mapping(self):
        if self.mapping_editor.winfo_manager():
            self.mapping_editor.pack_forget()
        else:
            self.mapping_editor.pack(fill="both", expand=True, pady=5)
        self._update_scope_hint()

    def _update_scope_hint(self, *_):
        active = sum(m.get('source_id') == self._selected_source(m['kind']) for m in self.mappings)
        arrow = '▾' if self.mapping_editor.winfo_manager() else '▸'
        self.mapping_toggle.configure(text=f'{arrow} 报表项目与科目对应（{active} 项） · 手动对应，不合并父子科目')
        amounts = ' / '.join(v.get() for k, v in self.amount_vars.items() if self._selected_source(k))
        sources = sum(bool(self._selected_source(k)) for k in ('balance', *REPORT_KINDS))
        period = " ".join(value + unit for value, unit in ((self.year_var.get(), "年"), (self.period_var.get(), "期")) if value)
        self.scope_hint.configure(text=f"{period or '未选期间'} · "
            f"{len(self.entry_list.curselection())} 份明细 · {sources} 份余额表及报表 · {active} 项对应  {amounts}")

    def _refresh_rows(self) -> None:
        kind = next((code for code, label in self.LABELS.items() if label == self.map_kind.get()), "balance_sheet")
        source_id = self._selected_source(kind)
        self.row_options = {}
        if source_id is not None:
            for row in self.store.report_rows(source_id):
                for side in (("left", "right") if kind == "balance_sheet" else ("left",)):
                    item = row[f"{side}_item"]
                    if item:
                        label = f'{row["row_no"]} 行 · {"左" if side == "left" else "右"} · {item}'
                        self.row_options[label] = (row["row_no"], side)
        self.row_combo.configure(values=list(self.row_options))
        if self.map_row.get() not in self.row_options:
            self.map_row.set(next(iter(self.row_options), ""))

    def _refresh_amount_choices(self, kind: str, preferred: int | None = None) -> None:
        source_id = self._selected_source(kind)
        options: dict[str, int] = {}
        if source_id is not None:
            metadata = json.loads(self.sources[source_id]["mapping_json"])
            fields, headers = metadata.get("mapping", {}), metadata.get("headers", [])
            for number in (1, 2, 3):
                index = fields.get(f"left_amount_{number}")
                if index is not None:
                    header = headers[index] if index < len(headers) else ""
                    options[f"{number}：{header or '金额'}"] = number
        self.amount_options[kind] = options
        self.amount_combos[kind].configure(values=list(options))
        desired = preferred if preferred is not None else self.amount_options[kind].get(self.amount_vars[kind].get(), 1)
        self.amount_vars[kind].set(next((label for label, number in options.items() if number == desired), next(iter(options), "")))

    def _refresh_mappings(self) -> None:
        self._update_scope_hint()
        self.mapping_view.delete(*self.mapping_view.get_children())
        for index, mapping in enumerate(self.mappings):
            source = self.sources.get(mapping.get("source_id"))
            item = f'{mapping.get("row_no")} 行 · {mapping.get("side")}'
            if source:
                row = next((r for r in self.store.report_rows(source["id"]) if r["row_no"] == mapping.get("row_no")), None)
                if row:
                    item += f' · {row[mapping["side"] + "_item"]}'
            names = []
            for account in self.account_rows:
                if account["key"] in mapping.get("accounts", []):
                    names.append(account["code"] or account["name"])
            self.mapping_view.insert("", "end", iid=str(index), values=(self.LABELS.get(mapping["kind"], mapping["kind"]), item, ", ".join(names), "借－贷" if mapping["direction"] == "debit" else "贷－借"))

    def _add_mapping(self) -> None:
        kind = next((code for code, label in self.LABELS.items() if label == self.map_kind.get()), "balance_sheet")
        source_id = self._selected_source(kind)
        position = self.row_options.get(self.map_row.get())
        accounts = [self.account_rows[index]["key"] for index in self.account_list.curselection()]
        if source_id is None or position is None or not accounts:
            messagebox.showinfo("对应关系不完整", "请选择报表、项目行和至少一个科目。", parent=self)
            return
        row_no, side = position
        item = {"kind": kind, "source_id": source_id, "row_no": row_no, "side": side, "accounts": accounts, "direction": self.direction.get()}
        self.mappings = [old for old in self.mappings if (old.get("kind"), old.get("source_id"), old.get("row_no"), old.get("side")) != (kind, source_id, row_no, side)]
        self.mappings.append(item)
        self._refresh_mappings()

    def _choose_mapping(self, _event: object) -> None:
        selection = self.mapping_view.selection()
        if not selection:
            return
        mapping = self.mappings[int(selection[0])]
        self.map_kind.set(self.LABELS[mapping["kind"]])
        self._refresh_rows()
        target = next((label for label, position in self.row_options.items() if position == (mapping["row_no"], mapping["side"])), "")
        self.map_row.set(target)
        self.account_list.selection_clear(0, "end")
        for index, account in enumerate(self.account_rows):
            if account["key"] in mapping["accounts"]:
                self.account_list.selection_set(index)
        self.direction.set(mapping["direction"])

    def _remove_mapping(self) -> None:
        selection = self.mapping_view.selection()
        if selection:
            del self.mappings[int(selection[0])]
            self._refresh_mappings()

    def _save(self) -> None:
        plan = empty_plan()
        plan["year"], plan["period"] = self.year_var.get().strip(), self.period_var.get().strip()
        plan["entry_source_ids"] = [self.entry_rows[index]["id"] for index in self.entry_list.curselection()]
        plan["balance_source_id"] = self._selected_source("balance")
        for kind in REPORT_KINDS:
            plan[kind] = {"source_id": self._selected_source(kind), "amount_column": self.amount_options[kind].get(self.amount_vars[kind].get(), 1)}
        plan["mappings"] = [mapping for mapping in self.mappings if mapping.get("source_id") == plan[mapping["kind"]]["source_id"]]
        try:
            save_plan(self.store, plan)
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self)
            return
        self.destroy()
        self.parent.refresh_all()


class PrecheckDetailWindow(tk.Toplevel):
    """导入后随时查看某张表保存的预检报告：结论、统计与疑点明细（只读）。"""

    LEVEL_LABELS = {SEVERITY_CRITICAL: "关键", SEVERITY_WARNING: "提醒", "info": "说明"}

    def __init__(self, parent, record: sqlite3.Row | None, source: sqlite3.Row):
        super().__init__(parent)
        self.title(f"导入预检 · {source['filename']} / {source['sheet']}")
        self.geometry("880x520")
        self.minsize(660, 400)
        self.transient(parent.winfo_toplevel())
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        for label, field in (("原始路径", "original_path"), ("SHA-256", "sha256")):
            row = ttk.Frame(body)
            row.pack(fill="x")
            ttk.Label(row, text=label, width=10).pack(side="left")
            entry = ttk.Entry(row)
            entry.insert(0, source[field] or "")
            entry.configure(state="readonly")
            entry.pack(side="left", fill="x", expand=True)
        if record is None:
            ttk.Label(body, text="这条导入记录来自旧版导入，没有保存预检报告；它保持原样，不追认已通过新校验。",
                foreground=theme.MUTED, wraplength=760).pack(anchor="w")
            ttk.Button(body, text="关闭", command=self.destroy).pack(anchor="e", pady=10)
            self.grab_set()
            return
        stats = PrecheckStats.from_json(json.loads(record["stats_json"]))
        try:
            issues = json.loads(record["issues_json"]) or []
        except (TypeError, ValueError):
            issues = []
        header = (f"预检结论：{record['verdict']}\n"
                  f"表头第 {record['header_row']} 行 · 拟导入 {stats.imported_rows} 行 · 待处理 {stats.pending_rows} 行 · "
                  f"排除 {stats.excluded_total} 行（{stats.exclusion_line() or '无'}）")
        if source["kind"] == "entry":
            header += f"\n借方合计 {format_money(stats.debit_cents, comma=True)} · 贷方合计 {format_money(stats.credit_cents, comma=True)}"
        header += f"\n疑点 {len(issues)} 条（关键 {sum(i.get('severity') == SEVERITY_CRITICAL for i in issues)} · 提醒 {sum(i.get('severity') == SEVERITY_WARNING for i in issues)}）"
        ttk.Label(body, text=header, foreground=theme.INK, justify="left", wraplength=800).pack(anchor="w")
        self.view = tree(body, [("level", "级别", 55), ("row", "行", 55), ("reason", "问题原因", 330), ("interp", "当前解释", 150), ("action", "说明", 220)])
        for issue in issues:
            self.view.insert("", "end", values=(self.LEVEL_LABELS.get(issue.get("severity"), issue.get("severity", "")),
                issue.get("row_no") or "", issue.get("reason", ""), issue.get("interpretation", ""), issue.get("action", "")))
        footer = ttk.Frame(body)
        footer.pack(fill="x", pady=(10, 0))
        ttk.Label(footer, text="预检报告在导入时保存；此处只读，修改列设置需重新导入该表。", foreground=theme.MUTED).pack(side="left")
        ttk.Button(footer, text="关闭", command=self.destroy).pack(side="right")
        self.grab_set()


class ImportDialog(tk.Toplevel):
    def __init__(self, parent: "App", path: Path, *, spec=None, sheet_name=None, on_save=None):
        super().__init__(parent)
        self.parent = parent
        self.path = path
        self.on_save = on_save
        self.tasks = BackgroundTasks(self)
        self.large_file = requires_background([path])
        self.stop_requested = Event()
        self.working = False
        self.sheet_names = [sheet_name] if sheet_name else ([] if self.large_file else sheet_names(path))
        self.title("导入资料 · 核对每列含义")
        width = min(960, max(600, self.winfo_screenwidth() - 80))
        height = min(780, max(500, self.winfo_screenheight() - 150))
        self.geometry(f"{width}x{height}")
        self.transient(parent)
        self.grab_set()
        self.sheet = tk.StringVar(value=sheet_name or (self.sheet_names[0] if self.sheet_names else ""))
        self.kind = tk.StringVar(value="明细账／序时账")
        self.split_year = tk.StringVar(value=str(spec.calendar_year) if spec and spec.calendar_year else "")
        self.header = tk.StringVar(value="1")
        self.columns: list[str] = []
        self.vars: dict[str, tk.StringVar] = {}
        self._ai_review = None
        self._explicit_header = False
        self._layout()
        if spec is not None:
            self.kind.set(BatchImportDialog.LABELS[spec.kind])
            self.header.set(str(spec.header_row))
            self.refresh_preview(manual=True, mapping=spec.mapping)
        elif self.sheet.get():
            if self.large_file:
                self.refresh_preview(manual=on_save is not None, auto_kind=True)
            else:
                self._auto_kind_for_sheet()
                self.refresh_preview(manual=on_save is not None)
        else:
            self.import_button.configure(state="disabled")
            self.tasks.submit('sheets', lambda cancelled, report: sheet_names(path), self._sheets_ready,
                lambda exc: self.import_note.configure(text=f"读取失败：{exc}"))
        self.protocol("WM_DELETE_WINDOW", self._close_import)
        self.bind("<Destroy>", self._destroy_import, add="+")

    def _sheets_ready(self, names):
        self.sheet_names = names
        self.sheet_combo.configure(values=names)
        if names:
            self.sheet.set(names[0])
            self.refresh_preview(auto_kind=True)

    def _close_import(self):
        if self.working:
            self.stop_requested.set()
            self.import_note.configure(text="正在停止；当前未完成的工作表不会写入。")
        else:
            self.destroy()

    def _destroy_import(self, event):
        if event.widget is self:
            self.stop_requested.set()
            if getattr(self.parent, 'import_owner', None) is self:
                self.parent.import_busy = False
                self.parent.import_owner = None

    def _auto_kind_for_sheet(self) -> None:
        templates = self.parent.store.template_candidates() if self.parent.store else None
        spec = classify_sheet(self.path, self.sheet.get(), templates)
        if spec is not None:
            self.kind.set({"entry": "明细账／序时账", "balance": "科目余额表", "balance_sheet": "资产负债表", "income_statement": "利润表"}[spec.kind])

    def _layout(self) -> None:
        top = ttk.Frame(self, padding=12)
        top.pack(fill="x")
        ttk.Label(top, text=self.path.name, font=("", 14, "bold")).pack(anchor="w", pady=(0, 10))
        row = ttk.Frame(top)
        row.pack(fill="x")
        ttk.Label(row, text="工作表").pack(side="left")
        sheet = ttk.Combobox(row, textvariable=self.sheet, values=self.sheet_names, state="disabled" if self.on_save else "readonly", width=25)
        sheet.pack(side="left", padx=(6, 18))
        self.sheet_combo = sheet
        sheet.bind("<<ComboboxSelected>>", lambda _e: self.refresh_preview(auto_kind=True))
        ttk.Label(row, text="表类型").pack(side="left")
        kind = ttk.Combobox(row, textvariable=self.kind, values=("明细账／序时账", "科目余额表", "资产负债表", "利润表"), state="readonly", width=16)
        kind.pack(side="left", padx=(6, 18))
        kind.bind("<<ComboboxSelected>>", lambda _e: self.refresh_preview())
        header_actions = ttk.Frame(top)
        header_actions.pack(fill="x", pady=(8, 0))
        ttk.Label(header_actions, text="表头行号").pack(side="left")
        ttk.Entry(header_actions, textvariable=self.header, width=5).pack(side="left", padx=6)
        ttk.Button(header_actions, text="按行号读取表头", command=self._read_header).pack(side="left", padx=5)
        self.ai_button = ttk.Button(header_actions, text="AI 建议列（可选）", command=self._offer_ai)
        if not self.on_save:
            self.ai_button.pack(side="right")
            ttk.Button(header_actions, text="复制给我的 Agent", command=lambda: copy_agent_task(self, [(self.path, self.sheet.get())])).pack(side="right", padx=5)
        ttk.Label(top, text="先看原表，再确认每个字段对应的列。〔空〕与原表的 0 分开显示。", foreground=theme.MUTED).pack(anchor="w", pady=(8, 0))
        self.preview = tk.Text(self, height=5, wrap="none", state="disabled", font="TkFixedFont")
        self.preview.pack(fill="x", padx=12, pady=8)
        bottom = ttk.Frame(self, padding=12)
        bottom.pack(side="bottom", fill="x")
        self.import_note = ttk.Label(bottom, text="账簿空白/小计行会跳过；请确认借贷列不是余额列。", foreground=theme.WARNING, wraplength=460)
        self.import_note.pack(side="left")
        ttk.Button(bottom, text="取消", command=self._close_import).pack(side="right", padx=4)
        self.import_button = ttk.Button(bottom, text="保存列设置" if self.on_save else "确认并导入", command=self.import_now)
        self.import_button.pack(side="right", padx=4)
        map_holder = ttk.Frame(self)
        map_holder.pack(fill="both", expand=True, padx=12, pady=4)
        self.map_canvas = tk.Canvas(map_holder, highlightthickness=0, background=theme.SUNKEN)
        map_scroll = ttk.Scrollbar(map_holder, orient="vertical", command=self.map_canvas.yview)
        self.map_canvas.configure(yscrollcommand=map_scroll.set)
        self.map_canvas.pack(side="left", fill="both", expand=True)
        map_scroll.pack(side="right", fill="y")
        self.map_frame = ttk.LabelFrame(self.map_canvas, text="每一列的含义 · 可滚动", padding=12)
        self.map_window = self.map_canvas.create_window((0, 0), window=self.map_frame, anchor="nw")
        self.map_frame.bind("<Configure>", lambda _event: self.map_canvas.configure(scrollregion=self.map_canvas.bbox("all")))
        self.map_canvas.bind("<Configure>", lambda event: self.map_canvas.itemconfigure(self.map_window, width=event.width))

    def _read_header(self):
        self._explicit_header = True
        self.refresh_preview(manual=True)

    def _editor_signature(self):
        return (self.sheet.get(), self.kind.get(), self.header.get(), self.split_year.get(),
                tuple((field, var.get()) for field, var in self.vars.items()))

    def _offer_ai(self) -> None:
        if self.tasks.busy('review_ai') or self.working:
            return
        label, suggest, get_key = ai_tools(self.parent.controller)
        api_key = get_key()
        if not api_key:
            self.grab_release()
            settings = SettingsDialog(self.parent, ai=True)
            self.wait_window(settings)
            if not self.winfo_exists():
                return
            self.grab_set()
            api_key = get_key()
            if not api_key:
                self.import_note.configure(text="尚未设置 AI；可手动设置，或复制提示词给 Agent。")
                return
        try:
            header_row = int(self.header.get()) if self._explicit_header else None
        except ValueError:
            self.import_note.configure(text="表头行号必须为正整数")
            return
        signature = self._editor_signature()
        path, sheet, kind = self.path, self.sheet.get(), self.kind_code()
        if self.parent.store and self.parent.store.setting('send_policy') in ('local', 'jev'):
            self.import_note.configure(text='账套外发设置未允许 DeepSeek。')
            return
        detail = PRIVACY_NOTICE if header_row is None else f"仅发送手动指定的第 {header_row} 行表头，最多 40 列，每格 60 字。"
        if not messagebox.askokcancel('确认发送给 DeepSeek', f'{path.name} / {sheet}\n{detail}', parent=self, default='cancel'):
            return
        self.ai_button.configure(state="disabled", text="正在审查…")
        self.import_button.configure(state="disabled")
        self.import_note.configure(text=f"{label} 正在分析前 20 行与合并单元格，并在本机整表预检…")

        def restore():
            self.ai_button.configure(state="normal", text="AI 建议列（可选）")
            self.import_button.configure(state="normal")

        def done(review):
            restore()
            if signature != self._editor_signature():
                self.import_note.configure(text="列设置已改变，未应用刚才的 AI 建议；可重新审查。")
                return
            self._ai_review = review
            self.kind.set(BatchImportDialog.LABELS[review.spec.kind])
            self.header.set(str(review.spec.header_row))
            self.refresh_preview(manual=True, mapping=review.spec.mapping)

        def failed(exc):
            restore()
            self.import_note.configure(text="审查未完成：" + redact_error(exc, api_key) + "；可复制提示词给 Agent。")

        self.tasks.submit('review_ai', lambda stop, report: review_sheet(path, sheet, stop, report,
            suggest=suggest, api_key=api_key, header_row=header_row,
            kind=kind if header_row is not None else None), done, failed)

    def refresh_preview(self, manual: bool = False, *, auto_kind=False, mapping=None) -> None:
        if self.working:
            return
        self.tasks.cancel('preview')
        path, sheet, kind = self.path, self.sheet.get(), self.kind_code()
        try:
            row_no = int(self.header.get()) if manual else 1
        except ValueError:
            self.import_note.configure(text="表头行号必须为正整数")
            return
        templates = self.parent.store.template_candidates() if self.parent.store else None
        def query(cancelled, report):
            return preview_data(path, sheet, kind, manual, row_no, cancelled,
                auto_kind=auto_kind, templates=templates, mapping=mapping)
        if self.large_file:
            self.import_button.configure(state="disabled")
            self.import_note.configure(text="正在本机读取表头和预览…")
            self.tasks.submit('preview', query, self._render_preview,
                lambda exc: self.import_note.configure(text=f"读取失败，可重新读取：{exc}"))
        else:
            try:
                self._render_preview(query(Event(), lambda _: None))
            except Exception as exc:
                messagebox.showerror("读取失败", str(exc), parent=self)

    def _render_preview(self, result):
        row_no, headers, guess, preview, kind = result
        self.kind.set(BatchImportDialog.LABELS[kind])
        self.header.set(str(row_no))
        self.columns = [f"{i+1}: {name or '(空列)'}" for i, name in enumerate(headers)]
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self.preview.insert("1.0", preview)
        self.preview.configure(state="disabled")
        self.import_button.configure(state="normal")
        for child in self.map_frame.winfo_children():
            child.destroy()
        self.vars.clear()
        kind_code = kind
        if kind_code in REPORT_KINDS:
            fields = ("left_item", "left_amount_1", "left_amount_2", "left_amount_3", "right_item", "right_amount_1", "right_amount_2", "right_amount_3") if kind_code == "balance_sheet" else ("left_item", "left_amount_1", "left_amount_2", "left_amount_3")
            self.import_note.configure(text="报表保留原行序、标题和小计；空白金额与零值分开保存，不做勾稽核对。")
        else:
            fields = ("date", "fiscal_year", "period", "day", "signed_amount", "voucher_type", "voucher_no", "account_code", "account_name", "summary", "debit", "credit", "amount", "direction", "counterparty", "auxiliary", "currency", "original_amount", "maker") if kind_code == "entry" else ("account_code", "account_name", "opening_debit", "opening_credit", "opening_balance", "opening_direction", "period_debit", "period_credit", "year_debit", "year_credit", "closing_debit", "closing_credit", "closing_balance", "closing_direction", "direction")
            self.import_note.configure(text="空白/小计行会跳过；金额单列时须同时选借贷方向列。")
        columns_per_row = 1 if self.parent.controller.font_size >= 17 else 2
        if kind_code == 'entry':
            samples = ttk.Frame(self.map_frame)
            samples.grid(row=0,column=0,columnspan=2,sticky='ew')
            ttk.Label(samples,text='金额   借 120 ｜ 贷 30     或   贷 ｜ 30     或   +120 / −30（借正贷负）').pack(anchor='w')
            ttk.Label(samples,text='日期   2025-12-31   或   年 ｜ 月 ｜ 日   或   月 ｜ 日，指定年份').pack(side='left')
            ttk.Entry(samples,textvariable=self.split_year,width=6).pack(side='left')
        for n, field in enumerate(fields):
            r, c = divmod(n, columns_per_row)
            r += 1
            cell = ttk.Frame(self.map_frame)
            cell.grid(row=r, column=c, sticky="ew", padx=6, pady=8)
            ttk.Label(cell, text=FIELD_LABELS[field], width=11).pack(side="left")
            selected = self.columns[guess[field]] if field in guess else "不导入"
            variable = tk.StringVar(value=selected)
            self.vars[field] = variable
            ttk.Combobox(cell, textvariable=variable, values=["不导入", *self.columns], state="readonly", width=28).pack(side="left", fill="x", expand=True)
        self.map_frame.columnconfigure(0, weight=1)
        self.map_frame.columnconfigure(1, weight=1)
        review = self._ai_review
        if review and review.spec.header_row == row_no and review.spec.mapping == guess:
            note = review.problem or review.report.summary_line()
            if review.notices:
                note += "；" + "；".join(review.notices)
            self.import_note.configure(text=note)

    def kind_code(self) -> str:
        if self.kind.get() == "明细账／序时账":
            return "entry"
        if self.kind.get() == "科目余额表":
            return "balance"
        return "balance_sheet" if self.kind.get() == "资产负债表" else "income_statement"

    def _set_import_working(self, working):
        self.working = working
        self.import_button.configure(state="disabled" if working else "normal")
        self.ai_button.configure(state="disabled" if working else "normal")
        if working:
            self.stop_requested.clear()
            self.parent.import_busy = True
            self.parent.import_owner = self
            self.parent.busy_start("正在导入，请稍候…")
        elif getattr(self.parent, 'import_owner', None) is self:
            self.parent.import_busy = False
            self.parent.import_owner = None
            self.parent.busy_stop()

    def _import_failed(self, exc):
        stopped = self.stop_requested.is_set() or isinstance(exc, Cancelled)
        self._set_import_working(False)
        self.import_note.configure(text="已停止；本工作表未写入，可重试。" if stopped else f"没有写入本次数据，可重试：{exc}")

    def _single_prepared(self, outcome):
        self._set_import_working(False)
        prepared, held, statuses, updated = outcome
        if not prepared:
            self.import_note.configure(text="未导入：" + statuses.get(0, "请检查列设置"))
            return
        spec, result, reasons = prepared[0]
        self._import_prechecked([(spec, result)], auto_excluded=reasons)

    def import_now(self) -> None:
        if self.working or self.tasks.busy('preview') or self.tasks.busy('review_ai'):
            return
        try:
            mapping = {field: self.columns.index(var.get()) for field, var in self.vars.items() if var.get() != "不导入"}
            year = int(self.split_year.get() or 0) if 'day' in mapping else 0
            spec = ImportSpec(self.path, self.sheet.get(), int(self.header.get()), self.kind_code(), mapping, calendar_year=year)
            spec.validate()
        except Exception as exc:
            messagebox.showerror("导入失败", f"没有写入本次数据。\n{exc}", parent=self)
            return
        if self.on_save:
            self.on_save(spec)
            self.destroy()
            return
        if self.large_file:
            self._set_import_working(True)
            self.import_note.configure(text="正在本机整表预检…")
            stop = self.stop_requested
            self.tasks.submit('precheck', lambda cancelled, report: prepare_sheets([(0, spec)], stop, report),
                self._single_prepared, self._import_failed,
                lambda value: self.import_note.configure(text=value))
            return
        try:
            result = precheck(spec)
        except Exception as exc:
            messagebox.showerror("预检失败", f"没有写入本次数据。\n{exc}", parent=self)
            return
        # 疑点行仅由本地规则处理；无法安全处理时交回人工。
        if result.pending_rows:
            self._auto_resolve(spec, result)
            return
        if result.blocked:
            criticals = [issue.reason for issue in result.issues if issue.severity == SEVERITY_CRITICAL][:3]
            self.import_note.configure(text="未导入：" + "；".join(criticals or ["没有识别到可导入的数据行"])
                + "。请调整表头行或列设置后重试。")
            return
        self._import_prechecked([(spec, result)])

    def _auto_resolve(self, spec, result) -> None:
        # Import never sends questionable business rows to a cloud service.
        self._apply_resolution(spec, result, None)

    def _apply_resolution(self, spec, result, labels) -> None:
        from .row_triage import pending_reasons, resolve_pending

        outcome = resolve_pending(spec, pending_reasons(result), result.stats.imported_rows, labels)
        if not outcome.resolved:
            shown = "；".join(f"第 {row} 行 {reason}" for row, reason in sorted(outcome.held.items())[:3])
            more = "…" if len(outcome.held) > 3 else ""
            self.import_note.configure(text=f"未导入：{len(outcome.held)} 行疑点被判断为真实数据或结构变化，不能自动排除。{shown}{more}"
                + "请调整列设置或修正原表后重试。")
            return
        if outcome.excluded:
            spec = spec.with_extra_exclusions(tuple(outcome.excluded))
            try:
                result = precheck(spec)
            except Exception as exc:
                messagebox.showerror("预检失败", f"没有写入本次数据。\n{exc}", parent=self)
                return
            if result.blocked:
                self.import_note.configure(text="未导入：排除疑点行后仍没有可导入的数据行，请调整列设置后重试。")
                return
        self._import_prechecked([(spec, result)], auto_excluded=outcome.excluded)

    def _import_prechecked(self, work: list, auto_excluded: dict | None = None) -> None:
        if not work:
            return
        auto_excluded = auto_excluded or {}
        spec, result = work[0]
        if self.large_file:
            old_sources = self.parent.store.sources()
            duplicate = any(source["kind"] == spec.kind and source["sheet"] == spec.sheet and
                (source["sha256"] == result.fingerprint or source["original_path"] == str(spec.path.resolve())) for source in old_sources)
            if duplicate and not messagebox.askyesno("重新导入", "同一来源工作表已有导入记录。是否备份并替换？旧任务需复核。", parent=self, default="no"):
                return
            self._set_import_working(True)
            path, stop = self.parent.store.path, self.stop_requested
            def write(cancelled, report):
                store = LedgerStore.connect_existing(path, readonly=False, cancelled=stop)
                try:
                    if duplicate:
                        from .ledger_integrity import backup
                        backup(store)
                    return store.import_sheet(spec, replace=duplicate, exclusion_reasons=auto_excluded,
                        expected_fingerprint=result.fingerprint, cancelled=stop,
                        progress=lambda count: report(f"正在写入 {count:,} 行…"))
                finally:
                    store.close()
            def finish(count):
                self._set_import_working(False)
                parent = self.parent
                self.destroy()
                parent.refresh_all()
                messagebox.showinfo("导入完成", f"成功导入 {count:,} 行。核对提醒会自动更新。", parent=parent)
            self.tasks.submit('write', write, finish, self._import_failed,
                lambda value: self.import_note.configure(text=value))
            return
        try:
            if file_hash(spec.path) != result.fingerprint:
                if not messagebox.askyesno("文件已修改", "预检之后文件内容发生了变化，建议重新预检。是否重新预检后再导入？", parent=self):
                    return
                self.import_now()
                return
            count = self.parent.store.import_sheet(spec, exclusion_reasons=auto_excluded,expected_fingerprint=result.fingerprint)
        except sqlite3.IntegrityError:
            if not messagebox.askyesno("重新导入", "同一来源工作表已有导入记录。是否先备份再用当前列映射替换？旧任务需复核。", parent=self, default="no"):
                return
            try:
                from .ledger_integrity import backup
                backup(self.parent.store)
                count = self.parent.store.import_sheet(spec, replace=True, exclusion_reasons=auto_excluded,expected_fingerprint=result.fingerprint)
            except Exception as exc:
                messagebox.showerror("替换失败", f"旧导入记录已保留。\n{exc}", parent=self)
                return
        except Exception as exc:
            messagebox.showerror("导入失败", f"没有写入本次数据。\n{exc}", parent=self)
            return
        excluded_note = ""
        if result.stats.excluded_total:
            excluded_note = f"预检排除 {result.stats.excluded_total} 行（{result.stats.exclusion_line()}）。"
        if auto_excluded:
            excluded_note = f"已自动排除 {len(auto_excluded)} 行疑点行（理由见导入记录的预检详情）。" + excluded_note
        self.destroy()
        self.parent.refresh_all()
        messagebox.showinfo("导入完成", f"成功导入 {count} 行。{excluded_note}核对提醒会自动更新，可从“查看”菜单打开。", parent=self.parent)


class BatchImportDialog(tk.Toplevel):
    AI_HINT = f"DeepSeek 只接收每张表前 {MAX_PREVIEW_ROWS} 行的样本和合并位置，可能含真实账目。整表预检在本机完成。"

    LABELS = {"entry": "明细账／序时账", "balance": "科目余额表", "balance_sheet": "资产负债表", "income_statement": "利润表"}

    def __init__(self, parent: "App", paths: list[Path], *, local_only=True):
        super().__init__(parent)
        self.parent = parent
        self.items, self.skipped, self.item_status = [], [], {}
        self.selected, self.manual, self.completed = set(), set(), set()
        self.reviews, self.review_errors = {}, {}
        self.local_mode = True
        local_only = True
        self._target = parent.store.path if parent.store else self._suggest_target(paths[0])
        self._original_store = parent.store
        self.ai_running = self.working = False
        self.ai_cancel, self.stop_requested = Event(), Event()
        self.tasks = BackgroundTasks(self)
        self._editor = None
        self._needs_key = False
        templates = parent.store.template_candidates() if parent.store else []
        panel = getattr(getattr(parent,'workbench',None),'group',None)
        if panel and panel.project and parent.group_company:
            templates.extend(panel.project.data.get('templates',[]))
        background = requires_background(paths)
        if not background:
            self.items, self.skipped, self.item_status = inventory(paths, templates, self.stop_requested, lambda _: None)
            if not self.items and not self.skipped:
                self.destroy()
                return
        self.title("核对导入内容")
        width = min(1020, self.winfo_screenwidth() - 80)
        height = min(760, self.winfo_screenheight() - 120)
        self.geometry(f"{width}x{height}")
        self.minsize(min(700, width), min(560, height))
        self.transient(parent)
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        modes = group_ui.bar(body)
        self.local_button = group_ui.action(modes, '本地 / 手动', self._use_local_mode, True)
        self.cloud_button = group_ui.action(modes, 'AI 识别勾选表', self._use_ai_mode)
        ttk.Label(modes, text=('追加至 ' if parent.store else '新建账套  ') + getattr(parent,'group_company','')).pack(side='right')
        self.ai_status = tk.StringVar(value="正在读取工作表…")
        status_label = ttk.Label(body, textvariable=self.ai_status, style="Title.TLabel", wraplength=650)
        status_label.pack(fill="x")
        status_label.bind("<Configure>", lambda event: status_label.configure(wraplength=max(200, event.width - 8)))
        self.ai_hint = ttk.Label(body, text="仅在本机处理。双击工作表可手动设置表头和列。" if local_only else self.AI_HINT, foreground=theme.MUTED, wraplength=650)
        self.ai_hint.pack(fill="x", pady=(4, 8))
        self.key_row = ttk.Frame(body)
        self.key_entry = ttk.Entry(self.key_row, show="•", width=24)
        self.key_entry.pack(side="left", fill="x", expand=True)
        self.key_entry.bind("<Return>", lambda event: self._save_import_key())
        ttk.Button(self.key_row, text="申请 API Key", style="Quiet.TButton",
                   command=lambda: webbrowser.open("https://platform.deepseek.com/api_keys")).pack(side="left", padx=6)
        self.settings_button = ttk.Button(self.key_row, text="保存并识别", style="Accent.TButton",
                                          command=self._save_import_key)
        self.settings_button.pack(side="right")
        ttk.Button(self.key_row, text="仅在本机识别", command=self._use_local_mode).pack(side="right", padx=4)
        self.ai_progress = ttk.Progressbar(body, mode="determinate")
        footer = ttk.Frame(body)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        self.cancel_button = ttk.Button(footer, text="关闭", command=self._close)
        self.cancel_button.pack(side="right", padx=(6, 0))
        self.import_button = ttk.Button(footer, text="确认导入", style="Accent.TButton", command=self._import_selected, state="disabled")
        self.agent_button = ttk.Button(footer, text="复制提示词给我的 Agent", command=self._copy_agent)
        self.edit_button = ttk.Menubutton(footer, text="更多", width=0)
        self.menu = tk.Menu(self.edit_button, tearoff=False)
        self.edit_button.configure(menu=self.menu)
        self.edit_button.pack(side="left")
        self.destination = ttk.Label(body, text=f"保存至   {self._target}", style="Hint.TLabel", wraplength=650)
        self.destination.pack(fill="x", pady=(0,6))
        self.detail_holder = ttk.LabelFrame(body, text="导入预览", padding=8)
        self.detail = tk.Text(self.detail_holder, height=10, width=1, wrap="word", state="disabled", relief="flat")
        detail_scroll = ttk.Scrollbar(self.detail_holder, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=detail_scroll.set)
        detail_scroll.pack(side="right", fill="y")
        self.detail.pack(fill="both", expand=True)
        self.view = tree(body, [("selected", "导入", 50), ("file", "文件", 170),
            ("sheet", "工作表", 130), ("kind", "类型", 140), ("state", "导入状态", 260)])
        self.view.configure(height=5)
        self.selected = set(range(len(self.items))) - getattr(self.items, "hidden", set())
        for index in range(len(self.items)):
            self._render_item(index)
        self._update_controls()
        self.view.bind("<Button-1>", self._toggle_item)
        self.view.bind("<Double-1>", self._edit_current)
        self.view.bind("<<TreeviewSelect>>", self._show_sheet_status)
        if self.items:
            self.view.selection_set('0')
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Destroy>", self._destroy_import, add="+")
        if background:
            self._set_working(True, "正在本机读取工作表…")
            self.tasks.submit('inventory', lambda stop, report: inventory(paths, templates, stop, report),
                self._inventory_ready, self._work_failed, self.ai_status.set)
        else:
            self.after_idle(self._start_review)

    def _suggest_target(self, source):
        folder = self.parent.controller.import_book_folder(source)
        stem = source.stem[:80] or '新账套'
        target = folder / (stem + '.sqlite')
        index = 1
        while target.exists():
            index += 1
            target = folder / f'{stem}-{index}.sqlite'
        return target

    def _choose_target(self):
        target = filedialog.asksaveasfilename(parent=self, title='另存新账套', defaultextension='.sqlite',
                                             initialdir=str(self._target.parent), initialfile=self._target.name)
        if target:
            if Path(target).exists():
                messagebox.showinfo('请选择新文件名', '已有文件不会被覆盖。要追加请先打开该账套。', parent=self)
                return
            self._target = Path(target)
            self.destination.configure(text=f"保存至   {self._target}")

    def _own_import(self, active):
        if active:
            self.parent.import_busy = True
            self.parent.import_owner = self
        elif getattr(self.parent, 'import_owner', None) is self:
            self.parent.import_busy = False
            self.parent.import_owner = None

    def _destroy_import(self, event):
        if event.widget is self:
            self.stop_requested.set()
            self.ai_cancel.set()
            self._own_import(False)

    def _set_working(self, working, text=""):
        self.working = working
        self._own_import(working or self.ai_running)
        if working:
            self.stop_requested.clear()
        self._update_controls()
        if text:
            self.ai_status.set(text)

    def _update_controls(self):
        busy = self.working or self.ai_running
        ready = bool(self.selected) and all(i in self.reviews and self.reviews[i].ready for i in self.selected)
        idle = not busy and not self._editor
        failed = any(i in self.review_errors or (i in self.reviews and not self.reviews[i].ready) for i in self.selected)
        self.import_button.configure(command=self._import_selected, text="确认导入" if len(self.selected)==1 else f"确认导入 {len(self.selected)} 张表", state="normal" if ready and idle else "disabled")
        self.import_button.pack_forget()
        self.agent_button.pack_forget()
        self.key_row.pack_forget()
        self.detail_holder.pack_forget()
        if idle and self._needs_key:
            self.key_row.pack(fill="x", before=self.view.master, pady=(0, 10))
        if idle and (self.skipped or ((ready or failed) and not self._needs_key)):
            self.detail_holder.pack(side="bottom", fill="x", before=self.view.master, pady=(8, 0))
        if idle and ready:
            self.import_button.pack(side="right")
        elif idle and (failed or self._needs_key):
            if failed and self.local_mode:
                self.import_button.configure(text="核对表头和列…", state="normal", command=self._edit_current)
                self.import_button.pack(side="right")
            self.agent_button.configure(text="复制任务给 Agent",
                                        style="Accent.TButton" if failed and not self.local_mode else "Quiet.TButton")
            self.agent_button.pack(side="right")

        for button, active in ((self.local_button,self.local_mode),(self.cloud_button,not self.local_mode)):
            button.configure(style="Accent.TButton" if active else "Quiet.TButton",
                             state="disabled" if self.working or self._editor else "normal")
        self.menu.delete(0, "end")
        if not self.parent.store:
            self.menu.add_command(label="更改保存位置…", command=self._choose_target)
        self.menu.add_command(label="手动设置当前表…", command=self._edit_current)
        if self.local_mode:
            self.menu.add_command(label="用 AI 识别勾选的表…", command=self._use_ai_mode)
        else:
            self.menu.add_command(label="仅用本地规则识别", command=self._use_local_mode)
        if idle and failed and not self._needs_key:
            self.menu.add_command(label="重试未通过的表", command=self._retry_review)
            if not self.local_mode:
                self.menu.add_command(label="修改 DeepSeek API Key…", command=self._configure_ai)
        if idle and ready:
            self.menu.add_command(label="复制提示词给我的 Agent", command=self._copy_agent)
        self.edit_button.configure(state="disabled" if self.working or self._editor or not self.items else "normal")
        self.cancel_button.configure(text="停止" if self.working else "关闭", state="normal")

    def _save_import_key(self):
        if not self._needs_key or self.working or self.ai_running or self._editor:
            return
        try:
            deepseek_save_api_key(self.key_entry.get())
        except ValueError:
            self.ai_status.set("请粘贴有效的 DeepSeek API Key，密钥中不能有空格。")
            self.key_entry.focus_set()
            return
        self.key_entry.delete(0, "end")
        if deepseek_memory_only():
            messagebox.showinfo("仅本次有效", "系统凭据库不可用，关闭软件后需重新填写密钥。", parent=self)
        self._start_review()

    def _inventory_ready(self, result):
        self.items, self.skipped, self.item_status = result
        self.selected = set(range(len(self.items))) - getattr(self.items, "hidden", set())
        for index in range(len(self.items)):
            self._render_item(index)
        self._set_working(False)
        if self.items:
            self.view.selection_set(str(min(self.selected, default=0)))
        elif not self.skipped:
            self.destroy()
            return
        self._start_review()

    def _work_failed(self, exc):
        stopped = isinstance(exc, Cancelled) or self.stop_requested.is_set()
        self._set_working(False, "已停止，已完成的工作表保留；可继续重试。" if stopped else f"处理失败：{exc}；可重试或交给 Agent。")

    def _cancel_review(self):
        self.tasks.cancel('review')
        self.ai_cancel.set()
        self.ai_running = False
        self.ai_progress.pack_forget()
        self._own_import(self.working)

    def _close(self):
        if not self.winfo_exists():
            return
        if self.working:
            self.stop_requested.set()
            for key in ('verify', 'inventory'):
                if self.tasks.busy(key):
                    self.tasks.cancel(key)
                    self._set_working(False, "已停止；没有写入本次数据，可关闭或重新操作。")
                    return
            self.ai_status.set("正在停止；当前未完成的工作表不会写入，已完成的保留。")
            self.cancel_button.configure(state="disabled")
            return
        self._cancel_review()
        self.destroy()

    def _use_local_mode(self):
        if self.working:
            return
        self._cancel_review()
        self.local_mode = True
        self.key_entry.delete(0, "end")
        self.title('导入表格 · 本地／手动识别')
        self.reviews.clear()
        self.review_errors.clear()
        self.ai_hint.configure(text="当前仅在本机处理。双击工作表可手动设置表头和列。")
        self._start_review()

    def _use_ai_mode(self):
        if self.working or not self.local_mode:
            return
        self._cancel_review()
        self.local_mode = False
        self.title('导入表格 · AI 辅助识别')
        self.reviews = {i: review for i, review in self.reviews.items() if i in self.manual}
        self.review_errors.clear()
        self.ai_hint.configure(text=self.AI_HINT)
        self._start_review()

    def _configure_ai(self):
        if self.working or self.ai_running or self._editor:
            return
        self.grab_release()
        settings = SettingsDialog(self.parent, ai=True)
        self.wait_window(settings)
        if self.winfo_exists():
            self.grab_set()
            self._retry_review()

    def _retry_review(self):
        if self.working or self.ai_running or self._editor:
            return
        failed = {i for i in self.selected if i in self.review_errors or
                  (i in self.reviews and not self.reviews[i].ready)}
        for index in failed or self.selected:
            self.reviews.pop(index, None)
            self.review_errors.pop(index, None)
            self.item_status.pop(index, None)
        self._start_review()

    def _start_review(self):
        if not self.winfo_exists() or self.working or self.ai_running or self._editor:
            return
        pending = [i for i in sorted(self.selected) if i not in self.reviews and i not in self.review_errors]
        _, suggest, get_key = ai_tools(self.parent.controller)
        api_key = ""
        self._needs_key = False
        if any(i not in self.manual for i in pending) and not self.local_mode:
            if self.parent.store and self.parent.store.setting("send_policy") in ("local", "jev"):
                self.ai_status.set("本账套未允许使用 DeepSeek，已保留本地处理。")
                self._use_local_mode()
                return
            try:
                api_key = get_key()
            except Exception:
                api_key = ""
            if not api_key:
                self._needs_key = True
                pending = [i for i in pending if i in self.manual]
            elif api_key:
                labels = [f"{self.items[i][0].name} / {self.items[i][1]}" for i in pending if i not in self.manual]
                if not messagebox.askokcancel(f"确认发送 {len(labels)} 张表的样本给 DeepSeek",
                        PRIVACY_NOTICE + "\n\n" + "\n".join(labels[:12]) +
                        (f"\n另有 {len(labels)-12} 张已勾选" if len(labels)>12 else ""),
                        parent=self, default="cancel"):
                    self._use_local_mode()
                    return
        if not pending:
            self._review_finished()
            return
        self.ai_running = True
        self.ai_cancel.clear()
        self._own_import(True)
        self.ai_progress.configure(maximum=len(pending), value=0)
        self.ai_progress.pack(fill="x", before=self.view.master, pady=(0, 5))
        self._update_controls()
        self._review_next(pending, api_key, suggest, 0)

    def _review_next(self, pending, api_key, suggest, done):
        if not pending:
            self.ai_running = False
            self._own_import(False)
            self.ai_progress.pack_forget()
            self._review_finished()
            return
        index, *rest = pending
        path, sheet, spec = self.items[index]
        local = self.local_mode or index in self.manual
        self.item_status[index] = "正在本机预检…" if local else "正在识别表头…"
        self._render_item(index)
        self.ai_status.set(f"正在处理第 {done + 1} / {done + len(pending)} 张表…")

        def work(stop, report):
            if local and spec is None:
                raise ValueError("本地规则无法识别，请在“更多”中手动设置当前表。")
            return review_sheet(path, sheet, stop, report, suggest=suggest, api_key=api_key,
                                manual_spec=spec if local else None)

        def finish(review=None, error=None):
            if review is not None:
                self.reviews[index] = review
                self.items[index] = (path, sheet, review.base_spec)
                self.item_status.pop(index, None)
            else:
                self.review_errors[index] = redact_error(error, api_key)
                self.item_status.pop(index, None)
            self._render_item(index)
            self._show_sheet_status()
            self.ai_progress.configure(value=done + 1)
            self._review_next(rest, api_key, suggest, done + 1)

        self.tasks.submit('review', work, lambda review: finish(review=review), lambda exc: finish(error=exc), self.ai_status.set)

    def _review_finished(self):
        for index in range(len(self.items)):
            self._render_item(index)
        ready = sum(i in self.reviews and self.reviews[i].ready for i in self.selected)
        if not self.items:
            summary = "未能读取工作表，请检查文件后重新选择。"
        elif not self.selected:
            summary = "请勾选要导入的工作表。"
        elif self._needs_key:
            summary = "可直接在本机识别，或填写 DeepSeek API Key"
        elif ready == len(self.selected):
            count = sum(self.reviews[i].report.stats.imported_rows for i in self.selected)
            summary = f"{ready} 张表预检通过，共 {count:,} 行。核对后确认导入。"
        else:
            summary = f"{len(self.selected) - ready} 张表未通过。"
            summary += ("请核对表头和列，或从“更多”使用 AI 识别。" if self.local_mode else
                        "可复制任务给 Agent 另建账套，或从“更多”重试、手动设置。")
            problem = next(i for i in sorted(self.selected) if i not in self.reviews or not self.reviews[i].ready)
            self.view.selection_set(str(problem))
            self.view.see(str(problem))
        if self.skipped:
            summary += f" 另有 {len(self.skipped)} 项跳过或读取失败。"
        self.ai_status.set(summary)
        self._update_controls()
        self._show_sheet_status()
        if self._needs_key:
            self.key_entry.focus_set()

    def _render_item(self, index):
        path, sheet, spec = self.items[index]
        review = self.reviews.get(index)
        state = self.item_status.get(index) or self.review_errors.get(index)
        if not state:
            if review:
                state = (f"可导入 · {review.report.stats.imported_rows:,} 行" if review.ready else "需处理：" + review.problem)
            else:
                state = "等待设置密钥" if self._needs_key else "等待识别"
                if index not in self.selected:
                    state = "未勾选"
        values = ("☑" if index in self.selected else "☐", path.name, ("隐藏 · " if index in getattr(self.items,"hidden",()) else "") + sheet,
                  self.LABELS[spec.kind] if spec else "待识别", state)
        if self.view.exists(str(index)):
            self.view.item(str(index), values=values)
        else:
            self.view.insert('', 'end', iid=str(index), values=values)

    def _show_sheet_status(self, event=None):
        selected = self.view.selection()
        lines = []
        if selected:
            index = int(selected[0])
            path, sheet, spec = self.items[index]
            lines = [f"{path.name} / {sheet}", self.view.set(str(index), "state")]
            review = self.reviews.get(index)
            if review:
                lines.append(f"{self.LABELS[review.spec.kind]}；表头第 {review.spec.header_row} 行")
                if review.report:
                    lines.append(review.report.summary_line())
                    report = review.report
                    lines.append('原表主体   ' + (report.company or '未注明，请核对归属'))
                    if report.months:
                        lines.append(f"期间   {min(report.months)} 至 {max(report.months)}")
                    if report.original:
                        lines.extend(["原表片段", *report.original, "转换后"])
                    lines.extend(report.examples)
                    if review.spec.kind == 'entry':
                        lines.append(f"借贷差额 {format_money(report.stats.debit_cents-report.stats.credit_cents, comma=True)} 元 · 可查凭证，期末挂账需逐户余额")
                    if review.report.issues:
                        from collections import Counter
                        alerts = Counter(issue.reason.split("（")[0] for issue in review.report.issues)
                        lines.extend(f"注意   {key}（{n} 项）" for key,n in alerts.items())
                    lines.append("\n列映射与详细提醒")
                for field, col in review.spec.mapping.items():
                    lines.append(f"{FIELD_LABELS.get(field, field)} ← 第 {col + 1} 列：{review.headers[col] or '（空表头）'}")
                if review.report:
                    lines.extend(f"提醒：{issue.reason}" for issue in review.report.issues)
                if review.exclusions:
                    lines.append(f"本地规则自动排除 {len(review.exclusions)} 行，理由随导入记录保存。")
                lines.extend(f"说明：{notice}" for notice in review.notices)
        lines.extend(f"跳过或读取失败：{error}" for error in self.skipped)
        self.detail.configure(state="normal")
        self.detail.delete('1.0', 'end')
        self.detail.insert('1.0', '\n'.join(lines))
        self.detail.configure(state="disabled")

    def _toggle_item(self, event):
        if self.ai_running or self.working or self._editor:
            return
        item = self.view.identify_row(event.y)
        if item and self.view.identify_column(event.x) == '#1':
            index = int(item)
            if index in self.completed:
                return
            if index in self.selected:
                self.selected.remove(index)
            else:
                self.selected.add(index)
            self._render_item(index)
            self._start_review()

    def _edit_current(self, event=None):
        if self.working or self._editor:
            return
        if event is not None:
            item = self.view.identify_row(event.y)
            if not item or self.view.identify_column(event.x) == '#1':
                return
        else:
            selection = self.view.selection()
            item = selection[0] if selection else None
        if item is None or int(item) in self.completed:
            return
        self._cancel_review()
        index = int(item)
        path, sheet, spec = self.items[index]

        def save(updated):
            self.items[index] = (path, sheet, updated)
            self.item_status.pop(index, None)
            self.review_errors.pop(index, None)
            self.reviews.pop(index, None)
            self.selected.add(index)
            self.manual.add(index)
            self._render_item(index)

        editor = ImportDialog(self.parent, path, spec=spec, sheet_name=sheet, on_save=save)
        self._editor = editor
        self._update_controls()
        editor.transient(self)

        def restore(event):
            if event.widget is editor and self.winfo_exists():
                self._editor = None
                self.grab_set()
                self.after_idle(self._start_review)
        editor.bind('<Destroy>', restore, add='+')

    def _copy_agent(self):
        indices = sorted(self.selected - self.completed)
        copy_agent_task(self, [(self.items[i][0], self.items[i][1]) for i in indices])

    def _import_selected(self) -> None:
        if self.ai_running or self.working or self._editor or not self.selected:
            return
        if not all(i in self.reviews and self.reviews[i].ready for i in self.selected):
            self._review_finished()
            return
        indices = sorted(self.selected)
        reviews = {i: self.reviews[i] for i in indices}
        self._set_working(True, "正在确认原文件未发生变化…")

        def verify(stop, report):
            fingerprints = {}
            for index in indices:
                check_cancelled(stop)
                path = reviews[index].spec.path
                if path not in fingerprints:
                    fingerprints[path] = file_hash(path)
            return {i for i in indices if fingerprints[reviews[i].spec.path] != reviews[i].fingerprint}

        def verified(changed):
            self._set_working(False)
            if changed:
                paths = {reviews[i].spec.path for i in changed}
                for i, (path, sheet, spec) in enumerate(self.items):
                    if path in paths:
                        self.reviews.pop(i, None)
                        self.review_errors[i] = "原文件已修改，旧审查结果失效；请重新审查。"
                        self.item_status.pop(i, None)
                self._review_finished()
                return
            self._import_prechecked([(reviews[i].spec, reviews[i].report) for i in indices],
                auto_reasons={(reviews[i].spec.sheet, str(reviews[i].spec.path)): reviews[i].exclusions for i in indices})

        self.tasks.submit('verify', verify, verified, self._work_failed)

    def _import_prechecked(self, work: list, paused_specs: list | None = None, auto_reasons: dict | None = None) -> None:
        work = [(spec, result) for spec, result in work if result is not None and not result.blocked]
        if not work:
            return
        paused_specs, auto_reasons = paused_specs or [], auto_reasons or {}
        if self.parent.store is not self._original_store:
            self.ai_status.set("当前账套已改变，请关闭后重新选择文件。")
            return
        old_sources = self.parent.store.sources() if self.parent.store else []
        duplicates = {number for number, (spec, result) in enumerate(work) if any(
            source["kind"] == spec.kind and source["sheet"] == spec.sheet and
            (source["sha256"] == result.fingerprint or source["original_path"] == str(spec.path.resolve())) for source in old_sources)}
        months = set(self.parent.store.entry_months()) if self.parent.store else set()
        company = self.parent.group_company
        if not company and self.parent.store:
            companies = {doc.company for doc in self.parent.workbench.statement.docs.values() if doc.company}
            company = next(iter(companies)) if len(companies) == 1 else ''
        warnings = []
        seen = set()
        for number, (spec, report) in enumerate(work):
            token = (report.fingerprint,spec.sheet,spec.kind)
            if token in seen:
                messagebox.showerror('同批重复', '同一文件和工作表重复，请取消重复勾选。', parent=self)
                return
            seen.add(token)
            if report.company and company and company != report.company:
                warnings.append(f'{spec.sheet} 原表主体 {report.company} 与 {company} 不一致，请核对归属')
            company = company or report.company
            if number not in duplicates and months.intersection(report.months):
                warnings.append(f'{spec.sheet} 期间重叠：' + '、'.join(sorted(months.intersection(report.months))[:8]))
            months.update(report.months)
            if report.negative or 'signed_amount' in spec.mapping:
                warnings.append(f"{spec.sheet} 请确认负号按" + ('借正贷负拆列' if 'signed_amount' in spec.mapping else '原借贷列红字保留'))
        if warnings and not messagebox.askokcancel('核对主体、期间和金额口径','\n'.join(warnings),parent=self,default='cancel'):
            return
        if self.parent.store is None:
            try:
                self._target.parent.mkdir(parents=True, exist_ok=True)
                self._target.touch(exist_ok=False)
            except OSError as exc:
                messagebox.showerror("请更改保存位置", str(exc), parent=self)
                self._choose_target()
                return
            self.parent.controller.open_book(self._target, self.parent)
            if not self.parent.store:
                return
            self._original_store = self.parent.store
        replace = bool(duplicates) and messagebox.askyesno("已有导入记录",
            f"{len(duplicates)} 个工作表已有导入记录。替换会先备份并重算凭证分组，旧任务需复核。选择“否”跳过重复表。", parent=self, default="no")
        jobs, skipped = [], []
        for number, (spec, result) in enumerate(work):
            index = next(index for index, (path, sheet, _) in enumerate(self.items) if path == spec.path and sheet == spec.sheet)
            if number in duplicates and not replace:
                skipped.append(index)
            else:
                jobs.append((index, spec, result, number in duplicates, auto_reasons.get((spec.sheet, str(spec.path)), {})))
        from .ledger_integrity import overlap_preview
        overlaps = overlap_preview(self.parent.store, jobs)
        if overlaps and not messagebox.askokcancel("发现同号凭证，请核对来源",
                "下列号码有多日或多来源记录。不同主体请另建账套。继续后，疑似冲突会暂时分开并暂停送审。\n\n" +
                "\n".join(overlaps[:8]) + f"\n共 {len(overlaps)} 项", parent=self, default="cancel"):
            return
        path = self.parent.store.path
        def write(store, stop, report):
            if replace:
                from .ledger_integrity import backup
                backup(store)
            outcomes = []
            for index, spec, result, replacement, reasons in jobs:
                if stop.is_set():
                    break
                report(f"写入 {spec.path.name}/{spec.sheet}")
                try:
                    count = store.import_sheet(spec, replace=replacement, exclusion_reasons=reasons,
                        cancelled=stop, expected_fingerprint=result.fingerprint,
                        progress=lambda row: report(f"写入 {spec.path.name}/{spec.sheet}：{row:,} 行"))
                    outcomes.append((index, count, ""))
                except Exception as exc:
                    if stop.is_set():
                        break
                    outcomes.append((index, 0, str(exc)))
            return outcomes, stop.is_set()
        def finish(result):
            outcomes, stopped = result
            self._set_working(False)
            failures = []
            for index in skipped:
                self.selected.discard(index)
                self.item_status[index] = "已跳过已有来源"
                self._render_item(index)
            for index, count, error in outcomes:
                if error:
                    self.item_status[index] = f"导入失败：{error}；可重试"
                    failures.append(error)
                else:
                    self.selected.discard(index)
                    self.completed.add(index)
                    excluded = next((len(reasons) for job_index, _, _, _, reasons in jobs if job_index == index), 0)
                    note = f"；自动排除 {excluded} 行" if excluded else ""
                    self.item_status[index] = f"已完成：导入 {count:,} 行{note}"
                self._render_item(index)
            self.parent.refresh_all()
            successful = sum(not error for _, _, error in outcomes)
            summary = f"成功导入 {successful} 张表。核对提醒会自动更新。"
            if paused_specs:
                summary += f" {len(paused_specs)} 张表有未解决疑点，未导入，可调整后重试。"
            if skipped:
                summary += f" 跳过 {len(skipped)} 个已有来源。"
            if failures:
                summary += " 失败原因：" + "；".join(failures[:3])
                if len(failures) > 3:
                    summary += f"；另有 {len(failures) - 3} 项，选中列表可查看具体原因。"
            if stopped:
                summary += " 已停止；当前未完成的工作表未写入。"
            self.ai_status.set(summary)
            self._update_controls()
            self._show_sheet_status()
            if successful:
                group_ui.guard(self, lambda: self.parent.workbench.group.sync(self.parent.store))()
                self.parent.show_book_home()
                self.parent.refresh_integrity()
            if not stopped and (failures or skipped or paused_specs or self.skipped):
                messagebox.showinfo("导入结果", summary + "\n" + "\n".join(self.skipped[:6]), parent=self)
            if not paused_specs and not failures and not stopped:
                self.destroy()
        if requires_background([spec.path for _, spec, _, _, _ in jobs]):
            self._set_working(True, "正在本机写入…")
            stop = self.stop_requested
            def worker(cancelled, report):
                store = LedgerStore.connect_existing(path, readonly=False, cancelled=stop)
                try:
                    return write(store, stop, report)
                finally:
                    store.close()
            self.tasks.submit('write', worker, finish, self._work_failed, self.ai_status.set)
        else:
            finish(write(self.parent.store, Event(), lambda _: None))


class ReportAccountsDialog(tk.Toplevel):
    """Let the reviewer choose a browsing scope without changing reconciliation."""

    def __init__(self, parent: "App", label: str, accounts: list, suggested: list[str], apply, *, basis=""):
        super().__init__(parent)
        self.title(f"选择明细科目 · {label}")
        self.geometry("560x480")
        self.transient(parent)
        self.grab_set()
        self.accounts = accounts
        self.chosen = set(suggested)
        self.search = tk.StringVar()
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        hint = f"“{label}” · {basis}，请确认构成科目" if basis else f"“{label}”可能涉及多个科目，请勾选查看范围。"
        ttk.Label(body, text=hint, wraplength=510).pack(anchor="w")
        if basis and suggested:
            def clear_choices():
                self.chosen.clear()
                self.refresh()
                self.update_selection()
            ttk.Button(body, text='清空勾选，单独选择', style='Ghost.TButton', command=clear_choices).pack(anchor='w')
        ttk.Label(body, text="搜索名称或编码，单击选择。包含下级科目，仅用于本次浏览。", style="Hint.TLabel").pack(anchor="w", pady=5)
        query = ttk.Entry(body, textvariable=self.search)
        query.pack(fill="x", pady=5)
        self.search.trace_add("write", lambda *_: self.refresh())
        footer = ttk.Frame(body)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Button(footer, text="取消", command=self.destroy).pack(side="right")
        def confirm():
            if not self.chosen:
                messagebox.showinfo("请选择科目", "请至少勾选一个科目。", parent=self)
                return
            apply(sorted(self.chosen))
            self.destroy()
        self.confirm = ttk.Button(footer, text="查看明细", command=confirm, style="Accent.TButton")
        self.confirm.pack(side="right", padx=6)
        self.view = tree(body, [("selected", "选择", 55), ("code", "科目编码", 120), ("name", "科目名称", 300)])
        self.view.bind("<ButtonRelease-1>", self.toggle)
        self.view.bind("<space>", lambda _: self.toggle_key(self.view.focus()))
        self.bind("<Escape>", lambda _: self.destroy())
        self.bind("<Return>", lambda _: self.confirm.invoke())
        self.refresh()
        self.update_selection()
        query.focus_set()

    def update_selection(self):
        n = len(self.chosen)
        self.confirm.configure(text=f"查看明细（{n} 个科目）" if n else "查看明细", state="normal" if n else "disabled")

    def refresh(self):
        self.view.delete(*self.view.get_children())
        query = self.search.get().strip()
        for account in self.accounts:
            if query and query not in account["code"] and query not in account["name"]:
                continue
            self.view.insert("", "end", iid=account["key"], values=("☑" if account["key"] in self.chosen else "☐", account["code"], account["name"]))

    def toggle(self, event):
        if self.view.identify_region(event.x, event.y) == 'cell':
            self.toggle_key(self.view.identify_row(event.y))

    def toggle_key(self, key):
        if not key:
            return
        if key in self.chosen:
            self.chosen.remove(key)
        else:
            self.chosen.add(key)
        self.view.set(key, "selected", "☑" if key in self.chosen else "☐")
        self.update_selection()
        return "break"


class App(AccountLinks, Workspace, tk.Toplevel):
    def __init__(self, controller: "Application"):
        super().__init__(controller)
        self.controller = controller
        self.group_company = ''
        self.group_positions = {}
        self.shortcuts = VoucherShortcuts(self)
        self.shortcuts.attach(self)
        self.tasks = BackgroundTasks(self)
        self.import_busy = False
        self.detail_offset = 0
        self.detail_total = 0
        self._checks_cache = None
        self.title(f"DudLedger · {DISPLAY_VERSION}")
        width, height = min(1160, self.winfo_screenwidth() - 48), min(690, self.winfo_screenheight() - 80)
        self.geometry(f"{max(640, width)}x{max(420, height)}")
        self.minsize(min(820, max(640, width)), min(520, max(420, height)))
        self.resizable(True, True)
        self.store: LedgerStore | None = None
        self.account: str | list[str] | None = None
        self.include_descendants = False
        self.account_label = tk.StringVar(value="全部科目")
        self.period_from = tk.StringVar(value="不限")
        self.period_to = tk.StringVar(value="不限")
        self.period_options: dict[str, tuple[str, str]] = {}
        self.balance_source = tk.StringVar(value="无余额表")
        self.balance_options: dict[str, int] = {}
        self.balance_calc_sources: dict[str, str] = {}
        self.report_source = {kind: tk.StringVar(value="无报表") for kind in REPORT_KINDS}
        self.report_options: dict[str, dict[str, int]] = {kind: {} for kind in REPORT_KINDS}
        self.search = tk.StringVar()
        self.detail_search = ""
        self.detail_conditions: dict[str, EntryCondition] = {}
        self.summary_search = tk.StringVar()
        self.detail_sort = "date"
        self.detail_descending = False
        self.detail_info = tk.StringVar()
        self.mark_search = tk.StringVar()
        self.mark_keys: dict[str, str] = {}
        self.mark_entry_ids: dict[str, int | None] = {}
        self.selected_mark_key: str | None = None
        self.status = tk.StringVar(value="从“文件”导入 Excel 即可开始；账套默认保存在原表格目录。")
        self.column_views: dict[str, list[ttk.Treeview]] = {kind: [] for kind in VIEW_COLUMNS}
        self.voucher_windows: set[tk.Toplevel] = set()
        self.review_windows: set[tk.Toplevel] = set()
        self._sidebar_expanded = controller.preferences.get("sidebar_expanded", True) is not False
        self._sidebar_mode = None
        self.by_voucher = False
        self._show_sidebar_with_calculator = False
        self.note_hub = NoteHub(self)
        self._layout()
        self._build_menu()
        self.protocol("WM_DELETE_WINDOW", self._close)

    def _layout(self) -> None:
        self.shell = ttk.Frame(self)
        self.shell.pack(fill="both", expand=True)
        self.shell.rowconfigure(0, weight=1)
        self.shell.columnconfigure(1, weight=1)
        self.sidebar = ttk.Frame(self.shell, style="Sidebar.TFrame", width=184)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.pack_propagate(False)
        self.navigation_tooltip = NavigationTooltip(self)
        self.sidebar_icons = {}
        self.sidebar_buttons = []
        self.sidebar_groups = []
        self.sidebar_brand = ttk.Frame(self.sidebar, style="Sidebar.TFrame")
        self.logo = self.controller.app_icon.subsample(10) if hasattr(self.controller, 'app_icon') else ''
        ttk.Label(self.sidebar_brand, image=self.logo, compound='left', text="  DudLedger",
                  style="Brand.TLabel").pack(anchor="w", padx=14, pady=(10, 8))
        self.rail_brand = ttk.Label(self.sidebar, image=self.logo, style="Sidebar.TLabel")
        self.sidebar_pages = ttk.Frame(self.sidebar, style="Sidebar.TFrame")
        self.sidebar_pages.pack(fill="x", pady=(5, 0))
        self.nav_buttons = []
        self.page_names = ("科目总览", "明细账", "财务报表", "关注凭证", "AI 尽调线索")
        self.page_ids = ("accounts", "entries", "reports", "marks", "review")
        nav_icons = ("accounts", "entries", "balance", "marks", "review")
        for index, (title, icon) in enumerate(zip(self.page_names, nav_icons)):
            if index == 3:
                self.sidebar_section_divider = ttk.Frame(self.sidebar_pages, height=22, style='Sidebar.TFrame')
                self.sidebar_section_divider.pack(fill='x', padx=9, pady=(8, 6))
                self.sidebar_section_divider.pack_propagate(False)
                ttk.Separator(self.sidebar_section_divider).pack(fill='x', pady=(10, 0))
            button = self._sidebar_button(self.sidebar_pages, title, icon, lambda page=self.page_ids[index]: self._navigate(page))
            if index in (0, 3):
                heading = ttk.Label(self.sidebar_pages, text="账簿" if index == 0 else "核查",
                                    style="SidebarHint.TLabel")
                self.sidebar_groups.append((heading, button))
            self.nav_buttons.append(button)
            if index == 3:
                self.workbench_button = self._sidebar_button(self.sidebar_pages, "问题工作台", "workbench", lambda: self.workbench.toggle())
        self.calculator_button = self._sidebar_button(self.sidebar_pages, "计算器", "calculator", lambda: self.workbench.show_calculator(toggle=True), tool=True)
        self.sidebar_groups.append((ttk.Label(self.sidebar_pages, text='工具', style='SidebarHint.TLabel'), self.calculator_button))
        self._sidebar_button(self.sidebar_pages, "尽调主体名单", "parties", self.open_related_parties, tool=True)
        footer = ttk.Frame(self.sidebar, style="Sidebar.TFrame")
        footer.pack(side="bottom", fill="x", padx=9, pady=(5, 8))
        self.settings_button = self._sidebar_button(footer, "设置", "settings", self.open_settings, padx=0)
        self.book_name = tk.StringVar(value="未打开账套")
        self.book_button = self._sidebar_button(footer, "账套", "folder", self.open_book_menu, padx=0)
        self.sidebar_footer_label = ttk.Label(footer, style="SidebarHint.TLabel")
        self.workspace = ttk.Frame(self.shell)
        self.workspace.grid(row=0, column=1, sticky="nsew")
        self.main_toolbar = toolbar = ttk.Frame(self.workspace, padding=(12, 8))
        toolbar.pack(fill="x")
        for name in ("expand", "collapse"):
            self.sidebar_icons[name] = navigation_icon(self, name)
        self.sidebar_toggle = ttk.Button(toolbar, compound="image", width=0, style="Ghost.TButton", command=self._toggle_sidebar)
        self.sidebar_toggle.pack(side="left", padx=(0, 6))
        self.navigation_tooltip.attach(self.sidebar_toggle, lambda: self.sidebar_toggle.cget("text"))
        self.page_title = tk.StringVar(value="开始核查")
        self.book_context = tk.StringVar(value="DudLedger")
        context = ttk.Label(toolbar, textvariable=self.book_context, width=1, anchor='w')
        context.pack(side='left', fill='x', expand=True)
        self.navigation_tooltip.attach(context, self.book_context.get)
        self.toolbar_more = ttk.Button(toolbar, text="•••", width=0, style="Ghost.TButton",
                                       command=lambda: self.open_book_menu(self.toolbar_more))
        self.toolbar_more.pack(side='right', padx=(5, 0))
        self.navigation_tooltip.attach(self.toolbar_more, lambda: '更多账套操作')
        self.statement_toggle = ttk.Button(toolbar, text=" 报表", width=0, style="Report.Ghost.TButton",
                                           image=self.sidebar_icons["collapse"], compound='left',
                                           command=lambda: self.workbench.show_statement(toggle=True))
        self.statement_toggle.pack(side='right')
        ttk.Button(toolbar, text='集团', width=0, style='Ghost.TButton',
                   command=group_ui.guard(self, self.toggle_group)).pack(side='right')
        self.integrity_button = ttk.Button(toolbar, command=self.inspect_integrity, width=0, style='Ghost.TButton')
        self.import_cta = RoundedButton(toolbar, text="导入表格", command=self.import_file, variant="primary")
        self.import_cta.pack(side="right")
        self.book_name.trace_add("write", lambda *_: self.sidebar_footer_label.configure(text=self.book_name.get()))
        self.sidebar_footer_label.configure(text=self.book_name.get(), wraplength=148)
        self.navigation_tooltip.attach(self.sidebar_footer_label, self.book_name.get)
        ttk.Separator(self.workspace).pack(fill="x", padx=18)
        self.content = ttk.Frame(self.workspace)
        self.content.pack(fill="both", expand=True, padx=(10, 4), pady=(4, 0))
        self.main_area = ttk.Frame(self.content)
        self.main_area.grid(row=0, column=0, sticky='nsew')
        title_row = ttk.Frame(self.main_area, padding=(6, 4))
        title_row.pack(fill='x')
        self.page_menu = ttk.Label(title_row, textvariable=self.page_title, style="Intro.TLabel")
        self.page_menu.pack(side="left")
        self.detail_count = ttk.Label(title_row, style='Hint.TLabel')
        self.quick_detail = ttk.Frame(title_row)
        for label, action in (('复制', lambda: self.detail_tools.copy_cell()),
                              ('网格线', lambda: self.controller.set_grid_lines(not self.controller.show_grid)),
                              ('重置', self._reset_entry_view)):
            ttk.Button(self.quick_detail, text=label, style='Report.Ghost.TButton', width=0,
                       command=action).pack(side='left')
        self.link_period = ttk.Button(title_row, style='Report.Ghost.TButton', width=0,
                                      command=self._toggle_link_period)
        self.tabs = ttk.Notebook(self.main_area, style="Workspace.TNotebook")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)
        self.tabs.pack(fill="both", expand=True)
        self.workbench = RightWorkbench(self)
        self.voucher_actions = VoucherActions(self)
        self.voucher_actions.attach(self.workbench.voucher_view, lambda row: self.workbench.rows[row][1])
        self.content.bind("<Configure>", lambda _e: self.workbench.layout())
        self.utility_windows = {}
        frames = []
        self.page_frames = {}
        self.report_kind = tk.StringVar(value="balance_sheet")
        self.report_labels = REPORT_LABELS
        self.report_frames = {}
        for title in ("科目总览", "明细账", "资产负债表", "利润表", "核对提醒", "导入记录", "关注凭证", "AI 尽调线索"):
            if title in ("核对提醒", "导入记录"):
                dialog = tk.Toplevel(self)
                dialog.withdraw()
                dialog.title(title)
                dialog.geometry("1000x580")
                dialog.minsize(700, 420)
                dialog.transient(self)
                dialog.protocol("WM_DELETE_WINDOW", dialog.withdraw)
                self.utility_windows[title] = dialog
                frame = ttk.Frame(dialog)
                frame.pack(fill="both", expand=True)
            elif title in REPORT_LABELS.values():
                if not self.report_frames:
                    self.report_page = ttk.Frame(self.tabs)
                    self.tabs.add(self.report_page, text="财务报表")
                    self.page_frames['reports'] = self.report_page
                    switch = ttk.Frame(self.report_page, padding=5)
                    switch.pack(fill='x')
                    for kind, label in REPORT_LABELS.items():
                        ttk.Radiobutton(switch, text=label, variable=self.report_kind, value=kind,
                                        command=self.switch_report, style='Segment.TRadiobutton').pack(side='left', padx=(0, 4))
                frame = ttk.Frame(self.report_page)
                kind = next(key for key, label in REPORT_LABELS.items() if label == title)
                self.report_frames[kind] = frame
                if kind == 'balance_sheet':
                    frame.pack(fill='both', expand=True)
            else:
                frame = ttk.Frame(self.tabs)
                self.tabs.add(frame, text=title)
                self.page_frames[self.page_ids[self.page_names.index(title)]] = frame
            frames.append(frame)
        balance_top = ttk.Frame(frames[0], padding=5)
        balance_top.pack(fill="x")
        summary_search_row = ttk.Frame(balance_top)
        summary_search_row.grid(row=0, column=0, sticky='ew')
        ttk.Label(summary_search_row, text="查找科目").pack(side="left")
        summary_entry = ttk.Entry(summary_search_row, textvariable=self.summary_search, width=12)
        summary_entry.pack(side="left", fill="x", expand=True, padx=6)
        self.summary_entry = summary_entry
        summary_entry.bind("<Escape>", lambda _: self.clear_summary_filter())
        summary_entry.bind("<Return>", lambda _e: self.refresh_summary())
        ttk.Button(summary_search_row, text="查找", width=0, command=self.refresh_summary).pack(side="left")
        ttk.Button(summary_search_row, text="清除", width=0, command=self.clear_summary_filter).pack(side="left", padx=5)
        balance_actions = ttk.Frame(balance_top)
        balance_actions.grid(row=0, column=1, sticky="e")
        balance_top.columnconfigure(0, weight=1)
        def arrange_summary(_event):
            self._flow_bar(balance_top, summary_search_row, balance_actions)
        balance_top.bind("<Configure>", arrange_summary)
        self.summary_source = ttk.Combobox(balance_actions, textvariable=self.balance_source,
                                           state="readonly", width=18)
        self.summary_source.pack(side='left', padx=4)
        self.summary_source.bind("<<ComboboxSelected>>", lambda _: self.refresh_summary())
        self.navigation_tooltip.attach(self.summary_source, lambda: f"仅影响总览 · {self.balance_source.get()}")
        levels = ttk.Menubutton(balance_actions, text="层级", width=0)
        levels.pack(side="left")
        level_menu = tk.Menu(levels, tearoff=False)
        level_menu.add_command(label="展开全部下级", command=lambda: self.set_expansion(True))
        level_menu.add_command(label="折叠全部下级", command=lambda: self.set_expansion(False))
        level_menu.add_command(label="记住当前展开", command=self.remember_expansion)
        levels.configure(menu=level_menu)
        summary_more = ttk.Menubutton(balance_actions, text="更多", width=0)
        summary_more.pack(side="right")
        summary_menu = tk.Menu(summary_more, tearoff=False)
        summary_menu.add_command(label="选择显示列…", command=lambda: self._open_columns(self, "balance"))
        summary_more.configure(menu=summary_menu)
        self.summary_view = tree(frames[0], VIEW_COLUMNS["balance"])
        self.summary_view.configure(show="tree headings")
        self.summary_view.heading("#0", text="下级科目")
        self.summary_view.column("#0", width=120, minwidth=100, stretch=False)
        self._register_column_view("balance", self.summary_view)
        self.summary_view.bind("<Button-1>", self.toggle_account)
        self.summary_view.bind("<<TreeviewOpen>>", self._after_expansion_change)
        self.summary_view.bind("<<TreeviewClose>>", self._after_expansion_change)
        self.summary_view.bind("<Return>", self.open_account)
        self.balance_tools = TableTools(self.summary_view, {"od", "oc", "pd", "pc", "yd", "yc", "cd", "cc"},
            source_for_row=lambda row: self.balance_calc_sources.get(row, row), show_stats=False, merged_feedback=True,
            panel_parent=self.workbench.calculator_host("科目总览"),
            on_toggle=lambda reveal: self.workbench.set_calculator(self.balance_tools, "科目总览", reveal))
        self.detail_controls = ttk.Frame(frames[1], padding=5)
        self.detail_controls.pack(fill="x")
        self.detail_controls.columnconfigure(1, weight=1)
        self.detail_scope_wrap = ttk.Frame(self.detail_controls)
        self.link_back = ttk.Button(self.detail_scope_wrap, style='Ghost.TButton', width=0, command=self.return_to_source)
        self.detail_scope_wrap.grid(row=0, column=0, sticky="w")
        self.detail_accounts_toggle = ttk.Button(self.detail_scope_wrap, text="显示科目树 ▸", width=0,
                                                style="Ghost.TButton", command=self.toggle_detail_accounts)
        self.detail_accounts_toggle.pack(side="left", padx=(0, 6))
        self.detail_scope = ttk.Label(self.detail_scope_wrap, textvariable=self.account_label, wraplength=300, justify="left")
        self.detail_scope.pack(side="left")
        self.detail_scope_clear = ttk.Button(self.detail_scope_wrap, text="×", width=2, style="Ghost.TButton",
                                             command=self.show_all_entries)
        self.detail_scope_clear.pack(side="left", padx=(2, 0))
        self.account_label.trace_add("write", lambda *_: self._refresh_scope_clear())
        self._refresh_scope_clear()
        self.detail_search_wrap = ttk.Frame(self.detail_controls)
        self.detail_search_wrap.grid(row=0, column=1, sticky='ew', padx=(4, 8))
        self.detail_search_wrap.columnconfigure(1, weight=1)
        ttk.Label(self.detail_search_wrap, text='全文', style='Hint.TLabel').grid(row=0, column=0, padx=(0, 4))
        self.detail_search_entry = ttk.Entry(self.detail_search_wrap, textvariable=self.search, width=12)
        self.detail_search_entry.grid(row=0, column=1, sticky='ew')
        self.detail_search_entry.bind('<Return>', lambda _event: self.submit_detail_search())
        self.detail_search_entry.bind('<Escape>', lambda _event: self.clear_detail_search())
        self.detail_search_clear = ttk.Button(self.detail_search_wrap, text='×', width=2, style='Ghost.TButton',
                                              command=self.clear_detail_search)
        self.search_submit = ttk.Button(self.detail_search_wrap, text="查找", width=6,
                                        command=self.submit_detail_search)
        self.search_submit.grid(row=0, column=2)
        self.navigation_tooltip.attach(self.search_submit, lambda: "按回车或点击查找，应用当前输入")
        self.search.trace_add("write", lambda *_: self._search_pending())
        self.detail_search_clear.grid(row=0, column=3, padx=(2, 0))
        self.navigation_tooltip.attach(self.detail_search_entry,
            lambda: '搜索摘要、凭证号、科目、往来单位、辅助核算；Enter 执行')
        self.detail_actions = ttk.Frame(self.detail_controls)
        self.detail_actions.grid(row=0, column=2, sticky="e")
        self.detail_more = ttk.Menubutton(self.detail_actions, text="更多", width=0)
        self.detail_more.pack(side="right")
        detail_menu = tk.Menu(self.detail_more, tearoff=False)
        detail_menu.add_command(label="取消科目限制", command=self.show_all_entries)
        detail_menu.add_command(label="清空搜索和列条件", command=self.clear_filter)
        detail_menu.add_separator()
        detail_menu.add_command(label="选择显示列…", command=lambda: self._open_columns(self, "detail"))
        detail_menu.add_command(label="导出当前明细 CSV…", command=self.export_csv)
        detail_menu.add_command(label="恢复日期顺序", command=self.reset_detail_sort)
        detail_menu.add_command(label="导出所选凭证完整分录 CSV…", command=lambda: self.export_csv(selected=True))
        detail_menu.add_command(label="AI 抽查当前范围…", command=self.begin_review)
        detail_menu.add_command(label="交给 Agent…", command=group_ui.guard(self, lambda: analysis_ui.tasks(self)))
        detail_menu.add_command(label="复制所选凭证给 Agent…", command=self.copy_agent_query)
        self.detail_more.configure(menu=detail_menu)
        self.detail_mark = ttk.Button(self.detail_actions, text="关注", width=0,
                                      command=self.mark_selected_entry, state="disabled")
        self.detail_filter_button = ttk.Button(self.detail_actions, text='筛选', width=0,
                                               style='Ghost.TButton', command=self._open_detail_filter)
        self.detail_filter_button.pack(side='right', padx=(0, 4))
        self.navigation_tooltip.attach(self.detail_filter_button, lambda: '单击列标题排序；右击可筛选、隐藏或恢复列')
        self.detail_controls.bind("<Configure>", self._resize_detail_controls)
        self.detail_scope.bind("<Configure>", self._resize_detail_controls)
        self.detail_actions.bind("<Configure>", self._resize_detail_controls)
        self.detail_filter_bar = ttk.Frame(frames[1], padding=(6, 0, 6, 4))
        self.detail_filter_bar.bind("<Configure>", self._layout_filter_chips)
        self.detail_page_label = tk.StringVar(value="第 1 / 1 页")
        self.detail_body = ttk.Panedwindow(frames[1], orient="horizontal")
        self.detail_body.pack(fill="both", expand=True)
        self.detail_body.bind("<Configure>", self._fit_detail_account_pane)
        self.detail_accounts = AccountNavigation(self.detail_body, self._choose_detail_account)
        self.detail_table = ttk.Frame(self.detail_body)
        self.detail_body.add(self.detail_table, weight=1)
        self.detail_view = tree(self.detail_table, VIEW_COLUMNS["detail"])
        self.detail_view.configure(style="Compact.Treeview")
        self._fit_date_column()
        self.detail_filter_images = (filter_arrow(self.detail_view), filter_arrow(self.detail_view, active=True))
        self.detail_heading_menu = tk.Menu(self.detail_view, tearoff=False)
        self.detail_restore_menu = tk.Menu(self.detail_heading_menu, tearoff=False)
        self._bind_detail_headings()
        self.detail_tools = TableTools(self.detail_view, {"debit", "credit", "original"},
                                       panel_parent=self.workbench.calculator_host("明细账"), show_stats=False, merged_feedback=True,
                                       on_toggle=lambda reveal: self.workbench.set_calculator(self.detail_tools, "明细账", reveal))
        self.detail_selection = VoucherSelection(self.detail_view, lambda row: self.detail_voucher_keys.get(row), self._update_detail_mark)
        self.detail_tools.stats.trace_add('write', lambda *_: self.detail_selection.show_feedback(self.detail_tools.stats.get()))
        self.voucher_actions.attach(self.detail_view, lambda row: self.detail_voucher_keys.get(row))
        self.detail_bottom = selection_bar(self.detail_table, self.detail_selection)
        self.detail_paging = ttk.Frame(self.detail_bottom)
        self.detail_bottom.bind("<Configure>", self._fit_pager, add="+")
        self.detail_prev = ttk.Button(self.detail_paging, text="‹ 上一页", width=0, style="Ghost.TButton",
                                      command=lambda: self.change_detail_page(-1), state="disabled")
        self.detail_prev.pack(side="left")
        ttk.Label(self.detail_paging, textvariable=self.detail_page_label).pack(side="left", padx=5)
        self.detail_next = ttk.Button(self.detail_paging, text="下一页 ›", width=0, style="Ghost.TButton",
                                      command=lambda: self.change_detail_page(1), state="disabled")
        self.detail_next.pack(side="left")
        self.detail_help = ttk.Button(self.detail_bottom, text='?', width=3, style='Ghost.TButton')
        self.detail_help.grid(row=0, column=3, sticky='e', padx=(3, 0))
        self.navigation_tooltip.attach(self.detail_help, lambda: self.detail_tools.selection_hint)
        self.detail_help.configure(command=lambda: self.detail_selection.show_feedback(self.detail_tools.selection_hint))
        self.detail_join = self.workbench.join_control(self.detail_actions, lambda: self.detail_selection.action_keys())
        self.detail_join.pack(side="right", padx=4)
        self.detail_join.bind("<Configure>", self._resize_detail_controls)
        self.detail_mark.pack(side="right")

        self._register_column_view("detail", self.detail_view)
        self.detail_view.bind("<Double-1>", self.open_voucher)
        self.detail_view.bind("<Return>", self.open_voucher)
        self.detail_view.bind("<<TreeviewSelect>>", self._update_detail_mark, add="+")
        self.detail_view.bind("<<TreeviewSelect>>", self._follow_detail, add="+")
        self._update_detail_headings()
        self.report_views: dict[str, ttk.Treeview] = {}
        self.report_info: dict[str, tk.StringVar] = {}
        self.report_combos: dict[str, ttk.Combobox] = {}
        self.report_tools = {}
        for kind, frame in (("balance_sheet", frames[2]), ("income_statement", frames[3])):
            top = ttk.Frame(frame, padding=5)
            top.pack(fill="x")
            ttk.Label(top, text="报表来源", style="Hint.TLabel").pack(side="left")
            combo = ttk.Combobox(top, textvariable=self.report_source[kind], values=("无报表",), state="readonly", width=40)
            combo.pack(side="left", fill="x", expand=True, padx=8)
            ttk.Button(top, text='分析', width=0, command=group_ui.guard(
                self, lambda k=kind: self.analyze_report(self.report_options[k].get(self.report_source[k].get()))
            )).pack(side='right')
            self.report_combos[kind] = combo
            combo.bind("<<ComboboxSelected>>", lambda _e, report_kind=kind: self.refresh_report(report_kind))
            info = tk.StringVar(value="尚未导入报表。")
            self.report_info[kind] = info
            ttk.Label(frame, textvariable=info, padding=(8, 3), foreground=theme.MUTED, wraplength=760, justify="left").pack(fill="x")
            columns = [("left_item", "项目", 230), ("left_a", "金额 1", 125), ("left_b", "金额 2", 125), ("left_c", "金额 3", 125)]
            if kind == "balance_sheet":
                columns += [("right_item", "右侧项目", 230), ("right_a", "右侧金额 1", 125), ("right_b", "右侧金额 2", 125), ("right_c", "右侧金额 3", 125)]
            columns += [("source", "来源行", 260)]
            self.report_views[kind] = tree(frame, columns)
            self.report_views[kind].configure(displaycolumns=[key for key, _, _ in columns if key != "source"])
            self.report_tools[kind] = TableTools(self.report_views[kind], {"left_a", "left_b", "left_c", "right_a", "right_b", "right_c"},
                panel_parent=self.workbench.calculator_host(REPORT_LABELS[kind]), show_stats=False, merged_feedback=True,
                on_toggle=lambda reveal, report_kind=kind: self.workbench.set_calculator(self.report_tools[report_kind], REPORT_LABELS[report_kind], reveal))
        self._bind_links()
        check_top = ttk.Frame(frames[4], padding=5)
        check_top.pack(fill="x")
        ttk.Label(check_top, text="这里只列需要核对的线索；金额差异不影响查看原始分录。", style="Hint.TLabel").pack(side="left")
        ttk.Button(check_top, text="设置核对范围", command=self.open_reconciliation).pack(side="right")
        self.check_view = tree(frames[4], [("level", "级别", 70), ("category", "类别", 130), ("subject", "对象", 250), ("detail", "说明", 650)])
        source_top = ttk.Frame(frames[5], padding=5)
        source_top.pack(fill="x")
        ttk.Button(source_top, text="添加表格", command=self.import_file, style="Accent.TButton").pack(side="left")
        source_more = ttk.Menubutton(source_top, text="更多", width=0)
        source_more.pack(side="right")
        source_menu = tk.Menu(source_more, tearoff=False)
        source_menu.add_command(label="移除所选导入…", command=self.delete_selected_source)
        source_more.configure(menu=source_menu)
        ttk.Button(source_top, text="查看预检详情", command=self.show_precheck_detail).pack(side="left", padx=6)
        ttk.Button(source_top, text="导出导入质量报告…", command=self.export_import_report).pack(side="right")
        source_choice = ttk.Frame(frames[5], padding=(5, 2, 5, 6))
        source_choice.pack(fill="x")
        ttk.Label(source_choice, text="总览使用的科目余额表").pack(side="left")
        self.balance_combo = ttk.Combobox(source_choice, textvariable=self.balance_source, values=("无余额表",), state="readonly", width=45)
        self.balance_combo.pack(side="left", padx=8)
        self.balance_combo.bind("<<ComboboxSelected>>", lambda _e: self.refresh_summary())
        ttk.Label(source_choice, text="切换来源只影响显示，不会合并不同期间。", style="Hint.TLabel").pack(side="left")
        self.source_view = tree(frames[5], [("file", "文件", 220), ("sheet", "工作表", 130), ("kind", "类型", 85), ("rows", "有效行", 80), ("precheck", "导入预检", 170), ("hash", "SHA-256", 220), ("path", "原始路径", 430)])
        self.source_view.configure(displaycolumns=("file", "sheet", "kind", "rows", "precheck"))
        self.source_view.bind("<Double-1>", lambda _event: self.show_precheck_detail())
        mark_top = ttk.Frame(frames[6], padding=5)
        mark_top.pack(fill="x")
        mark_top.columnconfigure(0, weight=1)
        mark_search_row = ttk.Frame(mark_top)
        mark_search_row.grid(row=0, column=0, sticky='ew')
        ttk.Label(mark_search_row, text="查找").pack(side="left")
        mark_entry = ttk.Entry(mark_search_row, textvariable=self.mark_search, width=12)
        mark_entry.pack(side="left", fill="x", expand=True, padx=5)
        self.mark_entry = mark_entry
        mark_entry.bind("<Escape>", lambda _: self.clear_mark_search())
        mark_entry.bind("<Return>", lambda _event: self.refresh_marks())
        ttk.Button(mark_search_row, text="查找", style="Ghost.TButton", command=self.refresh_marks).pack(side="left")
        ttk.Button(mark_search_row, text="×", width=2, command=self.clear_mark_search).pack(side="left")
        mark_actions = ttk.Frame(mark_top)
        mark_actions.grid(row=0, column=1, sticky='e')
        mark_top.bind('<Configure>', lambda _event: self._flow_bar(mark_top, mark_search_row, mark_actions))
        self.mark_note_toggle = ttk.Button(mark_actions, text='编辑备注 ▸', style="Ghost.TButton", command=self.toggle_mark_note)
        self.mark_note_toggle.pack(side='left', padx=(8, 0))
        self.mark_join = self.workbench.join_control(mark_actions, lambda: self.mark_selection.action_keys())
        self.mark_join.pack(side='right', padx=4)
        self.mark_join.bind('<Configure>', lambda _: self._flow_bar(mark_top, mark_search_row, mark_actions))
        mark_more = ttk.Menubutton(mark_actions, text='更多', width=0)
        mark_more.pack(side='right')
        mark_menu = tk.Menu(mark_more, tearoff=False)
        mark_menu.add_command(label='取消关注，保留备注', command=self.remove_selected_mark)
        mark_menu.add_command(label='取消关注并删除备注…', command=lambda: self.remove_selected_mark(delete_notes=True))
        mark_menu.add_command(label='确认所选变更凭证…', command=self.confirm_selected_mark)
        mark_menu.add_separator()
        mark_menu.add_command(label='更新关注凭证 MD', command=self.export_marks)
        mark_menu.add_command(label='另存为 MD…', command=lambda: self.export_marks(as_new=True))
        mark_menu.add_separator()
        mark_menu.add_command(label='导出内部核查底稿…', command=self.export_workpaper)
        mark_menu.add_command(label='复制内部底稿', command=lambda: self.export_workpaper(copy=True))
        mark_menu.add_command(label='对外补充材料清单…', command=lambda: self.export_workpaper(external=True))
        mark_more.configure(menu=mark_menu)
        self.mark_view = tree(frames[6], [("date", "日期", 100), ("voucher", "凭证号", 105), ("summary", "摘要", 250), ("amount", "单边合计", 150), ("accounts", "涉及科目", 210), ("note", "备注摘要", 220), ("status", "复核状态", 150)])
        self.mark_tools = TableTools(self.mark_view, set(), show_stats=False)
        self.mark_selection = VoucherSelection(self.mark_view, lambda row: self.mark_keys.get(row), self._update_mark_actions)
        self.voucher_actions.attach(self.mark_view, lambda row: self.mark_keys.get(row))
        self.mark_tools.menu.add_command(label='取消所选关注…', command=self.remove_selected_mark)
        self.mark_view.cell_tooltip = CellTooltip(self.mark_view)
        selection_bar(frames[6], self.mark_selection)
        self.mark_view.bind("<<TreeviewSelect>>", self._load_selected_mark, add='+')
        self.mark_view.bind("<Double-1>", self.open_selected_mark_voucher)
        self.mark_view.bind("<Return>", self.open_selected_mark_voucher)
        self.mark_note_frame = ttk.Frame(frames[6], padding=(6, 6))
        self.mark_note = tk.Text(self.mark_note_frame, height=4, wrap="word", undo=True, background=theme.SURFACE, relief="solid", borderwidth=1,
                                 highlightthickness=1, highlightcolor=theme.ACCENT, highlightbackground=theme.BORDER_STRONG)
        self.mark_note.pack(fill="x", pady=(4, 5))
        self.mark_note_status = tk.StringVar()
        ttk.Label(self.mark_note_frame, textvariable=self.mark_note_status, style="Hint.TLabel").pack(anchor="w")
        ttk.Button(self.mark_note_frame, text="重读已保存备注…", command=lambda: self.note_hub.reload(self.mark_note)).pack(anchor="e")
        from .jev_ui import ReviewPanel
        self.review_panel = ReviewPanel(frames[7], self)
        self.table_fit = WorkspaceTableFit(self, [self.summary_view, self.detail_view, *self.report_views.values(), self.mark_view])
        for view in (self.summary_view, self.detail_view, *self.report_views.values()):
            view.cell_tooltip = CellTooltip(view)
        self.tabs.bind("<<NotebookTabChanged>>", self._page_changed)
        self.status_bar = ttk.Frame(self.workspace)
        self.status_bar.pack(fill="x")
        self.busy_bar = ttk.Progressbar(self.status_bar, mode="indeterminate", style="Thin.Horizontal.TProgressbar", length=120)
        self.status_label = ttk.Label(self.status_bar, textvariable=self.status, anchor="w", style="Status.TLabel")
        self.status_label.pack(fill="x")
        self.status.trace_add('write', self._global_feedback)
        feedback_sources = [(self.balance_tools, 'accounts', None)] + [
            (self.report_tools[kind], 'reports', kind) for kind in self.report_tools]
        for tools, page, kind in feedback_sources:
            tools.stats.trace_add('write', lambda _a, _b, _c, tool=tools, p=page, k=kind:
                                  self._table_stats_feedback(tool, p, k))
        self.welcome = ttk.Frame(self.content)
        self.welcome.place(relx=0, rely=0, relwidth=1, relheight=1)
        welcome_body = ttk.Frame(self.welcome)
        welcome_body.place(relx=0.5, rely=0.44, anchor="center")
        ttk.Label(welcome_body, text="从一份账簿开始", style="Welcome.TLabel").pack(pady=(0, 14))
        ttk.Label(welcome_body, text=f'DudLedger · {DISPLAY_VERSION}', foreground=theme.ACCENT).pack(pady=(0, 10))
        hint = "选择 Excel 或 CSV，开始查账"
        try:
            from tkinterdnd2 import TkinterDnD, DND_FILES
            # 0.4.3 ships the native Tk 8.6 library for Apple silicon.
            require = getattr(TkinterDnD, 'require', None) or TkinterDnD._require
            require(self.controller)
            self.drop_target_register(DND_FILES)
            self.dnd_bind('<<Drop>>', self._drop_books)
            hint = "将 Excel 或 CSV 拖到这里，开始查账"
        except (ImportError, RuntimeError, tk.TclError, OSError, AttributeError):
            pass
        ttk.Label(welcome_body, text=hint, style="Hint.TLabel").pack(pady=(0, 28))
        actions = ttk.Frame(welcome_body)
        actions.pack()
        self.welcome_import = RoundedButton(actions, text="导入 Excel / CSV", variant="primary", command=self.import_file)
        self.welcome_import.pack(side="left", padx=5)
        RoundedButton(actions, text="打开已有账套", variant="secondary", command=self.open_book).pack(side="left", padx=5)
        ttk.Label(welcome_body, text="默认在本机处理  ·  保留原表", style="Hint.TLabel").pack(pady=(22, 0))
        self.bind("<Configure>", self._resize_workspace, add="+")
        self.after_idle(self._resize_workspace)
        self._page_changed()

    def current_page(self):
        selected = self.tabs.select()
        return next((key for key, frame in self.page_frames.items() if str(frame) == selected), None)

    def _navigate(self, page):
        if page == 'reports' and self.store:
            self.workbench.show_statement(full=True)
            return
        if self.workbench.statement.full:
            self.workbench.statement.zoom()
        self.select_page(page)

    def select_page(self, page):
        self.tabs.select(self.page_frames[page])

    def _focus_context_search(self, _event=None):
        page = self.current_page()
        entry = {'entries': self.detail_search_entry, 'accounts': self.summary_entry,
                 'marks': self.mark_entry}.get(page)
        if page in ('reports', 'review') and self.store:
            if page == 'reports':
                view = self.report_views[self.report_kind.get()]
            else:
                view = self.review_panel.view
            self._find_in_table(view, '查找本页' if page == 'review' else '查找报表')
        elif entry is None:
            self.status.set("请先打开账套。")
        else:
            entry.focus_set()
            entry.selection_range(0, 'end')
        return 'break'

    def _find_in_table(self, view, title):
        """Find rendered rows without changing a user's batch selection."""
        if getattr(self, '_find_bar', None):
            self._find_bar.destroy()
        bar = self._find_bar = ttk.Frame(self.workspace, padding=(12, 2))
        bar.pack(fill="x", before=self.content)
        ttk.Label(bar, text=title).pack(side="left")
        query = ttk.Entry(bar, width=18)
        query.pack(side="left", fill="x", expand=True, padx=6)
        count = ttk.Label(bar)
        count.pack(side="left", padx=4)
        view.tag_configure('find_hit', background=theme.ACCENT_SOFT, foreground=theme.ACCENT_INK)
        last = None
        term = ''

        def clear(_event=None):
            if last and view.winfo_exists() and view.exists(last):
                tags = tuple(t for t in view.item(last, 'tags') if t != 'find_hit')
                view.item(last, tags=tags)
            if _event is not None:
                self._find_bar = None

        def find(event=None):
            nonlocal last, term
            clear()
            value = query.get().strip().casefold()
            columns = view.cget('displaycolumns')
            if columns == '#all' or tuple(columns) == ('#all',):
                columns = view.cget('columns')
            matches = [row for row in view.get_children()
                       if any(value in str(view.set(row, col)).casefold() for col in columns)] if value else []
            index = (matches.index(last) + 1) % len(matches) if term == value and last in matches else 0
            term = value
            last = matches[index] if matches else None
            if last:
                view.item(last, tags=('find_hit', *view.item(last, 'tags')))
                view.see(last)
            count.configure(text=f'{index + 1}/{len(matches)}' if last else '无匹配' if term else '')
            return 'break'

        ttk.Button(bar, text="查找下一个", command=find).pack(side="left")
        ttk.Button(bar, text="×", width=2, command=bar.destroy).pack(side="right")
        query.bind("<Return>", find)
        query.bind("<Escape>", lambda _: bar.destroy())
        bar.bind("<Destroy>", clear)
        query.focus_set()

    def switch_report(self):
        if getattr(self, '_find_bar', None):
            self._find_bar.destroy()
        for kind, frame in self.report_frames.items():
            if kind == self.report_kind.get():
                frame.pack(fill='both', expand=True)
            else:
                frame.pack_forget()
        if hasattr(self, 'report_tools'):
            self.workbench.page_changed()

    def analyze_report(self, source_id):
        if source_id is None:
            raise ValueError('请先选择已导入的报表')
        analysis_ui.statements(self, source_id)

    def toggle_group(self):
        if self.workbench.visible and self.workbench.mode == 'group':
            return self.workbench.hide()
        self.workbench.group.show()

    def open_book_menu(self, anchor=None):
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label='追加导入账簿…', command=self.import_file)
        menu.add_command(label='多方挂账…', command=group_ui.guard(self, lambda: analysis_ui.parties(self)))
        menu.add_command(label='导入逐户余额…', command=group_ui.guard(self, lambda: analysis_ui.import_aux(self)))
        menu.add_command(label='Agent 接力与待复核…', command=group_ui.guard(self, lambda: analysis_ui.tasks(self)))
        menu.add_command(label='查看原表与复制金额', command=self._open_original_report)
        menu.add_command(label='打开账套…', command=self.open_book)
        menu.add_command(label='备份账套…', command=self.backup_book)
        menu.add_command(label='尽调主体名单…', command=self.open_related_parties)
        menu.add_command(label='核对日期和同号凭证…', command=self.inspect_integrity)
        menu.add_command(label='新建账套…', command=self.new_book)
        menu.add_separator()
        menu.add_command(label='导入记录…', command=lambda: self.open_utility('导入记录'))
        menu.add_command(label='核对提醒…', command=lambda: self.open_utility('核对提醒'))
        menu.add_separator()
        menu.add_command(label='退出当前账套', command=self.close_book)
        try:
            if anchor:
                menu.tk_popup(anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height())
            else:
                menu.tk_popup(self.book_button.winfo_rootx() + self.book_button.winfo_width(), self.book_button.winfo_rooty())
        finally:
            menu.grab_release()

    def _open_original_report(self):
        if self.workbench.statement.visible and self.workbench.statement.doc:
            self.workbench.statement.show_source()
        elif self.workbench.hide():
            self.select_page('reports')

    def _page_changed(self, _event=None) -> None:
        if getattr(self, '_find_bar', None):
            self._find_bar.destroy()
        selected = self.tabs.select()
        if not selected:
            return
        index = self.tabs.index(selected)
        self.page_title.set(self.page_names[index] if self.store else "开始核查")
        for page, button in enumerate(self.nav_buttons):
            button.state(["selected" if page == index else "!selected"])
        self._resize_workspace()
        self.workbench.page_changed()
        if self.current_page() in ('entries', 'marks'):
            self.status_bar.pack_forget()
        elif not self.status_bar.winfo_manager():
            self.status_bar.pack(fill='x')
        self.statement_toggle.configure(state='normal' if self.store else 'disabled')
        self._detail_caption()
        self.import_cta.configure(variant='secondary' if self.store else 'primary')
        if self.store or self.welcome.winfo_manager():
            self.import_cta.pack_forget()
        elif not self.import_cta.winfo_manager():
            self.import_cta.pack(side='right')
        if self.current_page() == "review":
            self.review_panel.refresh()

    def _table_stats_feedback(self, tools, page, kind=None):
        if self.current_page() != page:
            return
        if kind is not None and self.report_kind.get() != kind:
            return
        text = tools.stats.get()
        if text:
            self.status.set(text)
            return
        if page == 'accounts':
            self.status.set('科目总览 · 单击科目进入明细')
        elif kind:
            self.status.set(f'{REPORT_LABELS[kind]} · 框选金额可复制或计算')

    def _global_feedback(self, *_args):
        if not hasattr(self, 'detail_selection'):
            return
        page = self.current_page()
        selection = self.detail_selection if page == 'entries' else self.mark_selection if page == 'marks' else None
        if self.status_bar.winfo_manager() and page in ('entries', 'marks'):
            self.status_bar.pack_forget()
        elif not self.status_bar.winfo_manager() and page not in ('entries', 'marks'):
            self.status_bar.pack(fill='x')
        if selection is not None:
            text = self.status.get()
            selection.show_feedback(text)
            token = object()
            self._feedback_token = token
            def clear():
                if self._feedback_token is token and selection.feedback == text:
                    selection.show_feedback('')
            self.after(4500, clear)

    def _detail_calculator_active(self) -> bool:
        return (self.workbench.visible and self.workbench.mode == "calculator"
                and self.workbench.active_tools is self.detail_tools and self.current_page() == "entries")

    def _detail_calculator_changed(self, visible: bool) -> None:
        if not visible:
            self._show_sidebar_with_calculator = False
        self._resize_workspace()

    def _toggle_sidebar(self) -> None:
        narrow = self.winfo_width() < 960
        self._sidebar_expanded = not (self._sidebar_mode == 'text')
        self._sidebar_narrow_override = narrow and self._sidebar_expanded
        self.controller.preferences['sidebar_expanded'] = self._sidebar_expanded
        self.controller._save_preferences()
        self._resize_workspace()

    def busy_start(self, label: str | None = None) -> None:
        """Show indeterminate progress in the status bar (and mark the main CTA)."""
        self._busy_count = getattr(self, "_busy_count", 0) + 1
        if self._busy_count == 1:
            page = self.current_page()
            selection = self.detail_selection if page == 'entries' else self.mark_selection if page == 'marks' else None
            if selection is not None:
                selection.show_feedback(label or '正在处理…')
            else:
                if not self.busy_bar.winfo_manager():
                    self.busy_bar.pack(side="left", padx=(18, 6), before=self.status_label)
                self.busy_bar.start(80)
            if label:
                self._busy_prev_status = self.status.get()
                self.status.set(label)
            self.import_cta.configure(state="disabled")

    def busy_stop(self) -> None:
        self._busy_count = max(0, getattr(self, "_busy_count", 0) - 1)
        if self._busy_count == 0:
            self.busy_bar.stop()
            self.busy_bar.pack_forget()
            if hasattr(self, "_busy_prev_status"):
                self.status.set(self._busy_prev_status)
                del self._busy_prev_status
            self.import_cta.configure(state="normal")

    def refresh_workbench_badge(self, count: int) -> None:
        self.workbench_count = max(0, int(count))
        self.update_workbench_presentation()

    def update_workbench_presentation(self) -> None:
        count = getattr(self, 'workbench_count', 0)
        detached = bool(getattr(self.workbench, 'detached', False))
        state = ' · 独立显示' if detached and self.workbench.issues_visible else ''
        text = '问题工作台' + (f'  {count}' if count else '') + state
        self.workbench_button.configure(text=text)
        issues_open = ((detached and self.workbench.window.state() != 'withdrawn') or
                       (not detached and self.workbench.visible and self.workbench.mode == 'issues'))
        self.workbench_button.state(['selected'] if issues_open else ['!selected'])

    def _sidebar_button(self, parent, title, icon, command, *, padx=9, side=None, expand=False, tool=False):
        image = self.sidebar_icons[icon] = navigation_icon(self, icon)
        button = ttk.Button(parent, text=title, image=image, width=0, command=command)
        button._nav_tool = tool
        if side:
            button.pack(side=side, fill="x" if expand else "none", expand=expand, padx=padx, pady=1)
        else:
            button.pack(fill="x", padx=padx, pady=1)
        self.sidebar_buttons.append(button)
        self.navigation_tooltip.attach(button, lambda: str(button.cget("text")) if self._sidebar_mode == "icons" else "")
        return button

    def _render_sidebar(self, mode: str) -> None:
        if mode == self._sidebar_mode:
            return
        self.navigation_tooltip.hide()
        self._sidebar_mode = mode
        if mode == "hidden":
            self.sidebar.grid_remove()
            return
        expanded = mode == "text"
        self.sidebar.grid()
        if expanded:
            self.rail_brand.pack_forget()
            self.sidebar_brand.pack(fill="x", before=self.sidebar_pages)
            for heading, button in self.sidebar_groups:
                heading.pack(anchor="w", padx=20, pady=(4, 2), before=button)
            self.sidebar_footer_label.pack(anchor="w", padx=11, pady=(4, 0))
        else:
            self.sidebar_brand.pack_forget()
            self.rail_brand.pack(before=self.sidebar_pages, pady=(8, 0))
            for heading, _button in self.sidebar_groups:
                heading.pack_forget()
            self.sidebar_footer_label.pack_forget()
        for button in self.sidebar_buttons:
            tool = getattr(button, '_nav_tool', False)
            style = ('Tool.Nav.TButton' if expanded else 'Rail.Tool.Nav.TButton') if tool else ('Nav.TButton' if expanded else 'Rail.Nav.TButton')
            button.configure(style=style, compound="left" if expanded else "image")

    def _resize_workspace(self, event=None) -> None:
        if event is not None and event.widget is not self:
            return
        compact = self.winfo_height() < 600
        if compact != getattr(self, '_compact_toolbar', False):
            self._compact_toolbar = compact
            self.main_toolbar.configure(padding=(10, 4) if compact else (12, 8))
            self.content.pack_configure(pady=(2, 0) if compact else (4, 0))
        hidden = False
        narrow = self.winfo_width() < 960
        if not narrow:
            self._sidebar_narrow_override = False
        show_text = self._sidebar_expanded and (not narrow or getattr(self, '_sidebar_narrow_override', False))
        mode = "hidden" if hidden else ("text" if show_text else "icons")
        sidebar_width = max(184, self.controller.font_size * 13)
        self.sidebar.configure(width=sidebar_width if mode == "text" else 56)
        self._render_sidebar(mode)
        if mode == 'text':
            if self.winfo_height() < 650:
                self.sidebar_brand.pack_forget()
                self.sidebar_footer_label.pack_forget()
            elif not self.sidebar_brand.winfo_manager():
                self.sidebar_brand.pack(fill='x', before=self.sidebar_pages)
                self.sidebar_footer_label.pack(anchor='w', padx=11, pady=(4, 0))
        collapse = self._sidebar_expanded
        self.sidebar_toggle.configure(
            text="折叠为图标" if collapse else "展开侧栏文字",
            image=self.sidebar_icons["collapse" if collapse else "expand"],
        )
        self.workbench.layout()
        self.table_fit.schedule()

    def _build_menu(self) -> None:
        menu = tk.Menu(self)
        # 文件菜单只保留最高频的三个动作；其余功能在各页面内（导入记录、明细账“更多”、关注凭证页）。
        files = tk.Menu(menu, tearoff=False)
        macos = self.tk.call("tk", "windowingsystem") == "aqua"
        files.add_command(label="导入账簿…", command=self.import_file, accelerator="⌘I" if macos else "Ctrl+I")
        files.add_command(label="打开账套…", command=self.open_book, accelerator="⌘O" if macos else "Ctrl+O")
        files.add_separator()
        files.add_command(label="退出当前账套", command=self.close_book)
        menu.add_cascade(label="文件", menu=files)
        review = tk.Menu(menu, tearoff=False)
        review.add_command(label="切换侧栏", command=self._toggle_sidebar,
                           accelerator="⌘⇧L" if macos else "Ctrl+Shift+L")
        review.add_command(label='查找 / 全文搜索', command=self._focus_context_search,
                           accelerator='⌘F' if macos else 'Ctrl+F')
        review.add_command(label="科目总览", command=lambda: self.select_page("accounts"))
        review.add_command(label="明细账", command=lambda: self.select_page("entries"))
        review.add_command(label="财务报表", command=lambda: self.select_page("reports"))
        review.add_command(label="关注凭证", command=lambda: self.select_page("marks"))
        review.add_command(label="问题工作台", command=self.workbench.show)
        review.add_command(label="AI 尽调线索", command=lambda: (self.review_panel.refresh(), self.select_page("review")))
        review.add_command(label="尽调主体名单…", command=self.open_related_parties)
        review.add_command(label="核对提醒…", command=lambda: self.open_utility("核对提醒"))
        review.add_command(label="核对范围…", command=self.open_reconciliation)
        menu.add_cascade(label="查看", menu=review)
        options = tk.Menu(menu, tearoff=False)
        options.add_command(label="偏好设置…", command=self.open_settings)
        options.add_command(label="新账套默认文件夹…", command=self.choose_book_folder)
        options.add_command(label="AI审查设置", command=self.open_review_rules)
        options.add_command(label="AI 抽查当前范围…", command=self.begin_review)
        menu.add_cascade(label="设置", menu=options)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label="重新查看使用引导", command=self.show_usage_tour)
        menu.add_cascade(label="帮助", menu=help_menu)
        self.configure(menu=menu)
        for dialog in self.utility_windows.values():
            dialog.configure(menu=menu)
        modifier = "Command" if macos else "Control"
        self.bind(f"<{modifier}-i>", lambda _event: self.import_file())
        self.bind(f"<{modifier}-o>", lambda _event: self.open_book())
        self.bind(f"<{modifier}-f>", self._focus_context_search)
        self.bind(f"<{modifier}-Shift-L>", lambda _event: self._toggle_sidebar())

    def open_utility(self, title: str) -> None:
        dialog = self.utility_windows[title]
        dialog.deiconify()
        dialog.lift()
        if title == "核对提醒":
            self.refresh_checks()

    def _register_column_view(self, kind: str, view: ttk.Treeview) -> None:
        self.column_views[kind].append(view)
        saved = self.store.display_columns(kind) if self.store else None
        view.configure(displaycolumns=visible_columns(kind, saved))
        view.dashed_grid.schedule()

    def _change_columns(self, kind: str, selected: list[str]) -> None:
        selected = visible_columns(kind, selected)
        if self.store:
            self.store.save_display_columns(kind, selected)
        self.column_views[kind] = [view for view in self.column_views[kind] if view.winfo_exists()]
        for view in self.column_views[kind]:
            view.configure(displaycolumns=selected)
            view.dashed_grid.schedule()
            if hasattr(view, "cell_tools"):
                view.cell_tools.schedule()
        self.table_fit.schedule()

    def _open_columns(self, parent: tk.Widget, kind: str) -> None:
        if not self.store:
            return
        ColumnDialog(parent, kind, visible_columns(kind, self.store.display_columns(kind)), lambda selected: self._change_columns(kind, selected))

    def open_settings(self) -> None:
        existing = getattr(self, 'settings_window', None)
        if existing is not None and existing.winfo_exists():
            existing.deiconify()
            existing.lift()
            return existing
        self.settings_window = SettingsDialog(self)
        return self.settings_window

    def show_usage_tour(self):
        return self.controller.show_usage_tour(self)

    def open_review_rules(self) -> None:
        if self.import_busy or self.review_panel.preparing:
            self.status.set("请完成或取消当前本地处理后再修改账套设置。")
            return
        if not self.store:
            messagebox.showinfo("请打开账套", "规则保存在当前账套，请先打开账套。", parent=self)
            return
        from .jev_ui import ReviewRulesDialog
        ReviewRulesDialog(self)

    def open_reconciliation(self) -> None:
        if self.import_busy or self.review_panel.preparing:
            self.status.set("请完成或取消当前本地处理后再修改账套设置。")
            return
        if not self.store:
            messagebox.showinfo("先选择项目", "请先新建或打开本地项目。", parent=self)
            return
        ReconciliationDialog(self)

    def open_related_parties(self) -> None:
        if self.import_busy or self.review_panel.preparing:
            self.status.set("请完成或取消当前本地处理后再修改账套设置。")
            return
        if not self.store:
            messagebox.showinfo("先选择项目", "请先新建或打开本地项目。", parent=self)
            return
        existing = getattr(self, 'related_parties_window', None)
        if existing is not None and existing.winfo_exists():
            existing.deiconify()
            existing.lift()
            return existing
        self.related_parties_window = RelatedPartiesDialog(self)
        return self.related_parties_window

    def _close_book_dialogs(self) -> bool:
        settings = getattr(self, 'settings_window', None)
        if settings is not None and settings.winfo_exists() and not settings._request_close():
            return False
        related = getattr(self, 'related_parties_window', None)
        if related is not None and related.winfo_exists():
            related.destroy()
        return True

    def _close(self) -> None:
        if not self.workbench.flush():
            return
        for dialog in list(self.voucher_windows | self.review_windows):
            if dialog.winfo_exists() and not dialog.request_close():
                return
        if not self._close_book_dialogs():
            return
        self.review_panel.cancel()
        self.tasks.cancel_all()
        self.workbench.statement.save()
        if self.store:
            self.store.close()
            self.controller.book_windows.pop(self.store.path.resolve(), None)
        self.destroy()
        self.controller.windows.discard(self)
        if not self.controller.windows:
            self.controller.destroy()

    def new_book(self) -> None:
        chosen = filedialog.asksaveasfilename(parent=self, title="新建项目文件", defaultextension=".sqlite", filetypes=[("项目文件", "*.sqlite")])
        if chosen:
            if Path(chosen).exists() and Path(chosen).stat().st_size:
                messagebox.showwarning("文件已存在", "请选择新的文件名；打开已有项目请用“打开项目”。", parent=self)
                return
            self.controller.open_book(Path(chosen), self)

    def open_book(self) -> None:
        chosen = filedialog.askopenfilename(parent=self, title="打开项目文件", filetypes=[("项目文件", "*.sqlite"), ("所有文件", "*")])
        if chosen:
            self.controller.open_book(Path(chosen), self)

    def close_book(self) -> None:
        """退出当前账套：关闭数据库回到欢迎页，不退出程序。"""
        if not self.store:
            self.status.set("当前没有打开的账套。")
            return
        if not self.workbench.flush():
            return
        for dialog in list(self.voucher_windows | self.review_windows):
            if dialog.winfo_exists() and not dialog.request_close():
                return
        if not self._close_book_dialogs():
            return
        self.review_panel.cancel()
        self.voucher_windows.clear()
        for child in list(self.winfo_children()):
            if isinstance(child, (ImportDialog, BatchImportDialog)):
                child.destroy()
        self.tasks.cancel_all()
        self.import_busy = False
        self.import_owner = None
        self._checks_cache = None
        self._check_render_token = None
        self._summary_render_token = None
        self.workbench.statement.save()
        self.group_company = ''
        self.mark_search.set('')
        self.detail_locate_target = None
        self.detail_voucher_keys = {}
        self.detail_row_records = {}
        self.mark_keys = {}
        self.mark_entry_ids = {}
        self.selected_mark_key = None
        self.detail_sort, self.detail_descending = 'date', False
        self.book_context.set("DudLedger")
        self.controller.book_windows.pop(self.store.path.resolve(), None)
        self.store.close()
        self.store = None
        self._reset_links()
        self.refresh_integrity()
        self.detail_accounts.reset()
        self.note_hub.unbind(self.mark_note)
        self.workbench.reset()
        self.workbench.hide()
        self.detail_tools.clear()
        self.balance_tools.clear()
        for tools in self.report_tools.values():
            tools.clear()
        self.detail_selection.set_scope(None)
        self.mark_selection.set_scope(None)
        self.account = None
        self.include_descendants = False
        self.account_label.set("全部科目")
        self._reset_detail_filters()
        self.summary_search.set("")
        self.summary_source.configure(values=(), state="disabled")
        self.balance_source.set("无余额表")
        for choice in self.report_source.values():
            choice.set("无报表")
        self.book_name.set("未打开账套")
        self.refresh_workbench_badge(0)
        self.title(f"DudLedger · {DISPLAY_VERSION}")
        self.refresh_all()
        self.review_panel.batch_id = None
        self.review_panel.job = None
        self.review_panel.refresh_rows()
        self.welcome.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.select_page("accounts")
        self._page_changed()
        self.status.set("已退出当前账套；可导入 Excel 或打开已有账套。")

    def _use_book(self, path: Path, *, prepared=None) -> None:
        if self.store and not self.workbench.flush():
            return
        try:
            new_store = prepared or LedgerStore(path)
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc), parent=self)
            return
        self.store = new_store
        self._reset_links()
        self.detail_accounts.reset()
        self.toggle_detail_accounts(self.store.setting("detail_account_tree", "hide") == "show", persist=False)
        self.detail_selection.set_scope(None)
        self.mark_selection.set_scope(None)
        self.workbench.reset()
        self.detail_offset = self.detail_total = 0
        self._checks_cache = None
        self._check_render_token = None
        self._summary_render_token = None
        self.review_panel._totals_cache = None
        self.review_panel._stale_token = None
        name = path.stem
        self.book_name.set(name if len(name) <= 24 else name[:23] + "…")
        self.welcome.place_forget()
        for kind, views in self.column_views.items():
            self.column_views[kind] = [view for view in views if view.winfo_exists()]
            for view in self.column_views[kind]:
                view.configure(displaycolumns=visible_columns(kind, self.store.display_columns(kind)))
        self.account = None
        self.account_label.set("全部科目")
        self._reset_detail_filters()
        self.summary_search.set("")
        self.include_descendants = False
        self.summary_source.configure(values=(), state="disabled")
        self.balance_source.set("无余额表")
        for choice in self.report_source.values():
            choice.set("无报表")
        self.title(f"DudLedger · {self.group_company or 'Beta'} · {path.name}")
        self.refresh_all()
        self.review_panel.refresh()
        self.show_book_home()
        self.refresh_integrity()
        self._page_changed()

    def import_file(self, *, local_only=True) -> None:
        self._select_import_files(True)

    def _select_import_files(self, local_only=True, chosen=None) -> None:
        if self.import_busy or self.review_panel.preparing:
            self.status.set("请先完成或取消当前处理。")
            return
        if chosen is None:
            chosen = filedialog.askopenfilenames(parent=self, title="选择账簿（可多选）",
                filetypes=[("Excel / CSV", "*.xlsx *.xlsm *.xls *.csv"), ("所有文件", "*")])
        if chosen:
            BatchImportDialog(self, [Path(path) for path in chosen], local_only=True)

    def _drop_books(self, event):
        paths = [Path(p) for p in self.tk.splitlist(event.data)]
        if self.grab_current() or self.import_busy:
            return 'refuse_drop'
        if len(paths) == 1 and paths[0].suffix.lower() in ('.sqlite', '.db') and paths[0].is_file():
            self.controller.open_book(paths[0], self)
        elif paths and all(p.suffix.lower() in ('.csv', '.xlsx', '.xlsm', '.xls') and p.is_file() for p in paths):
            self._select_import_files(chosen=paths)
        else:
            return 'refuse_drop'
        return 'copy'

    def choose_book_folder(self) -> None:
        chosen = filedialog.askdirectory(parent=self, title="选择新账套默认保存文件夹", initialdir=str(self.controller.book_folder))
        if chosen:
            self.controller.preferences['book_folder'] = str(Path(chosen).resolve())
            self.controller.preferences['book_location_mode'] = 'fixed'
            self.controller._save_preferences()
            self.status.set(f"新账套将保存在：{self.controller.book_folder}")

    def delete_selected_source(self) -> None:
        if self.import_busy or self.review_panel.preparing:
            self.status.set("正在处理账套，请完成或取消当前任务后再移除来源。")
            return
        if not self.store or not self.source_view.selection():
            messagebox.showinfo("先选择表格", "请在导入记录中选中要移除的工作表。", parent=self)
            return
        source_id = int(self.source_view.selection()[0])
        source = next((row for row in self.store.sources() if row["id"] == source_id), None)
        if source is None:
            self.refresh_all()
            return
        prompt = f'从当前账套移除“{source["filename"]} / {source["sheet"]}”的 {source["row_count"]} 行导入数据？\n\n原始文件不会删除；相关关注凭证的注释会保留，无法匹配时提示复核。'
        if not messagebox.askyesno("移除导入记录", prompt, parent=self):
            return
        if self.store.large_book():
            self.import_busy = True
            self.import_owner = self
            path = self.store.path
            self.status.set("正在移除所选来源；可继续浏览，退出账套可停止。")
            def work(cancelled, report):
                store = LedgerStore.connect_existing(path, readonly=False, cancelled=cancelled)
                try:
                    return store.delete_source(source_id)
                finally:
                    store.close()
            def finish(_):
                self.import_busy = False
                self.import_owner = None
                self.refresh_all()
                group_ui.guard(self, lambda: self.workbench.group.sync(self.store))()
                self.status.set(f'已移除 {source["filename"]} / {source["sheet"]}；原始文件未改动。')
            def failed(exc):
                self.import_busy = False
                self.import_owner = None
                messagebox.showerror("移除失败", f"本次移除未完成，可重试。\n{exc}", parent=self)
            self.tasks.submit('remove_source', work, finish, failed)
            return
        self.store.delete_source(source_id)
        group_ui.guard(self, lambda: self.workbench.group.sync(self.store))()
        self.refresh_all()
        self.refresh_integrity()
        self.status.set(f'已从账套移除 {source["filename"]} / {source["sheet"]}；原始文件未改动。')

    def show_precheck_detail(self) -> None:
        if not self.store or not self.source_view.selection():
            messagebox.showinfo("先选择表格", "请在导入记录中选中一条导入记录。", parent=self)
            return
        source_id = int(self.source_view.selection()[0])
        source = next((row for row in self.store.sources() if row["id"] == source_id), None)
        if source is None:
            return
        PrecheckDetailWindow(self, self.store.precheck_for_source(source_id), source)

    def export_import_report(self) -> None:
        if not self.store:
            messagebox.showinfo("先打开账套", "请先新建或打开本地账套。", parent=self)
            return
        chosen = filedialog.asksaveasfilename(parent=self, title="导出导入质量报告", defaultextension=".md", filetypes=[("Markdown", "*.md"), ("文本", "*.txt")])
        if not chosen:
            return
        try:
            count = self.store.export_import_report(Path(chosen))
            messagebox.showinfo("导出完成", f"已导出 {count} 条导入记录的中文质量报告。", parent=self)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc), parent=self)

    def export_csv(self, *, selected=False) -> None:
        if not self.store:
            return
        if selected:
            keys = self.detail_selection.action_keys()
            if not keys:
                messagebox.showinfo('导出', '请先选择凭证。', parent=self)
                return
            filters = dict(selected_keys=keys)
            title = f'导出所选 {len(keys)} 张凭证的完整分录'
        else:
            filters = self._detail_query_filters()
            title = ('按同张凭证查找' if self.by_voucher else '按分录查找') + f' · 导出 {self.detail_total} 行匹配明细'
            missing = getattr(self, 'detail_stats', {}).get('undated', 0)
            if missing and not messagebox.askokcancel('日期待核', f'{missing} 行日期无效，未纳入导出。继续吗？', parent=self):
                return
        chosen = filedialog.asksaveasfilename(parent=self, title=title, defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not chosen:
            return
        if self.protected_file(chosen):
            messagebox.showerror('无法导出', '请选择新文件名，避免覆盖原表或账套。', parent=self)
            return
        output, path = Path(chosen), self.store.path
        def export(cancelled, report):
            store = LedgerStore.connect_existing(path, cancelled=cancelled)
            temporary = None
            try:
                store.db.execute("BEGIN")
                with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".csv", delete=False) as handle:
                    temporary = Path(handle.name)
                count = store.export_entries(temporary, **filters)
                check_cancelled(cancelled)
                os.replace(temporary, output)
                return count
            finally:
                store.close()
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        def done(count):
            self.status.set(f"已导出全部 {count:,} 条匹配明细。")
            messagebox.showinfo("导出完成", f"已导出 {count:,} 行。", parent=self)
        if self.store.large_book():
            self.status.set("正在导出全部匹配明细…")
            self.tasks.submit('export', export, done,
                lambda exc: messagebox.showerror("导出失败", f"原文件已保留。\n{exc}", parent=self))
        else:
            try:
                done(export(Event(), lambda _: None))
            except Exception as exc:
                messagebox.showerror("导出失败", f"原文件已保留。\n{exc}", parent=self)

    def mark_selected_entry(self) -> None:
        self.mark_voucher_keys(self.detail_selection.action_keys())

    def mark_voucher_keys(self, keys) -> None:
        if not self.store or not keys or not self.note_hub.flush():
            return
        try:
            result = issue_store.mark_vouchers(self.store, keys)
            for key in keys:
                self.update_mark_indicators(key)
                self.note_hub.broadcast(key)
            self.status.set(f'新增关注 {result["added"]} 张，已关注 {result["duplicates"]} 张')
        except Exception as exc:
            messagebox.showerror('关注失败', str(exc), parent=self)

    def refresh_marks(self, select_key: str | None = None) -> None:
        if not self.note_hub.flush():
            return
        self.tasks.cancel("marks")
        if self.store and self.store.large_book():
            self._read_task("marks", read_marks, lambda result: self._render_marks(result[0], select_key, result[1]))
        else:
            marks, summaries = read_marks(self.store) if self.store else ([], {})
            self._render_marks(marks, select_key, summaries)

    def _render_marks(self, marks, select_key, summaries=None):
        if not self.note_hub.flush():
            return
        self.mark_tools.reset_selection()
        self.mark_view.delete(*self.mark_view.get_children())
        self.mark_keys = {}
        self.mark_entry_ids = {}
        self.note_hub.unbind(self.mark_note)
        self.selected_mark_key = None
        self.mark_note.delete('1.0', 'end')
        if not self.store:
            return
        needle = self.mark_search.get().strip().lower()
        self.mark_selection.set_scope((str(self.store.path), needle))
        self.mark_selection.checked.intersection_update(mark['key'] for mark in marks)
        if summaries is None:
            summaries = summaries_for_keys(self.store, [mark['key'] for mark in marks])
        for index, mark in enumerate(marks):
            row = summaries[mark['key']]
            status = '；'.join(part for part in (mark['status'] if mark['status'] != '正常' else '', row['status'] if not row['entry_id'] else '', row['amount_status']) if part)
            searchable = ' '.join(str(value) for value in row.values()) + ' ' + mark['note'] + ' ' + status
            if needle and needle not in searchable.lower():
                continue
            iid = str(index)
            self.mark_keys[iid] = mark['key']
            self.mark_entry_ids[iid] = row['entry_id']
            self.mark_view.insert('', 'end', iid=iid, values=(row['date'], row['voucher'], row['summary'], row['amount'], row['accounts'], mark['note'].replace('\n', ' '), status or '正常'))
            if mark['key'] == select_key:
                self.mark_view.selection_set(iid)
                self.mark_view.see(iid)
        self.mark_selection.refresh()
        self.mark_selection.set_context(f'关注记录 {len(marks)} 张 · 当前显示 {len(self.mark_view.get_children())} 张')
        self._load_selected_mark()
        self._sync_empty_states()

    def open_selected_mark_voucher(self, _event: object = None) -> None:
        mouse_event = _event is not None and getattr(_event, 'keysym', None) != 'Return'
        if mouse_event and self.mark_view.identify_column(_event.x) == "#0":
            return "break"
        row = (self.mark_view.identify_row(_event.y) if mouse_event
               else next(iter(self.mark_view.selection()), None))
        if row and row in self.mark_keys:
            self.workbench.open_key(self.mark_keys[row], from_marks=True)

    def _selected_mark_key(self) -> str | None:
        keys = self.mark_selection.action_keys()
        return keys[0] if len(keys) == 1 else None

    def _load_selected_mark(self, _event: object = None) -> None:
        key = self._selected_mark_key()
        if key == self.selected_mark_key:
            return
        if not self.note_hub.flush():
            previous = next((row for row, value in self.mark_keys.items() if value == self.selected_mark_key), None)
            if previous:
                self.mark_view.selection_set(previous)
            return
        self.note_hub.unbind(self.mark_note)
        self.selected_mark_key = key
        self.mark_note.delete("1.0", "end")
        if key and self.store:
            self.note_hub.bind(self.mark_note, self.mark_note, key, self.mark_note_status,
                               on_saved=lambda: self.update_mark_indicators(key))

    def edit_selected_mark(self) -> None:
        self.note_hub.flush()

    def update_mark_indicators(self, key):
        if not self.store:
            return
        mark = issue_store.note_record(self.store, key)
        for row in self.detail_view.get_children():
            # Update existing rows in place: do not reset cell selection or scroll.
            if getattr(self, "detail_voucher_keys", {}).get(row) == key:
                self.detail_view.set(row, "marked", "●" if mark else "")
                tags = tuple(tag for tag in self.detail_view.item(row, 'tags') if tag != 'marked')
                self.detail_view.item(row, tags=(('marked',) + tags) if mark else tags)
        if mark is not None and key not in self.mark_keys.values() and not getattr(self, "_marks_refresh_scheduled", False):
            self._marks_refresh_scheduled = True
            def refresh_later():
                self._marks_refresh_scheduled = False
                if self.store:
                    self.refresh_marks(select_key=self.selected_mark_key)
            self.after_idle(refresh_later)
        for row, row_key in self.mark_keys.items():
            if row_key == key and self.mark_view.exists(row) and mark:
                self.mark_view.set(row, "note", mark["note"].replace("\n", " "))

    def refresh_related_indicators(self) -> None:
        """Refresh only party labels; preserve query, checks, ranges and focus."""
        if not self.store:
            return
        party_index = build_party_index(self.store.related_parties())
        for row_id, record in getattr(self, 'detail_row_records', {}).items():
            if self.detail_view.exists(row_id):
                self.detail_view.set(row_id, 'related', indexed_party_match(record, party_index))
        panel = getattr(self, 'review_panel', None)
        if panel is not None:
            panel.refresh()

    def locate_issue_voucher(self, key):
        if not self.store or not self.workbench.flush():
            return
        item = issue_store.voucher_preview(self.store, key)
        entry_id = item["entry_id"]
        if entry_id is None:
            self.status.set("原凭证未匹配，可在工作台双击打开归集时快照。")
            return
        if self.detail_view.exists(str(entry_id)):
            self.select_page("entries")
            self.detail_view.selection_set(str(entry_id))
            self.detail_view.focus(str(entry_id))
            self.detail_view.see(str(entry_id))
            self.detail_view.focus_set()
            return
        if (self.account or self.detail_search or self.detail_conditions or any(self._period_bounds())):
            if not messagebox.askyesno("定位凭证", "目标分录不在当前显示范围内。清除科目和筛选，并按日期定位该分录？", parent=self):
                return
        self._clear_report_link()
        self.account = None
        self.include_descendants = False
        self.account_label.set("全部科目")
        self._reset_detail_filters()
        self.detail_sort, self.detail_descending = "date", False
        self.detail_locate_target = entry_id
        self.select_page("entries")
        self.refresh_details()

    def confirm_selected_mark(self) -> None:
        if not self.store or not self.workbench.flush():
            return
        keys = self.mark_selection.action_keys()
        marks = {item['key']: item for item in list_marks(self.store)}
        valid = [key for key in keys if key in marks and marks[key]['status'] != '未匹配']
        changed = [key for key in valid if marks[key]['status'] == '内容变化']
        if changed and not messagebox.askyesno('确认凭证内容', f'已核对 {len(changed)} 张内容变化的凭证，并确认继续关注？', parent=self):
            return
        from .voucher_notes import voucher_signature
        try:
            with self.store.db:
                for key in valid:
                    self.store.db.execute('UPDATE voucher_marks SET signature=? WHERE voucher_key=?', (voucher_signature(marks[key]['lines']), key))
            for key in valid:
                self.note_hub.broadcast(key)
            self.refresh_marks(select_key=self.selected_mark_key)
            self.status.set(f'已确认 {len(valid)} 张，未匹配跳过 {len(keys) - len(valid)} 张')
        except Exception as exc:
            messagebox.showerror('确认失败', str(exc), parent=self)

    def remove_selected_mark(self, *, delete_notes=False) -> None:
        if not self.store or not self.workbench.flush():
            return
        keys = self.mark_selection.action_keys()
        if not keys:
            return
        from .voucher_notes import unmark_many
        if delete_notes and not messagebox.askyesno('删除备注', f'取消 {len(keys)} 张凭证的关注并删除备注？问题关联及归集快照保留。', parent=self, default='no'):
            return
        try:
            unmark_many(self.store, keys, retain=not delete_notes)
            self.note_hub.unbind(self.mark_note)
            for key in keys:
                self.note_hub.broadcast(key)
                self.update_mark_indicators(key)
            self.mark_selection.clear()
            self.refresh_marks()
            self.status.set(f'已取消 {len(keys)} 张凭证的关注，问题关联保留')
        except Exception as exc:
            messagebox.showerror('取消关注失败', str(exc), parent=self)

    def toggle_mark_note(self):
        if self.mark_note_frame.winfo_manager():
            if self.note_hub.flush():
                self.mark_note_frame.pack_forget()
                self.mark_note_toggle.configure(text='编辑备注 ▸')
        elif len(self.mark_selection.action_keys()) == 1:
            self.mark_note_frame.pack(side='bottom', fill='x', before=self.mark_view.master)
            self.mark_note_toggle.configure(text='编辑备注 ▾')
            self._load_selected_mark()

    def _update_mark_actions(self):
        count = len(self.mark_selection.action_keys())
        self.mark_join.set_enabled(bool(count))
        self.mark_note_toggle.configure(state='normal' if count == 1 else 'disabled')
        if hasattr(self, 'mark_note'):
            if count != 1 and self.mark_note_frame.winfo_manager():
                if self.note_hub.flush():
                    self.mark_note_frame.pack_forget()
                    self.mark_note_toggle.configure(text='编辑备注 ▸')
            self._load_selected_mark()

    def export_marks(self, as_new: bool = False) -> None:
        if not self.workbench.flush():
            return
        if not self.store:
            return
        path_text = "" if as_new else self.store.setting("marked_export_path")
        if not path_text:
            chosen = filedialog.asksaveasfilename(parent=self, title="保存关注凭证 MD", defaultextension=".md", filetypes=[("Markdown", "*.md")])
            if not chosen:
                return
            path_text = chosen
        try:
            count, skipped = export_marks_md(self.store, Path(path_text))
            self.store.save_setting("marked_export_path", str(Path(path_text).resolve()))
            messagebox.showinfo("导出完成", f"已更新 {path_text}\n导出 {count} 张凭证；{skipped} 张待复核未导出。", parent=self)
        except Exception as exc:
            messagebox.showerror("导出失败", f"原 MD 文件已保留。\n{exc}", parent=self)

    def clear_summary_filter(self) -> None:
        self.summary_search.set("")
        self.refresh_summary()

    def clear_filter(self) -> None:
        self._reset_detail_filters()
        self.refresh_details()

    def _search_pending(self):
        pending = self.search.get().strip() != self.detail_search
        self.search_submit.configure(text='↵ 查找' if pending else '查找', style='Accent.TButton' if pending else 'Ghost.TButton')

    def submit_detail_search(self) -> None:
        self.by_voucher = False
        self.detail_search = self.search.get().strip()
        self._search_pending()
        self.detail_offset = 0
        self.refresh_details()

    def clear_detail_search(self) -> None:
        self.by_voucher = False
        self.detail_search = ''
        self.search.set('')
        self.detail_offset = 0
        self.refresh_details()

    def _has_detail_filter(self, column: str) -> bool:
        if column == "period":
            return any(self._period_bounds())
        return column in self.detail_conditions

    def _open_detail_filter(self, column: str | None = None) -> None:
        if self.store:
            initial = column or next((key for key in DETAIL_FILTER_LABELS if self._has_detail_filter(key)), "date")
            DetailFilterDialog(self, DETAIL_FILTER_LABELS, initial)

    def _bind_detail_headings(self):
        for key in ENTRY_SORT_COLUMNS:
            self.detail_view.heading(key, command=lambda selected=key: self.sort_details(selected))
        for sequence in ('<Button-2>', '<Button-3>'):
            self.detail_view.bind(sequence, self._detail_heading_context)
        if self.tk.call('tk', 'windowingsystem') == 'aqua':
            self.detail_view.bind('<Control-Button-1>', self._detail_heading_context)

    def _detail_heading_context(self, event):
        column = heading_column(self.detail_view, event.x, event.y)
        if column is None:
            return None
        menu = self.detail_heading_menu
        menu.delete(0, 'end')
        if column in DETAIL_FILTER_LABELS:
            menu.add_command(label='筛选此列…', command=lambda: self._open_detail_filter(column))
            if self._has_detail_filter(column):
                menu.add_command(label='清除此列筛选', command=lambda: self._set_detail_filter(column, None))
            menu.add_separator()
        shown = self._shown_detail_columns()
        menu.add_command(label='隐藏此列', state='normal' if len(shown) > 1 else 'disabled',
                         command=lambda: self._set_detail_column_visibility(column, False))
        hidden = [(key, title) for key, title, _ in VIEW_COLUMNS['detail'] if key not in shown]
        if hidden:
            self.detail_restore_menu.delete(0, 'end')
            for key, title in hidden:
                self.detail_restore_menu.add_command(label=title,
                    command=lambda selected=key: self._set_detail_column_visibility(selected, True))
            menu.add_cascade(label='恢复隐藏列', menu=self.detail_restore_menu)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return 'break'

    def _shown_detail_columns(self):
        shown = tuple(self.detail_view.cget('displaycolumns'))
        return tuple(self.detail_view.cget('columns')) if shown == ('#all',) else shown

    def _set_detail_column_visibility(self, column, visible):
        shown = self._shown_detail_columns()
        selected = [key for key in shown if key != column]
        if visible:
            selected.append(column)
        if selected:
            self._change_columns('detail', selected)

    def _set_detail_filter(self, column: str, condition: EntryCondition | tuple[str, str] | None) -> None:
        if column == "period":
            start, end = condition or ("不限", "不限")
            self.period_from.set(start)
            self.period_to.set(end)
        elif condition is None:
            self.detail_conditions.pop(column, None)
        else:
            self.detail_conditions[column] = condition
        self.detail_offset = 0
        self.refresh_details()

    def _refresh_scope_clear(self) -> None:
        self.detail_scope_clear.configure(state="normal" if getattr(self, "account", None) else "disabled")

    def _update_detail_mark(self, _event=None):
        count = len(self.detail_selection.action_keys())
        state = 'normal' if count else 'disabled'
        self.detail_mark.configure(state=state, style='Accent.TButton' if count else 'TButton')
        if hasattr(self, 'detail_join'):
            self.detail_join.set_enabled(bool(count))

    def reset_detail_sort(self) -> None:
        self.detail_sort = "date"
        self.detail_descending = False
        self.refresh_details()

    def sort_details(self, column: str, descending: bool | None = None) -> None:
        if column not in ENTRY_SORT_COLUMNS:
            return
        self.detail_descending = descending if descending is not None else (column != self.detail_sort or not self.detail_descending)
        self.detail_sort = column
        self.refresh_details()

    def show_all_entries(self) -> None:
        self._clear_report_link()
        self.account = None
        self.include_descendants = False
        self.account_label.set("全部科目")
        self.refresh_details()

    @staticmethod
    def _period_sort_key(pair: tuple[str, str]) -> tuple[int, int]:
        def as_int(value: str) -> int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
        return as_int(pair[0]), as_int(pair[1])

    def _period_bounds(self) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
        """起止均为闭区间（含当期）；只填一侧表示该侧不限；起止填反自动对调。"""
        start = self.period_options.get(self.period_from.get())
        end = self.period_options.get(self.period_to.get())
        if start and end and self._period_sort_key(start) > self._period_sort_key(end):
            start, end = end, start
        return start, end

    def _period_label(self) -> str:
        reverse = {value: key for key, value in self.period_options.items()}
        start, end = self._period_bounds()
        if start and end:
            return f"{reverse.get(start, self.period_from.get())} 至 {reverse.get(end, self.period_to.get())}"
        if start:
            return f"{reverse.get(start, self.period_from.get())} 起"
        if end:
            return f"至 {reverse.get(end, self.period_to.get())}"
        return "全部期间"

    def _reset_detail_filters(self) -> None:
        self.by_voucher = False
        self.detail_search = ""
        self.search.set("")
        self.detail_conditions.clear()
        self.period_from.set("不限")
        self.period_to.set("不限")

    def _sync_empty_states(self) -> None:
        if not hasattr(self, "_empty_states"):
            self._empty_states = {
                "accounts": EmptyState(self.summary_view.master, "accounts",
                                       "还没有科目总览", "导入科目余额表或序时账后自动出现。",
                                       "导入表格", self.import_file),
                "entries_plain": EmptyState(self.detail_view.master, "entries",
                                            "暂无分录", "导入序时账后在此查看全部明细。",
                                            "导入表格", self.import_file),
                "accounts_filtered": EmptyState(self.summary_view.master, "filter",
                                                "没有匹配的科目", "尝试其他编码或名称，或清除科目搜索。",
                                                "清除科目搜索", self.clear_summary_filter),
                "entries_filtered": EmptyState(self.detail_view.master, "filter",
                                               "没有符合搜索或筛选条件的分录", "调整条件，或清除搜索与筛选；科目范围可单独清除。",
                                               "清除搜索与筛选", self.clear_filter),
                "entries_account": EmptyState(self.detail_view.master, "entries",
                                              "当前科目范围没有分录", "可返回全部科目；不会建议重新导入已有账套。",
                                              "显示全部科目", self.show_all_entries),
                "marks": EmptyState(self.mark_view.master, "marks",
                                    "暂无关注凭证", "在明细账勾选凭证后点『关注』。",
                                    "去明细账", lambda: self.select_page("entries")),
                "marks_filtered": EmptyState(self.mark_view.master, "filter",
                                             "没有匹配的关注凭证", "清除关注列表搜索后查看全部记录。",
                                             "清除搜索", self.clear_mark_search),
            }
            for kind in REPORT_KINDS:
                self._empty_states[f"report_{kind}"] = EmptyState(
                    self.report_views[kind].master, "balance",
                    "尚未导入报表", "导入后在此查看；可在上方切换报表类型。",
                    "导入表格", self.import_file)
        states = self._empty_states
        account_empty = not self.summary_view.get_children()
        for key in ('accounts', 'accounts_filtered'):
            states[key].hide()
        if account_empty:
            states['accounts_filtered' if self.summary_search.get().strip() and self.store else 'accounts'].show()
        entry_keys = ('entries_plain', 'entries_filtered', 'entries_account')
        for key in entry_keys:
            states[key].hide()
        if not self.detail_view.get_children():
            filter_count = len(self.detail_conditions) + bool(self.detail_search) + self._has_detail_filter("period")
            if filter_count and self.store:
                states['entries_filtered'].show()
            elif self.account and self.store:
                states['entries_account'].show()
            else:
                states['entries_plain'].show()
        for kind in REPORT_KINDS:
            state = states[f"report_{kind}"]
            (state.hide() if self.report_views[kind].get_children() else state.show())
        states['marks'].hide()
        states['marks_filtered'].hide()
        if not self.mark_view.get_children():
            states['marks_filtered' if self.mark_search.get().strip() else 'marks'].show()

    def clear_mark_search(self) -> None:
        self.mark_search.set('')
        self.refresh_marks()

    def refresh_all(self) -> None:
        if not self.workbench.flush():
            return
        self.workbench.refresh_directory()
        for view in (self.source_view, self.mark_view):
            view.delete(*view.get_children())
        for view in self.report_views.values():
            view.delete(*view.get_children())
        if not self.store:
            for view in (self.summary_view, self.detail_view, self.check_view):
                view.delete(*view.get_children())
            self.detail_tools.reset_selection()
            self.balance_tools.reset_selection()
            self.balance_calc_sources.clear()
            self._sync_empty_states()
            return
        self.period_options = {f"{year}年{period}期": (year, period) for year, period in self.store.periods()}
        for variable in (self.period_from, self.period_to):
            if variable.get() != "不限" and variable.get() not in self.period_options:
                variable.set("不限")
        balance_sources = [source for source in self.store.sources() if source["kind"] == "balance"]
        self.balance_options = {f'{source["id"]}: {source["filename"]} / {source["sheet"]}': source["id"] for source in balance_sources}
        self.summary_source.configure(values=tuple(self.balance_options),
                                      state="readonly" if len(self.balance_options) > 1 else "disabled")
        self.balance_combo.configure(values=tuple(self.balance_options) if self.balance_options else ("无余额表",))
        if self.balance_source.get() not in self.balance_options:
            self.balance_source.set(next(reversed(self.balance_options)) if self.balance_options else "无余额表")
        self.refresh_summary()
        self._refresh_detail_accounts()
        self.refresh_details()
        for kind in REPORT_KINDS:
            report_sources = [source for source in self.store.sources() if source["kind"] == kind]
            self.report_options[kind] = {f'{source["id"]}: {source["filename"]} / {source["sheet"]}': source["id"] for source in report_sources}
            self.report_combos[kind].configure(values=tuple(self.report_options[kind]) if self.report_options[kind] else ("无报表",))
            if self.report_source[kind].get() not in self.report_options[kind]:
                self.report_source[kind].set(next(reversed(self.report_options[kind])) if self.report_options[kind] else "无报表")
            self.refresh_report(kind)
        self.workbench.statement.refresh()
        self.refresh_checks()
        for row in self.store.sources():
            kind_label = {"entry": "明细", "balance": "科目余额", "party_balance": "逐户余额", **REPORT_LABELS}.get(row["kind"], row["kind"])
            record = self.store.precheck_for_source(row["id"])
            precheck_label = record["verdict"] if record is not None else "无历史预检报告（旧版导入）"
            self.source_view.insert("", "end", iid=str(row["id"]), values=(row["filename"], row["sheet"], kind_label, row["row_count"], precheck_label, row["sha256"], row["original_path"]))
        self.refresh_marks()
        self._sync_empty_states()
        self.status.set(f"当前项目：{self.store.path.name}  ·  已导入 {len(self.store.sources())} 张表  ·  单击科目看明细，双击分录看凭证")

    def _read_task(self, key, operation, done):
        path = self.store.path
        def work(cancelled, report):
            store = LedgerStore.connect_existing(path, cancelled=cancelled)
            try:
                store.db.execute("BEGIN")
                return operation(store)
            finally:
                store.close()
        original = self.store
        revision = original.setting("data_revision")
        def current(result):
            if self.store is original and original.setting("data_revision") == revision:
                done(result)
        self.tasks.submit(key, work, current,
            lambda exc: self.status.set(f"读取失败，可重试：{exc}"))

    def refresh_summary(self):
        if not self.store:
            return
        selected_balance = self.balance_options.get(self.balance_source.get())
        search = self.summary_search.get().strip()
        self.balance_tools.reset_selection()
        self._summary_render_token = None
        self.tasks.cancel("summary")
        def render(found):
            self._render_summary(found)
        if self.store.large_book():
            self._read_task("summary", lambda store: store.summary(search, selected_balance), render)
        else:
            render(self.store.summary(search, selected_balance))

    def _render_summary(self, summary_rows):
        self.summary_view.delete(*self.summary_view.get_children())
        self.balance_calc_sources.clear()
        expansion_mode = self.store.setting("account_expansion_mode", "none")
        expanded = set(json.loads(self.store.setting("expanded_accounts", "[]"))) if expansion_mode == "custom" else set()
        by_code = {row["code"]: row for row in summary_rows if row["code"]}
        parent_keys = {}
        counts = {row["key"]: row["detail_count"] for row in summary_rows}
        for row in summary_rows:
            code = row["code"]
            parent_code = next((code[:size] for size in range(len(code) - 1, 0, -1) if code[:size] in by_code), None) if code else None
            parent_keys[row["key"]] = by_code[parent_code]["key"] if parent_code else ""
        for row in summary_rows:
            ancestor = parent_keys[row["key"]]
            while ancestor:
                counts[ancestor] += row["detail_count"]
                ancestor = parent_keys[ancestor]
        chunk_size = len(summary_rows) if len(summary_rows) <= 1000 else 150
        self._summary_render_token = token = object()
        parents = set(parent_keys.values())
        def append(start=0):
            if not self.winfo_exists() or self._summary_render_token is not token:
                return
            for row in summary_rows[start:start + chunk_size]:
                # When no supplied balance table exists, show computed period movement only.
                origin = self.balance_source.get() if row["balance_count"] else "已导入明细汇总"
                self.balance_calc_sources[row["key"]] = f'{origin} · 科目 {row["code"]} {row["name"]}'
                pd = row["reported_debit"] if row["balance_count"] else row["detail_debit"]
                pc = row["reported_credit"] if row["balance_count"] else row["detail_credit"]
                side_tag = "debit_row" if row["closing_debit"] and not row["closing_credit"] else "credit_row" if row["closing_credit"] and not row["closing_debit"] else ""
                tags = tuple(filter(None, ("account_parent" if counts[row["key"]] > row["detail_count"] else "", side_tag)))
                self.summary_view.insert(parent_keys[row["key"]], "end", iid=row["key"], text=("− 折叠" if expansion_mode == "all" or row["key"] in expanded else "+ 展开") if row["key"] in parents else "", open=expansion_mode == "all" or row["key"] in expanded,
                                         values=(row["code"], row["name"], amount(row["opening_debit"]), amount(row["opening_credit"]), amount(pd), amount(pc), amount(row["year_debit"]), amount(row["year_credit"]), amount(row["closing_debit"]), amount(row["closing_credit"]), counts[row["key"]]), tags=tags)
            if start + chunk_size < len(summary_rows):
                self.after(1, append, start + chunk_size)
            else:
                self.summary_view.dashed_grid.schedule()
                self.balance_tools.structure_changed()
                self._sync_empty_states()
        append()

    def refresh_checks(self):
        if not self.store:
            return
        token = (self.store.setting("data_revision", "0"), tuple((row["id"], row["sha256"], row["row_count"], row["imported_at"]) for row in self.store.sources()),
                 self.store.setting("reconciliation_plan"))
        if self._checks_cache and self._checks_cache[0] == token:
            if not self.store.large_book() or self.utility_windows["核对提醒"].winfo_ismapped():
                self._render_checks(self._checks_cache[1])
            return
        def render(findings):
            self._checks_cache = (token, findings)
            if not self.store.large_book() or self.utility_windows["核对提醒"].winfo_ismapped():
                self._render_checks(findings)
        if self.store.large_book():
            self._read_task("checks", run_checks, render)
        else:
            render(run_checks(self.store))

    def _render_checks(self, findings):
        self.check_view.delete(*self.check_view.get_children())
        self._check_render_token = token = object()
        def append(start=0):
            if not self.winfo_exists() or self._check_render_token is not token:
                return
            for f in findings[start:start + 150]:
                tag = "difference" if f.level == "差异" else "pending" if f.level == "待核" else ""
                self.check_view.insert("", "end", values=(f.level, f.category, f.subject, f.detail), tags=(tag,) if tag else ())
            if start + 150 < len(findings):
                self.after(1, append, start + 150)
        append()

    def refresh_report(self, kind: str) -> None:
        view = self.report_views[kind]
        view.wheel_scroll.cancel()
        self.report_tools[kind].reset_selection()
        view.delete(*view.get_children())
        if not self.store:
            return
        source_id = self.report_options[kind].get(self.report_source[kind].get())
        if source_id is None:
            self.report_info[kind].set("尚未导入报表。")
            self._sync_empty_states()
            return
        source = next(row for row in self.store.sources() if row["id"] == source_id)
        metadata = json.loads(source["mapping_json"])
        mapping, headers = metadata["mapping"], metadata.get("headers", [])
        def label(field: str, fallback: str) -> str:
            index = mapping.get(field)
            return headers[index] if index is not None and index < len(headers) and headers[index] else fallback
        view.heading("left_item", text=label("left_item", "项目"))
        view.heading("left_a", text=label("left_amount_1", "金额 1"))
        view.heading("left_b", text=label("left_amount_2", "金额 2"))
        view.heading("left_c", text=label("left_amount_3", "金额 3"))
        display = ["left_item", "left_a"]
        if "left_amount_2" in mapping:
            display.append("left_b")
        if "left_amount_3" in mapping:
            display.append("left_c")
        if kind == "balance_sheet" and "right_item" in mapping:
            for column, field, fallback in (("right_item", "right_item", "右侧项目"), ("right_a", "right_amount_1", "右侧金额 1"), ("right_b", "right_amount_2", "右侧金额 2"), ("right_c", "right_amount_3", "右侧金额 3")):
                view.heading(column, text=label(field, fallback))
            display.extend(("right_item", "right_a"))
            if "right_amount_2" in mapping:
                display.append("right_b")
            if "right_amount_3" in mapping:
                display.append("right_c")
        view.configure(displaycolumns=display)
        self.report_info[kind].set(f'{source["filename"]} · {source["sheet"]} · {source["row_count"]} 行 · 单击项目看相关明细，框选金额可合计及复制')
        for row in self.store.report_rows(source_id):
            values = [row["left_item"], report_amount(row["left_amount_1_cents"]), report_amount(row["left_amount_2_cents"]), report_amount(row["left_amount_3_cents"])]
            if kind == "balance_sheet":
                values.extend((row["right_item"], report_amount(row["right_amount_1_cents"]), report_amount(row["right_amount_2_cents"]), report_amount(row["right_amount_3_cents"])))
            values.append(f'{source["filename"]}/{source["sheet"]}:{row["row_no"]}')
            view.insert("", "end", iid=str(row["row_no"]), values=values)
        self._sync_empty_states()

    @staticmethod
    def _report_item_name(value: str) -> str:
        name = re.sub(r"\s+", "", value)
        name = re.sub(r"^[一二三四五六七八九十百\d]+[、.．：:]", "", name)
        name = re.sub(r"^(?:其中|加|减)[：:]", "", name)
        return name

    @staticmethod
    def _flow_bar(container, first, second, *, column=1, between=0):
        if container.winfo_width() < first.winfo_reqwidth() + second.winfo_reqwidth() + between + 12:
            second.grid(row=1, column=0, columnspan=column + 1, sticky="w", pady=(4, 0))
        else:
            second.grid(row=0, column=column, columnspan=1, sticky="e", pady=0)

    def _resize_detail_controls(self, event=None):
        width = self.detail_controls.winfo_width()
        if width <= 1:
            return
        wrap = max(120, min(340, width // 2))
        if int(self.detail_scope.cget('wraplength')) != wrap:
            self.detail_scope.configure(wraplength=wrap)
        search_width = self.detail_search_wrap.winfo_reqwidth() + 12
        scope_width = self.detail_scope_wrap.winfo_reqwidth()
        if width < scope_width + search_width + 12:
            self.detail_scope_wrap.grid_configure(columnspan=3)
            self.detail_search_wrap.grid_configure(row=1, column=0, columnspan=3)
            self.detail_actions.grid_configure(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        else:
            self.detail_scope_wrap.grid_configure(columnspan=1)
            self.detail_search_wrap.grid_configure(row=0, column=1, columnspan=1)
            self._flow_bar(self.detail_controls, self.detail_scope_wrap, self.detail_actions,
                           column=2, between=search_width)

    def _reset_entry_view(self):
        self._reset_detail_filters()
        self.detail_offset = 0
        self.show_all_entries()

    def _detail_caption(self):
        self.quick_detail.pack_forget()
        self.detail_count.pack_forget()
        self.link_period.pack_forget()
        if self.current_page() != 'entries':
            return
        if getattr(self, '_linked_report', None):
            bounds = self._period_bounds()
            doc = self.workbench.statement.docs.get(self._linked_report[0][1])
            text = '全部期间'
            if any(bounds):
                text = '本期发生' if doc and bounds == (doc.period.start, doc.period.end) else '指定期间'
            self.link_period.configure(text=text + ' · 科目发生额 ⇄')
            self.link_period.pack(side='right')
        else:
            self.quick_detail.pack(side='right')
        self.detail_count.configure(text=f'{self.detail_total:,} 条分录')
        self.detail_count.pack(side='left', padx=10)

    def _toggle_link_period(self):
        identity = self._linked_report[0]
        doc = self.workbench.statement.docs.get(identity[1])
        if any(self._period_bounds()):
            self._set_detail_filter('period', None)
        elif doc and doc.period.start:
            labels = tuple(f'{year}年{month}期' for year, month in (doc.period.start, doc.period.end))
            self.period_options.update(zip(labels, (doc.period.start, doc.period.end)))
            self._set_detail_filter('period', labels)
        else:
            self._open_detail_filter('period')

    def _follow_detail(self, _event=None):
        row = next(iter(self.detail_view.selection()), None)
        restored = getattr(self, '_restored_detail_row', None)
        self._restored_detail_row = None
        if _event is not None and row and restored == row:
            return
        record = getattr(self, 'detail_row_records', {}).get(row)
        panel = self.workbench.statement
        if record is not None:
            panel.follow([record['account_key']])
        elif panel.active is None and not getattr(self, '_linked_report', None):
            panel.follow([])

    def _detail_query_filters(self):
        period_start, period_end = self._period_bounds()
        conditions = tuple(self.detail_conditions[key] for key in sorted(self.detail_conditions))
        return dict(account=self.account, search=self.detail_search, conditions=conditions,
                    period_from=period_start, period_to=period_end, include_descendants=self.include_descendants,
                    sort_by=self.detail_sort, descending=self.detail_descending, by_voucher=self.by_voucher)

    def _fit_date_column(self):
        # Keep the day readable even after the workbench squeezes the ledger.
        minimum = self.controller.font_body.measure('2026-08-28') + 18
        width = max(minimum, self.detail_view.column('date', 'width'))
        self.detail_view.column('date', minwidth=minimum, width=width)

    def _fit_pager(self, _event=None):
        if self.detail_total <= 500:
            return
        narrow = self.detail_bottom.winfo_width() < 540
        self.detail_prev.configure(text='‹ 上页' if narrow else '‹ 上一页')
        self.detail_next.configure(text='下页 ›' if narrow else '下一页 ›')
        self.detail_paging.grid(row=1 if narrow else 0, column=0 if narrow else 2,
                                columnspan=4 if narrow else 1, sticky='e', padx=(5, 0))

    def change_detail_page(self, direction):
        self.detail_offset = max(0, self.detail_offset + direction * 500)
        self.refresh_details()

    def refresh_details(self) -> None:
        self.detail_accounts.sync(self.account)
        self.tasks.cancel("details")
        self.detail_tools.reset_selection()
        self.detail_view.wheel_scroll.cancel()
        self.detail_view.delete(*self.detail_view.get_children())
        self._update_detail_mark()
        self._update_detail_headings()
        if not self.store:
            return
        filters = self._detail_query_filters()
        scope = json.dumps(filters, sort_keys=True)
        if scope != getattr(self, "_detail_scope", None):
            self.detail_offset = 0
        self._detail_scope = scope
        selection_scope = json.dumps({k:v for k,v in filters.items() if k not in ('sort_by','descending')}, sort_keys=True)
        if self.detail_selection.checked and selection_scope != self.detail_selection.scope:
            self.status.set('查询范围已改变，已清空跨页勾选')
        self.detail_selection.set_scope(selection_scope)
        offset = self.detail_offset
        locate_id = getattr(self, "detail_locate_target", None)
        self.detail_locate_target = None
        def query(store):
            current_offset = offset
            if locate_id is not None:
                current_offset = issue_store.entry_page_offset(store, locate_id)
            page = store.entries_page(**filters, offset=current_offset)
            marked = {row["voucher_key"] for row in store.db.execute("SELECT voucher_key FROM voucher_marks")}
            parties = build_party_index(store.related_parties())
            return page, marked, parties, locate_id, store.scope_summary(**filters)
        self.detail_prev.configure(state="disabled")
        self.detail_next.configure(state="disabled")
        if self.store.large_book():
            self.detail_info.set("正在读取明细…")
            self._read_task("details", query, self._render_details)
        else:
            self._render_details(query(self.store))

    def _render_details(self, result):
        (rows_found, total, offset), marked_keys, party_index, *locate = result
        locate_id = locate[0] if locate else None
        self.detail_voucher_keys = {}
        self.detail_row_records = {}
        self.detail_total, self.detail_offset = total, offset
        self.detail_view.wheel_scroll.cancel()
        self.detail_view.delete(*self.detail_view.get_children())
        for row in rows_found:
            side_tag = "debit_row" if row["debit_cents"] and not row["credit_cents"] else "credit_row" if row["credit_cents"] and not row["debit_cents"] else ""
            self.detail_voucher_keys[str(row["id"])] = voucher_key(row)
            self.detail_row_records[str(row["id"])] = row
            marked = voucher_key(row) in marked_keys
            prefix = '↳ ' if 'match_origin' in row.keys() and row['match_origin'] != '本行命中' else ''
            tags = tuple(filter(None, ('marked' if marked else '', side_tag)))
            self.detail_view.insert("", "end", iid=str(row["id"]), values=("●" if marked else "", row["entry_date"], row["fiscal_year"], row["period"], ("⚠ " if row["voucher_pending"] else prefix) + f'{row["voucher_type"]}{row["voucher_no"]}', row["code"], row["name"], row["summary"], row["counterparty"], indexed_party_match(row, party_index), row["auxiliary"], row["currency"], row["original_amount"], amount(row["debit_cents"]), amount(row["credit_cents"]), row["maker"], f'{row["filename"]}/{row["sheet"]}:{row["row_no"]}'), tags=tags)
        self.detail_selection.refresh()
        if locate_id is not None and self.detail_view.exists(str(locate_id)):
            self.detail_view.selection_set(str(locate_id))
            self.detail_view.focus(str(locate_id))
            self.detail_view.see(str(locate_id))
            self.detail_view.focus_set()
            self._update_detail_mark()
        pages = max(1, (total + 499) // 500)
        self.detail_page_label.set(f"第 {offset // 500 + 1} / {pages} 页")
        if pages > 1:
            self._fit_pager()
        else:
            self.detail_paging.grid_forget()
        self.detail_prev.configure(state="normal" if offset else "disabled")
        self.detail_next.configure(state="normal" if offset + 500 < total else "disabled")
        filter_count = len(self.detail_conditions) + bool(self.detail_search) + self._has_detail_filter("period")
        stats = locate[1] if len(locate) > 1 else {}
        self.detail_stats = stats
        caption = f"{total:,} 行 · {stats.get('vouchers', 0):,} 张凭证"
        if total:
            caption += f"    借 {amount(stats.get('debit', 0)) or '0.00'}    贷 {amount(stats.get('credit', 0)) or '0.00'}"
        if getattr(self, 'by_voucher', False) and self.detail_search:
            caption += ' · ↳ 关键词在同凭证其他行，仅合计当前分录'
        if getattr(self, '_linked_report', False):
            caption += " · 所选科目发生额，非报表余额"
        if stats.get('undated'):
            caption += f" · 另有 {stats['undated']} 行日期待核"
        elif not filter_count:
            caption += '    双击查看凭证'
        self.detail_info.set(caption)
        if hasattr(self, 'detail_count'):
            largest = max((abs(r[key]) for r in rows_found for key in ('debit_cents', 'credit_cents')), default=0)
            self.entry_amount_width = self.controller.font_body.measure('-' + amount(largest)) + 14
            self.table_fit.schedule()
            self._detail_caption()
        self.detail_selection.set_context(self.detail_info.get())
        self._update_filter_chips()
        self._sync_empty_states()
        self._restore_position()

    def _update_filter_chips(self):
        for child in self.detail_filter_bar.winfo_children():
            child.destroy()
        has_period = self._has_detail_filter('period')
        if not self.detail_conditions and not self.detail_search and not has_period:
            self.detail_filter_bar.pack_forget()
            self.detail_filter_button.configure(text='筛选')
            return
        from .detail_filter_ui import condition_label
        self.detail_filter_bar.pack(fill='x', after=self.detail_controls)
        if self.detail_search:
            label = self.detail_search if len(self.detail_search) <= 24 else self.detail_search[:23] + '…'
            ttk.Button(self.detail_filter_bar, text=f'全文：{label} ×', style='Ghost.TButton',
                       command=self.clear_detail_search)
        if has_period:
            ttk.Button(self.detail_filter_bar, text=f'期间：{self._period_label()} ×', style='Ghost.TButton',
                       command=lambda: self._set_detail_filter('period', None))
        for column, condition in self.detail_conditions.items():
            ttk.Button(self.detail_filter_bar, text=condition_label(condition, DETAIL_FILTER_LABELS) + ' ×', style='Ghost.TButton',
                       command=lambda key=column: self._set_detail_filter(key, None))
        if self.detail_search and (self.by_voucher or self.account or self.detail_conditions or has_period):
            ttk.Button(self.detail_filter_bar, text='改回同一分录' if self.by_voucher else '在同张凭证内查找',
                       command=self.expand_search)
        if re.fullmatch(r"[+-]?(?:\d[\d,]*)(?:\.\d{1,2})?", self.detail_search):
            for key, label in (('debit', '按借方金额查'), ('credit', '按贷方金额查')):
                ttk.Button(self.detail_filter_bar, text=label, command=lambda k=key: self.amount_search(k))
        if re.fullmatch(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", self.detail_search):
            ttk.Button(self.detail_filter_bar, text='按日期查', command=lambda: self.amount_search('date'))
        ttk.Button(self.detail_filter_bar, text='清除搜索与筛选', style='Quiet.TButton', command=self.clear_filter)
        count = len(self.detail_conditions) + bool(self.detail_search) + bool(has_period)
        self.detail_filter_button.configure(text=f'筛选 {count}')
        self.after_idle(self._layout_filter_chips)

    def _layout_filter_chips(self, _event=None):
        width = max(100, self.detail_filter_bar.winfo_width() - 12)
        used = top = row_height = 0
        for child in self.detail_filter_bar.winfo_children():
            needed = min(width, child.winfo_reqwidth())
            height = child.winfo_reqheight()
            if used and used + needed > width:
                used, top, row_height = 0, top + row_height + 2, 0
            child.place(x=used, y=top, width=needed, height=height)
            used += needed + 6
            row_height = max(row_height, height)
        height = top + row_height + 4
        if int(self.detail_filter_bar.cget('height')) != height:
            self.detail_filter_bar.configure(height=height)

    def _update_detail_headings(self) -> None:
        for key, title, _ in VIEW_COLUMNS["detail"]:
            arrow = (" ↓" if self.detail_descending else " ↑") if key == self.detail_sort else ""
            filtered = key in DETAIL_FILTER_LABELS and self._has_detail_filter(key)
            image = self.detail_filter_images[1] if filtered else ""
            condition = self.detail_conditions.get(key)
            if condition:
                if key == 'summary':
                    title += ' · ' + condition.values[0][:10]
                elif key == 'date':
                    title += f' · {len(condition.values)}个月'
                else:
                    title += ' · 已筛选'
            self.detail_view.heading(key, text=title + arrow, image=image)

    def open_account(self, _event: object = None) -> None:
        if self.summary_view.selection():
            self._account_click('accounts', self.summary_view.selection()[0], 'name')

    def toggle_detail_accounts(self, visible=None, *, persist=True):
        shown = str(self.detail_accounts) in self.detail_body.panes()
        visible = not shown if visible is None else visible
        if visible and not shown:
            self.detail_body.insert(0, self.detail_accounts, weight=0)
        elif not visible and shown:
            self.detail_body.forget(self.detail_accounts)
        self.detail_accounts_toggle.configure(text="隐藏科目树 ◂" if visible else "显示科目树 ▸")
        if persist and self.store:
            self.store.save_setting("detail_account_tree", "show" if visible else "hide")
        self.after_idle(self._resize_workspace)

    def _fit_detail_account_pane(self, event):
        if self.workbench.visible and len(self.detail_body.panes()) > 1:
            table_width = min(240, event.width * 3 // 5)
            maximum = event.width - table_width
            if self.detail_body.sashpos(0) > maximum:
                self.detail_body.sashpos(0, maximum)

    def _refresh_detail_accounts(self):
        if not self.store:
            self.detail_accounts.reset()
            return
        def read(store):
            return store.db.execute("SELECT key,code,name FROM accounts ORDER BY code,name").fetchall()
        if self.store.large_book():
            self._read_task("detail_accounts", read, self.detail_accounts.set_accounts)
        else:
            self.detail_accounts.set_accounts(read(self.store))

    def _choose_detail_account(self, account):
        self._clear_report_link()
        self.account = account["key"] if account else None
        self.include_descendants = bool(self.account and self.account.startswith("C:"))
        label = f'{account["code"]} {account["name"]}'.strip() if account else "全部科目"
        self.account_label.set(label + (" · 含子科目" if self.include_descendants else ""))
        self.detail_offset = 0
        self.refresh_details()

    def toggle_account(self, event):
        view = self.summary_view
        item = view.identify_row(event.y)
        if item and view.identify_column(event.x) == '#0' and view.get_children(item):
            view.selection_set(item)
            view.focus(item)
            view.item(item, open=not view.item(item, 'open'))
            self._expansion_labels()
            self._save_expansion()
            return 'break'

    def _after_expansion_change(self, _event: object = None) -> None:
        self.after_idle(self._expansion_labels)
        self.after_idle(self._save_expansion)

    def _save_expansion(self) -> None:
        """Persist which rows are open so refreshes and restarts keep the view."""
        if not self.store:
            return
        expanded = []
        def visit(parent: str = "") -> None:
            for item in self.summary_view.get_children(parent):
                if self.summary_view.item(item, "open"):
                    expanded.append(item)
                visit(item)
        visit()
        self.store.save_setting("expanded_accounts", json.dumps(expanded, ensure_ascii=False))
        self.store.save_setting("account_expansion_mode", "custom")

    def _expansion_labels(self):
        def visit(parent=''):
            for item in self.summary_view.get_children(parent):
                children = self.summary_view.get_children(item)
                self.summary_view.item(item, text=('− 折叠' if self.summary_view.item(item, 'open') else '+ 展开') if children else '')
                visit(item)
        visit()
        self.summary_view.dashed_grid.schedule()
        self.balance_tools.structure_changed()

    def set_expansion(self, expanded: bool) -> None:
        if not self.store:
            return
        def visit(parent: str = "") -> None:
            for item in self.summary_view.get_children(parent):
                self.summary_view.item(item, open=expanded)
                visit(item)
        visit()
        self._expansion_labels()
        self.store.save_setting("account_expansion_mode", "all" if expanded else "none")

    def remember_expansion(self) -> None:
        if not self.store:
            return
        self._save_expansion()
        self.status.set("已记住当前展开的科目；刷新或重启后仍保持。")

    def open_voucher(self, _event: object = None, entry_id: int | None = None, *, edit_attention: bool = False,
                     replace_window: tk.Toplevel | None = None, origin=None) -> None:
        mouse_event = _event is not None and getattr(_event, 'keysym', None) != 'Return'
        if mouse_event and getattr(_event, 'x', None) is not None:
            if self.detail_view.identify_region(_event.x, _event.y) not in ('tree', 'cell'):
                return
            if self.detail_view.identify_column(_event.x) == '#0':
                return 'break'
        if not self.store:
            return
        reuse = replace_window is not None and replace_window.winfo_exists()
        if reuse:
            if not replace_window.note_draft.flush():
                return
            origin = replace_window.queue_origin
            geometry = replace_window.geometry()
            edit_attention = replace_window.notes_open()
        selection = self.detail_view.selection()
        if entry_id is None:
            if not selection:
                return
            entry_id = int(selection[0])
        lines = self.store.voucher_lines(entry_id)
        if not lines:
            return
        if not reuse and self.store.setting("voucher_open_mode", "replace") != "multiple":
            for old in list(self.voucher_windows):
                if old.winfo_exists() and not getattr(old, "suspended", False) and not old.request_close():
                    return
        target = lines[0]
        caption = '当前明细'
        if origin and entry_id in origin[1]:
            caption, queue = origin
            pos = queue.index(entry_id)
            navigation = dict(previous_entry_id=queue[pos-1] if pos else None,
                              next_entry_id=queue[pos+1] if pos+1<len(queue) else None,
                              position=pos+1, total=len(queue))
        else:
            navigation = self.store.voucher_navigation(entry_id, **self._detail_query_filters())
        existing_mark = mark_for_entry(self.store, entry_id)
        if reuse:
            dialog = replace_window
            self.note_hub.unbind(dialog.note_editor)
            for child in dialog.winfo_children():
                child.destroy()
        else:
            dialog = tk.Toplevel(self)
            dialog.withdraw()
            self.voucher_windows.add(dialog)
            dialog.bind("<Destroy>", lambda event: self.voucher_windows.discard(dialog) if event.widget is dialog else None, add='+')
        dialog.queue_origin = origin
        dialog.navigate_voucher = lambda direction: None
        dialog.ledger_app = self
        dialog.voucher_key = voucher_key(target)
        dialog.voucher_entry_id = entry_id
        scope_title = ' · '.join(filter(None,(self.group_company,self.store.path.stem))) if self.group_company else ''
        dialog.title((scope_title+' · ' if scope_title else '')+f'记账凭证 · {target["fiscal_year"]}年{target["period"]}期 {target["voucher_type"]}{target["voucher_no"]}')
        dialog.minsize(620, 240)
        panel = self.workbench.statement
        voucher_top = ttk.Frame(dialog, padding=(10, 8))
        voucher_top.pack(fill="x")
        dates = "、".join(dict.fromkeys(line["entry_date"] for line in lines if line["entry_date"])) or "未注明"
        number = str(target["voucher_no"] or "")
        def header(label, value, hint, style):
            widget = ttk.Label(voucher_top, text=label, style=style, cursor='hand2', takefocus=True)
            widget.pack(side='left', padx=(0, 14))
            restore_job = None

            def copy(event=None):
                nonlocal restore_job
                if not value:
                    return 'break'
                dialog.clipboard_clear()
                dialog.clipboard_append(value)
                if restore_job:
                    self.after_cancel(restore_job)
                widget.configure(text='已复制')
                restore_job = self.after(700, lambda: widget.configure(text=label) if widget.winfo_exists() else None)
                return 'break'

            for sequence in ('<Button-1>', '<Return>', '<<Copy>>', '<Control-c>', '<Command-c>'):
                widget.bind(sequence, copy)
            self.navigation_tooltip.attach(widget, '点击复制' + hint)
            return copy

        copy_number = header(f'{target["voucher_type"]}{number}' or '凭证', number, '凭证号', 'Title.TLabel')
        copy_date = header(f'凭证日期：{dates}', dates, '日期', 'TLabel')
        more = ttk.Menubutton(voucher_top, text="更多", width=0)
        more.pack(side="right")
        display_menu = tk.Menu(more, tearoff=False)
        display_menu.add_command(label="选择显示列…", command=lambda: self._open_columns(dialog, "voucher"))
        display_menu.add_command(label="还原默认格式", command=self.reset_voucher_format)
        more.configure(menu=display_menu)
        display_menu.add_separator()
        display_menu.add_command(label="复制凭证号", command=copy_number)
        display_menu.add_command(label="复制日期", command=copy_date)
        locations = source_locations(lines)
        def show_sources():
            window = tk.Toplevel(dialog)
            window.title("凭证来源")
            output = tk.Text(window, wrap="char", width=66, height=min(14, len(locations) * 2 + 2))
            output.insert("1.0", "\n".join(locations))
            output.configure(state="disabled")
            output.pack(fill="both", expand=True)
            def copy_sources():
                window.clipboard_clear()
                window.clipboard_append("\n".join(locations))
            ttk.Button(window, text="复制完整出处", command=copy_sources).pack(anchor="e")
            window.bind("<Escape>", lambda _: window.destroy())
        display_menu.add_command(label="查看凭证来源…", command=show_sources)
        if navigation:
            sequence = ttk.Frame(voucher_top)
            sequence.pack(side='right', padx=6)
            position = ttk.Label(sequence, text=f'{navigation["position"]}/{navigation["total"]}', style='Hint.TLabel')
            position.pack(side='left', padx=5)
            self.navigation_tooltip.attach(position, caption)
            ttk.Button(sequence, text='‹ 上一张', width=0, style='Ghost.TButton',
                       command=lambda: self.open_voucher(None, entry_id=navigation['previous_entry_id'], replace_window=dialog),
                       state='normal' if navigation['previous_entry_id'] is not None else 'disabled').pack(side='left')
            ttk.Button(sequence, text='下一张 ›', width=0, style='Ghost.TButton',
                       command=lambda: self.open_voucher(None, entry_id=navigation['next_entry_id'], replace_window=dialog),
                       state='normal' if navigation['next_entry_id'] is not None else 'disabled').pack(side='left', padx=(5, 0))
            def move(direction):
                dest = navigation['previous_entry_id' if direction == 'prev' else 'next_entry_id']
                if dest is not None:
                    self.open_voucher(entry_id=dest, replace_window=dialog)
            dialog.navigate_voucher = move
        view = tree(dialog, VIEW_COLUMNS["voucher"])
        view.configure(style='Compact.Treeview')
        dialog.voucher_view = view
        self.shortcuts.attach(dialog)
        dialog.cell_tools = TableTools(view, set(), copy_only=True, show_stats=False)
        view.cell_tooltip = CellTooltip(view)
        self.voucher_actions.attach(view, lambda _row: voucher_key(target))
        def copy_brief():
            dialog.clipboard_clear()
            dialog.clipboard_append("\n".join(
                f"{r['entry_date']} {r['voucher_type']}{r['voucher_no']} {r['name']}  "
                f"借 {amount(r['debit_cents']) or '0.00'}  贷 {amount(r['credit_cents']) or '0.00'}  {r['summary']}  "
                f"{r['filename']}/{r['sheet']} 第 {r['row_no']} 行" for r in lines))

        display_menu.add_command(label="复制凭证摘要和出处", command=copy_brief)
        display_menu.add_separator()
        display_menu.add_command(label="加入问题…", command=lambda: self.workbench.choose_issue((dialog.voucher_key,)))
        view.configure(height=min(8, max(2, len(lines))))
        self._register_column_view("voucher", view)
        voucher_widths = self.store.voucher_widths()
        for key, width in voucher_widths.items():
            if key in view["columns"]:
                view.column(key, width=width)
        if panel.visible is True:
            for key in ('debit', 'credit'):
                widest = max(self.controller.font_body.measure(amount(line[key + '_cents'])) for line in lines)
                minimum = max(90, widest + 16)
                view.column(key, minwidth=minimum, width=max(minimum, view.column(key, 'width')))
            for key, width in (('summary', 155), ('name', 112), ('code', 82)):
                if key not in voucher_widths:
                    view.column(key, width=width)
        view.bind("<ButtonRelease-1>", lambda _e, widget=view: self._save_voucher_widths(widget), add="+")
        for line in lines:
            side_tag = "debit_row" if line["debit_cents"] and not line["credit_cents"] else "credit_row" if line["credit_cents"] and not line["debit_cents"] else ""
            tags = tuple(filter(None, ('marked' if existing_mark else '', side_tag)))
            view.insert("", "end", values=(line["code"], line["name"], line["summary"], line["auxiliary"], line["currency"], line["original_amount"], amount(line["debit_cents"]), amount(line["credit_cents"]), f'{line["filename"]}/{line["sheet"]}:{line["row_no"]}', line["counterparty"]), tags=tags)
        def follow_line(_event=None):
            selected = view.selection()
            row = lines[view.index(selected[0])] if selected and view.get_children() else target
            panel.follow([row['account_key'], *(line['account_key'] for line in lines if line['id'] != row['id'])], dialog)
        view.bind('<<TreeviewSelect>>', follow_line, add='+')
        dialog.bind('<FocusIn>', lambda event: follow_line() if panel.active is not dialog else None)
        dialog.follow_statement = follow_line
        selected_index = next((i for i, r in enumerate(lines) if r['id']==entry_id), 0)
        if view.get_children():
            selected_row = view.get_children()[selected_index]
            view.selection_set(selected_row)
            view.see(selected_row)
        follow_line()
        debit = sum(line["debit_cents"] for line in lines)
        credit = sum(line["credit_cents"] for line in lines)
        totals = ttk.Frame(dialog, padding=(12, 7))
        totals.pack(fill='x')
        ttk.Label(totals, text=f"借方 {amount(debit) or '0.00'}    贷方 {amount(credit) or '0.00'}",
                  font=getattr(self, 'font_mono', None)).pack(side='left')
        difference = debit - credit
        if difference:
            ttk.Label(totals, text=f'不平衡 · 差额 {amount(difference)}', foreground=theme.DANGER).pack(side='left', padx=10)
        note_area = ttk.Frame(dialog, padding=(12, 5, 12, 10))
        status_text = tk.StringVar()
        attention_button = ttk.Button(totals, textvariable=status_text, width=0, style='Ghost.TButton',
                                      command=lambda: toggle_attention())
        attention_button.pack(side='right')
        self.navigation_tooltip.attach(attention_button, lambda: '取消关注' if status_text.get() != '关注' else '关注凭证')
        def update_status(mark):
            changed = mark and mark_status(lines, mark) == '内容变化'
            status_text.set('内容有变 · 待复核' if changed else '已关注' if mark else '关注')
        update_status(existing_mark)
        editor = tk.Text(note_area, height=4, wrap="word", undo=True, background=theme.SURFACE, relief="solid", borderwidth=1,
                         highlightthickness=1, highlightcolor=theme.ACCENT, highlightbackground=theme.BORDER_STRONG)
        editor.pack(fill="x")
        actions = ttk.Frame(note_area)
        actions.pack(fill="x", pady=(7, 0))
        feedback = tk.StringVar()
        ttk.Label(actions, textvariable=feedback, style="Hint.TLabel").pack(side="left")
        def note_saved():
            current = mark_for_entry(self.store, entry_id)
            update_status(current)
            for item in view.get_children():
                tags = tuple(tag for tag in view.item(item, 'tags') if tag != 'marked')
                view.item(item, tags=(('marked',) + tags) if current else tags)
            self.update_mark_indicators(voucher_key(target))

        note_draft = self.note_hub.bind(dialog, editor, voucher_key(target), feedback, on_saved=note_saved)
        dialog.note_draft = note_draft

        def request_close() -> bool:
            if not note_draft.flush():
                editor.focus_set()
                return False
            dialog.destroy()
            if panel.active is dialog:
                other = next((w for w in self.voucher_windows if w.winfo_exists() and not getattr(w, 'suspended', False)), None)
                if other:
                    other.follow_statement()
                else:
                    panel.follow([])
                    self._follow_detail()
            return True

        dialog.request_close = request_close
        dialog.note_editor = editor
        dialog.protocol("WM_DELETE_WINDOW", request_close)
        def toggle_attention():
            was_marked = bool(mark_for_entry(self.store, entry_id))
            if not self.note_hub.flush():
                editor.focus_set()
                return
            current = mark_for_entry(self.store, entry_id)
            if not was_marked and current:
                return  # The pending note has already added this voucher.
            try:
                if current:
                    remove_mark(self.store, dialog.voucher_key)
                else:
                    issue_store.write_note(self.store, dialog.voucher_key, None, '')
                self.note_hub.broadcast(dialog.voucher_key)
                self.refresh_marks(select_key=None if current else dialog.voucher_key)
            except Exception as exc:
                messagebox.showerror("关注操作失败", str(exc), parent=dialog)

        display_menu.add_separator()
        display_menu.add_command(label="重读已保存备注…", command=lambda: self.note_hub.reload(editor))
        def note_caption():
            return '查看备注' if editor.get('1.0', 'end-1c').strip() else '备注'
        dialog.notes_open = lambda: bool(note_area.winfo_manager())
        note_height = 0
        def toggle_notes(initial=False) -> None:
            nonlocal note_height
            width, height = (760, compact_height) if initial else (dialog.winfo_width(), dialog.winfo_height())
            if note_area.winfo_manager():
                if not note_draft.flush():
                    editor.focus_set()
                    return
                note_area.pack_forget()
                dialog.minsize(620, 240)
                dialog.geometry(f"{width}x{max(compact_height, height - note_height)}")
                toggle.configure(text=note_caption())
                view.focus_set()
            else:
                note_area.pack(fill="x")
                dialog.update_idletasks()
                note_height = note_area.winfo_reqheight()
                dialog.minsize(620, 240 + note_height)
                dialog.geometry(f"{width}x{min(dialog.winfo_screenheight() - 100, height + note_height)}")
                toggle.configure(text="收起备注")
                editor.focus_set()
        toggle = ttk.Button(totals, text=note_caption(), width=0, style='Ghost.TButton', command=toggle_notes)
        toggle.pack(side="right", padx=5)
        dialog.bind("<Escape>", lambda _event: request_close())
        dialog.update_idletasks()
        compact_height = min(440, max(240, dialog.winfo_reqheight()))
        if edit_attention:
            toggle_notes(initial=True)
        initial_height = min(dialog.winfo_screenheight() - 100, compact_height + note_height) if edit_attention else compact_height
        if reuse:
            dialog.geometry(geometry)
        else:
            if panel.visible is True:
                center_over_ledger(dialog, self.main_area, initial_height)
            else:
                center_window(dialog, self, 790, initial_height)
            dialog.deiconify()
        if edit_attention:
            editor.focus_set()
        else:
            view.focus_set()

    def _save_voucher_widths(self, view: ttk.Treeview) -> None:
        if self.store and view.winfo_exists():
            self.store.save_voucher_widths({key: int(view.column(key, "width")) for key, _, _ in VIEW_COLUMNS["voucher"]})

    def reset_voucher_format(self) -> None:
        if not self.store:
            return
        self.store.save_display_columns("voucher", DEFAULT_COLUMNS["voucher"])
        self.store.reset_voucher_widths()
        self.column_views["voucher"] = [view for view in self.column_views["voucher"] if view.winfo_exists()]
        for view in self.column_views["voucher"]:
            view.configure(displaycolumns=DEFAULT_COLUMNS["voucher"])
            for key, _, width in VIEW_COLUMNS["voucher"]:
                view.column(key, width=width)


class Application(tk.Tk):
    @property
    def book_folder(self) -> Path:
        saved = self.preferences.get('book_folder')
        return Path(saved).expanduser() if isinstance(saved, str) and saved else Path.home() / 'Documents' / 'DudLedger' / '账套'

    def __init__(self):
        super().__init__()
        self._configure_theme()
        icon_path = Path(__file__).with_name('resources') / 'icon-beta.png'
        if icon_path.exists():
            self.app_icon = tk.PhotoImage(master=self, file=str(icon_path)).subsample(4, 4)
            self.iconphoto(True, self.app_icon)
        self.preferences_path = Path.home() / ".dudledger" / "preferences.json"
        default_size = abs(tkfont.nametofont("TkDefaultFont").cget("size"))
        try:
            self.preferences = json.loads(self.preferences_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            self.preferences = {}
        if not isinstance(self.preferences, dict):
            self.preferences = {}
        for obsolete in ("bailian_endpoint", "bailian_free_confirmed", "review_preferred_provider"):
            self.preferences.pop(obsolete, None)
        saved_size = self.preferences.get("font_size", default_size)
        if type(saved_size) is not int or not 9 <= saved_size <= 20:
            saved_size = default_size
        self.scroll_mode = self.preferences.get("scroll_mode", "system")
        if self.scroll_mode not in ("system", "gentle", "quick"):
            self.scroll_mode = "system"
        self.show_grid = self.preferences.get("show_grid", True) is not False
        self.ai_provider = "deepseek"
        self.preferences.update(import_strategy="deepseek", ai_provider="deepseek")
        self.font_size = default_size
        self.set_font_size(saved_size, persist=False)
        self.withdraw()
        self.windows: set[App] = set()
        self.book_windows: dict[Path, App] = {}
        self.new_window()

    def offer_ai_setup(self):
        if not self.preferences.get('onboarding_seen') and self.windows:
            return self.show_usage_tour(next(iter(self.windows)))

    def show_usage_tour(self, window):
        from .usage_tour import UsageTour
        existing = getattr(self, '_usage_tour', None)
        if existing is not None and not existing.closed:
            existing.lift()
            return existing
        self._usage_tour = UsageTour(window)
        return self._usage_tour

    def import_book_folder(self, source: Path) -> Path:
        return self.book_folder if self.preferences.get('book_location_mode') == 'fixed' else source.expanduser().resolve().parent

    def _configure_theme(self) -> None:
        configure_theme(self)

    def set_font_size(self, size: int, persist: bool = True) -> None:
        if type(size) is not int or not 9 <= size <= 20:
            raise ValueError("字体大小须在 9—20 之间")
        for name in ("TkDefaultFont", "TkTextFont", "TkFixedFont", "TkHeadingFont", "TkMenuFont", "TkCaptionFont"):
            try:
                tkfont.nametofont(name).configure(size=size)
            except tk.TclError:
                pass
        theme.configure_derived_fonts(self, size)
        theme.configure_treeview_metrics(self)
        self.font_size = size
        for window in getattr(self, "windows", ()):
            window._fit_date_column()
            window.workbench.statement.schedule()
            window._resize_workspace()
            pending = [window]
            while pending:
                widget = pending.pop()
                pending.extend(widget.winfo_children())
                grid = getattr(widget, "dashed_grid", None)
                if grid is not None:
                    grid.schedule()
                if isinstance(widget, RoundedButton):
                    widget.remeasure()
        if persist:
            self._save_preferences()

    def set_scroll_mode(self, mode: str) -> None:
        if mode not in ("system", "gentle", "quick"):
            raise ValueError("未知滚动速度")
        self.scroll_mode = mode
        self._save_preferences()

    def set_ai_provider(self, provider: str) -> None:
        if provider not in PROVIDER_LABELS:
            raise ValueError("未知的 AI 建议模型")
        self.preferences["ai_provider"] = provider
        self.preferences["import_strategy"] = provider
        self.ai_provider = provider
        self._save_preferences()

    def set_grid_lines(self, enabled: bool) -> None:
        self.show_grid = bool(enabled)
        for window in self.windows:
            pending = [window]
            while pending:
                widget = pending.pop()
                pending.extend(widget.winfo_children())
                grid = getattr(widget, "dashed_grid", None)
                if grid is not None:
                    grid.set_enabled(self.show_grid)
        self._save_preferences()

    def _save_preferences(self) -> None:
        self.preferences.update(font_size=self.font_size, scroll_mode=self.scroll_mode, show_grid=self.show_grid)
        self.preferences_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.preferences_path.parent, prefix=".preferences.", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(self.preferences, handle)
            os.replace(temporary, self.preferences_path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def new_window(self) -> App:
        window = App(self)
        offset = 80 + 40 * (len(self.windows) % 6)
        window.geometry(f"+{offset}+{offset}")
        self.windows.add(window)
        return window

    def open_book(self, path: Path, current: App) -> None:
        canonical = path.resolve()
        existing = self.book_windows.get(canonical)
        if existing and existing.winfo_exists():
            existing.lift()
            existing.focus_force()
            return
        target = current if current.store is None else self.new_window()
        target._use_book(path)
        if target.store:
            self.book_windows[canonical] = target
        elif target is not current:
            target._close()


def main() -> None:
    application = Application()
    application.mainloop()


if __name__ == "__main__":
    main()
