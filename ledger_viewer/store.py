"""SQLite persistence and read-only ledger queries."""

from __future__ import annotations

import json
import sqlite3
from uuid import uuid4
from pathlib import Path

from .ledger_integrity import KEY_SQL, regroup
from .detail_filters import EntryCondition, TEXT_COLUMNS, VALID_DATE_SQL, compare_original_amount, condition_clause
from .importer import (
    DISPOSITION_IMPORT,
    DISPOSITION_PENDING,
    EXCLUSION_LABELS,
    REPORT_KINDS,
    ImportSpec,
    classify_rows,
    file_hash,
    format_money,
    formula_cells,
    header_for_row,
    header_signature,
    text_value,
)


SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, filename TEXT NOT NULL,
 original_path TEXT NOT NULL, sheet TEXT NOT NULL, sha256 TEXT NOT NULL,
 mapping_json TEXT NOT NULL, imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 row_count INTEGER NOT NULL DEFAULT 0,
 UNIQUE(sha256, sheet, kind)
);
CREATE TABLE IF NOT EXISTS voucher_decisions (stamp TEXT PRIMARY KEY, decision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS voucher_feedback (
 voucher_key TEXT NOT NULL, evidence TEXT NOT NULL, decision TEXT NOT NULL,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(voucher_key,evidence)
);
CREATE TABLE IF NOT EXISTS archived_notes (
 voucher_key TEXT PRIMARY KEY, note TEXT NOT NULL, signature TEXT NOT NULL, archived_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS accounts (
 key TEXT PRIMARY KEY, code TEXT NOT NULL, name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
 id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
 row_no INTEGER NOT NULL, entry_date TEXT NOT NULL, fiscal_year TEXT NOT NULL DEFAULT '',
 period TEXT NOT NULL DEFAULT '', voucher_no TEXT NOT NULL,
 voucher_type TEXT NOT NULL, account_key TEXT NOT NULL REFERENCES accounts(key),
 summary TEXT NOT NULL, counterparty TEXT NOT NULL, auxiliary TEXT NOT NULL,
 currency TEXT NOT NULL DEFAULT '', original_amount TEXT NOT NULL DEFAULT '',
 maker TEXT NOT NULL DEFAULT '',
 debit_cents INTEGER NOT NULL, credit_cents INTEGER NOT NULL, raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS party_balances (
 source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE, row_no INTEGER NOT NULL,
 stamp TEXT NOT NULL, currency TEXT NOT NULL, account TEXT NOT NULL, party TEXT NOT NULL,
 direction TEXT NOT NULL, cents INTEGER NOT NULL, raw_json TEXT NOT NULL,
 PRIMARY KEY(source_id, row_no), UNIQUE(stamp,currency,account,party)
);
CREATE TABLE IF NOT EXISTS balances (
 id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
 row_no INTEGER NOT NULL, account_key TEXT NOT NULL REFERENCES accounts(key),
 opening_debit_cents INTEGER NOT NULL, opening_credit_cents INTEGER NOT NULL,
 period_debit_cents INTEGER NOT NULL, period_credit_cents INTEGER NOT NULL,
 year_debit_cents INTEGER NOT NULL DEFAULT 0, year_credit_cents INTEGER NOT NULL DEFAULT 0,
 closing_debit_cents INTEGER NOT NULL, closing_credit_cents INTEGER NOT NULL,
 raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS report_rows (
 id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
 row_no INTEGER NOT NULL, left_item TEXT NOT NULL,
 left_amount_1_cents INTEGER, left_amount_2_cents INTEGER, left_amount_3_cents INTEGER,
 right_item TEXT NOT NULL, right_amount_1_cents INTEGER, right_amount_2_cents INTEGER, right_amount_3_cents INTEGER,
 raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS voucher_marks (
 voucher_key TEXT PRIMARY KEY, note TEXT NOT NULL DEFAULT '',
 signature TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TRIGGER IF NOT EXISTS restore_archived_note AFTER INSERT ON voucher_marks
WHEN EXISTS(SELECT 1 FROM archived_notes WHERE voucher_key=NEW.voucher_key)
BEGIN
  UPDATE voucher_marks SET note=(SELECT note FROM archived_notes WHERE voucher_key=NEW.voucher_key),
    signature=(SELECT signature FROM archived_notes WHERE voucher_key=NEW.voucher_key)
    WHERE voucher_key=NEW.voucher_key AND NEW.note='';
  DELETE FROM archived_notes WHERE voucher_key=NEW.voucher_key AND NEW.note='';
END;
CREATE TABLE IF NOT EXISTS related_parties (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
 aliases_json TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '',
 roles_json TEXT NOT NULL DEFAULT '[]', relation TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS import_templates (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, sheet_label TEXT NOT NULL DEFAULT '',
 header_signature TEXT NOT NULL, mapping_json TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 used_count INTEGER NOT NULL DEFAULT 0, last_used_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(kind, header_signature)
);
CREATE TABLE IF NOT EXISTS import_prechecks (
 id INTEGER PRIMARY KEY, source_id INTEGER UNIQUE REFERENCES sources(id) ON DELETE CASCADE,
 filename TEXT NOT NULL, sheet TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT NOT NULL,
 header_row INTEGER NOT NULL, mapping_json TEXT NOT NULL, verdict TEXT NOT NULL,
 stats_json TEXT NOT NULL, issues_json TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_entries_account ON entries(account_key, entry_date, id);
CREATE INDEX IF NOT EXISTS ix_entries_date ON entries(entry_date,id);
CREATE INDEX IF NOT EXISTS ix_entries_voucher ON entries(entry_date, voucher_type, voucher_no);
CREATE INDEX IF NOT EXISTS ix_entries_search ON entries(counterparty, auxiliary);
CREATE INDEX IF NOT EXISTS ix_balances_account ON balances(account_key);
CREATE INDEX IF NOT EXISTS ix_report_rows_source ON report_rows(source_id,row_no);
"""


def account_key(code: str, name: str) -> str:
    return "C:" + code if code else "N:" + name


ENTRY_SORT_COLUMNS = {
    **{key: (expression,) for key, expression in TEXT_COLUMNS.items()},
    "date": ("e.entry_date",),
    "year": ("CAST(e.fiscal_year AS INTEGER)", "e.fiscal_year"),
    "period": ("CAST(e.fiscal_year AS INTEGER)", "CAST(e.period AS INTEGER)"),
    "voucher": ("CAST(e.voucher_no AS INTEGER)", "e.voucher_no", "e.voucher_type"),
    "debit": ("e.debit_cents",), "credit": ("e.credit_cents",),
    "original": ("e.original_amount COLLATE ledger_decimal",),
}


def search_clause(text):
    fields = ("a.code", TEXT_COLUMNS["name"], "e.summary", TEXT_COLUMNS["voucher"],
              "e.counterparty", "e.auxiliary", "e.maker", "e.entry_date")
    return "(" + " OR ".join(f"instr(lower({field}),lower(?))>0" for field in fields) + ")", [text]*len(fields)


def match_origin(search, by_voucher):
    """Tag context-only rows with the exact same predicate as the filter."""
    if not (by_voucher and search):
        return "", []
    predicate, parameters = search_clause(search)
    return f",CASE WHEN {predicate} THEN '本行命中' ELSE '同张凭证其他行命中' END AS match_origin", parameters


class LedgerStore:
    def __init__(self, path: Path, *, existing_only=False):
        self.path = Path(path)
        if not existing_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        existing = self.path.exists() and self.path.stat().st_size > 0
        if existing_only and not existing:
            raise ValueError('目标账套已失效，请重新定位')
        self.db = (sqlite3.connect(self.path.resolve().as_uri() + '?mode=rw', uri=True, timeout=0.1)
                   if existing_only else sqlite3.connect(self.path, timeout=0.1))
        self.db.row_factory = sqlite3.Row
        try:
            if existing and not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger_meta'").fetchone():
                raise ValueError("这不是本软件创建的账套文件")
            self.db.execute("PRAGMA journal_mode=WAL")
            from .jev_review import SCHEMA as REVIEW_SCHEMA
            from .issue_store import SCHEMA as ISSUE_SCHEMA
            self.db.executescript(SCHEMA + REVIEW_SCHEMA + ISSUE_SCHEMA)
            self.db.execute("INSERT OR IGNORE INTO ledger_meta(key,value) VALUES('format','legal-ledger-viewer-v6')")
            version = self.db.execute("SELECT value FROM ledger_meta WHERE key='format'").fetchone()[0]
            if version not in ("legal-ledger-viewer-v1", "legal-ledger-viewer-v2", "legal-ledger-viewer-v3", "legal-ledger-viewer-v4", "legal-ledger-viewer-v5", "legal-ledger-viewer-v6", "legal-ledger-viewer-v7"):
                raise ValueError("账套格式版本不兼容")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(entries)")}
            for name in ("fiscal_year", "period", "currency", "original_amount", "maker"):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE entries ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            if 'voucher_part' not in columns:
                if existing and self.db.execute('SELECT 1 FROM entries LIMIT 1').fetchone():
                    self.db.execute("INSERT OR REPLACE INTO ledger_meta VALUES('setting:legacy_index','1')")
                self.db.execute("ALTER TABLE entries ADD COLUMN entry_name TEXT NOT NULL DEFAULT ''")
                self.db.execute("ALTER TABLE entries ADD COLUMN voucher_part TEXT NOT NULL DEFAULT ''")
                self.db.execute("ALTER TABLE entries ADD COLUMN voucher_pending INTEGER NOT NULL DEFAULT 0")
            # 尽调主体名单升级：身份与关系列（v7 及更早账套就地补列）。
            party_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(related_parties)")}
            if "roles_json" not in party_columns:
                self.db.execute("ALTER TABLE related_parties ADD COLUMN roles_json TEXT NOT NULL DEFAULT '[]'")
            if "relation" not in party_columns:
                self.db.execute("ALTER TABLE related_parties ADD COLUMN relation TEXT NOT NULL DEFAULT ''")
            if 'materials' not in {r[1] for r in self.db.execute('PRAGMA table_info(dd_issues)')}:
                self.db.execute("ALTER TABLE dd_issues ADD COLUMN materials TEXT NOT NULL DEFAULT ''")
            review_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(jev_reviews)")}
            if "feedback" not in review_columns:
                self.db.execute("ALTER TABLE jev_reviews ADD COLUMN feedback TEXT NOT NULL DEFAULT ''")
            result_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(jev_results)")}
            if "features_json" not in result_columns:
                self.db.execute("ALTER TABLE jev_results ADD COLUMN features_json TEXT")
            if version == "legal-ledger-viewer-v1":
                self.db.execute("UPDATE entries SET fiscal_year=substr(entry_date,1,4), period=CAST(CAST(substr(entry_date,6,2) AS INTEGER) AS TEXT) WHERE entry_date GLOB '????-??-??'")
            for table, additions in (("balances", ("year_debit_cents", "year_credit_cents")), ("report_rows", ("left_amount_3_cents", "right_amount_3_cents"))):
                present = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
                for name in additions:
                    if name not in present:
                        default = " NOT NULL DEFAULT 0" if table == "balances" else ""
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} INTEGER{default}")
            if version != "legal-ledger-viewer-v7":
                self.db.execute("UPDATE ledger_meta SET value='legal-ledger-viewer-v7' WHERE key='format'")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_entries_voucher_period ON entries(fiscal_year,period,voucher_type,voucher_no)")
            if not self.setting('book_uid'):
                self.db.execute("INSERT OR IGNORE INTO ledger_meta VALUES('setting:book_uid',?)", (uuid4().hex,))
            self.db.commit()
        except Exception:
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    @classmethod
    def connect_existing(cls, path: Path, *, readonly=True, cancelled=None):
        """Open an initialized book in this thread without running migrations."""
        store = cls.__new__(cls)
        store.path = Path(path)
        store.cancelled = cancelled
        store._readonly = readonly
        mode = "ro" if readonly else "rw"
        store.db = sqlite3.connect(store.path.resolve().as_uri() + f"?mode={mode}", uri=True, timeout=5)
        store.db.row_factory = sqlite3.Row
        store.db.execute("PRAGMA foreign_keys=ON")
        if readonly and not any(r[1] == 'voucher_part' for r in store.db.execute('PRAGMA table_info(entries)')):
            # Old books remain readable by the external CLI without migration.
            store.db.execute("CREATE TEMP VIEW entries AS SELECT *,'' AS entry_name,'' AS voucher_part,0 AS voucher_pending FROM main.entries")
        if cancelled is not None:
            store.db.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
        return store

    def data_token(self):
        return self.db.total_changes, self.db.execute("PRAGMA data_version").fetchone()[0]

    def query_token(self):
        # Per-connection hooks avoid rebuilding the navigation index after saving notes/widths.
        if not hasattr(self, "_query_generation"):
            self._query_generation = 0

            def changed():
                self._query_generation += 1

            self.db.create_function("ledger_query_changed", 0, changed)
            if self.db.execute("PRAGMA query_only").fetchone()[0] == 0 and not getattr(self, "_readonly", False):
                for table in ("entries", "accounts", "sources"):
                    for op in ("insert", "update", "delete"):
                        self.db.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS watch_{table}_{op} AFTER {op} ON main.{table} "
                                        "BEGIN SELECT ledger_query_changed(); END")
        return self._query_generation, self.db.execute("PRAGMA data_version").fetchone()[0]

    def large_book(self) -> bool:
        # A bounded primary-key scan also handles sparse ids and external imports.
        return any(self.db.execute(f"SELECT 1 FROM {table} LIMIT 1 OFFSET 5000").fetchone() is not None
                   for table in ("entries", "balances", "report_rows"))

    def display_columns(self, view: str) -> list[str] | None:
        row = self.db.execute("SELECT value FROM ledger_meta WHERE key=?", (f"display_columns:{view}",)).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, list) and all(isinstance(key, str) for key in value) else None

    def save_display_columns(self, view: str, columns: list[str]) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO ledger_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"display_columns:{view}", json.dumps(columns, ensure_ascii=False)),
            )

    def setting(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM ledger_meta WHERE key=?", (f"setting:{key}",)).fetchone()
        return row[0] if row else default

    def save_setting(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO ledger_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"setting:{key}", value),
            )

    def voucher_widths(self) -> dict[str, int]:
        try:
            value = json.loads(self.setting("voucher_widths", "{}"))
        except (TypeError, ValueError):
            return {}
        if not isinstance(value, dict):
            return {}
        return {key: width for key, width in value.items() if isinstance(key, str) and type(width) is int and 65 <= width <= 2000}

    def save_voucher_widths(self, widths: dict[str, int]) -> None:
        self.save_setting("voucher_widths", json.dumps(widths, ensure_ascii=False))

    def reset_voucher_widths(self) -> None:
        with self.db:
            self.db.execute("DELETE FROM ledger_meta WHERE key='setting:voucher_widths'")

    def related_parties(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM related_parties ORDER BY name,id").fetchall()

    def save_related_party(self, name: str, aliases: list[str], note: str = "", party_id: int | None = None,
                           roles: list[str] | None = None, relation: str = "") -> int:
        from .related_parties import normalized_name, parse_roles

        name = name.strip()
        relation = (relation or "").strip()
        roles = parse_roles(roles or [])
        aliases = list(dict.fromkeys(alias.strip() for alias in aliases if alias.strip() and alias.strip() != name))
        if not name:
            raise ValueError("尽调主体名称不能为空")
        if len(name) > 200 or any(len(alias) > 200 for alias in aliases) or len(relation) > 200:
            raise ValueError("名称、别名或关系不能超过 200 字")
        requested = {normalized_name(item) for item in (name, *aliases)}
        if len(requested) != 1 + len(aliases):
            raise ValueError("名称和别名不能重复")
        for existing in self.related_parties():
            if existing["id"] == party_id:
                continue
            previous = [existing["name"], *json.loads(existing["aliases_json"])]
            if requested & {normalized_name(item) for item in previous}:
                raise ValueError(f'名称或别名与“{existing["name"]}”重复')
        with self.db:
            if party_id is None:
                cursor = self.db.execute("INSERT INTO related_parties(name,aliases_json,note,roles_json,relation) VALUES(?,?,?,?,?)",
                    (name, json.dumps(aliases, ensure_ascii=False), note, json.dumps(roles, ensure_ascii=False), relation))
                return cursor.lastrowid
            cursor = self.db.execute("UPDATE related_parties SET name=?,aliases_json=?,note=?,roles_json=?,relation=? WHERE id=?",
                (name, json.dumps(aliases, ensure_ascii=False), note, json.dumps(roles, ensure_ascii=False), relation, party_id))
            if not cursor.rowcount:
                raise ValueError("所选尽调主体已不存在")
        return party_id

    def delete_related_party(self, party_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM related_parties WHERE id=?", (party_id,))

    def import_sheet(self, spec: ImportSpec, replace: bool = False, exclusion_reasons: dict[int, str] | None = None, *, cancelled=None, progress=None, expected_fingerprint=None) -> int:
        """按工作表事务写入；预检未通过（关键解析错误）时抛错回滚，保持旧数据不变。

        exclusion_reasons：自动分诊排除的行号 → 理由，随预检记录留痕（导入后可查）。
        """
        spec.validate()
        digest = file_hash(spec.path, cancelled=cancelled)
        if expected_fingerprint is not None and digest != expected_fingerprint:
            raise ValueError("预检之后原文件发生变化，请重新预检后再导入")
        headers = header_for_row(spec.path, spec.sheet, spec.header_row, spec.kind)
        formulas = formula_cells(spec.path, spec.sheet, cancelled=cancelled) if spec.path.suffix.lower() in (".xlsx", ".xlsm") else {}
        excluded: dict[str, int] = {}
        issues: list[dict] = []
        exclusion_reasons = exclusion_reasons or {}
        debit_total = credit_total = 0
        with self.db:
            conflicts = self.db.execute("SELECT id FROM sources WHERE (sha256=? OR original_path=?) AND sheet=? AND kind=?", (digest, str(spec.path.resolve()), spec.sheet, spec.kind)).fetchall()
            if conflicts and not replace:
                raise sqlite3.IntegrityError("该来源工作表已有导入记录")
            if replace:
                for old in conflicts:
                    self.db.execute("UPDATE jev_results SET stale=1 WHERE json_extract(local_json, '$.source_id')=?", (old["id"],))
                    self.db.execute("DELETE FROM entries WHERE source_id=?", (old["id"],))
                    self.db.execute("DELETE FROM balances WHERE source_id=?", (old["id"],))
                    self.db.execute("DELETE FROM report_rows WHERE source_id=?", (old["id"],))
                    self.db.execute("DELETE FROM sources WHERE id=?", (old["id"],))
            cur = self.db.execute(
                "INSERT INTO sources(kind,filename,original_path,sheet,sha256,mapping_json) VALUES(?,?,?,?,?,?)",
                (spec.kind, spec.path.name, str(spec.path.resolve()), spec.sheet, digest, json.dumps({"header_row": spec.header_row, "calendar_year": spec.calendar_year, "mapping": spec.mapping, "headers": [text_value(value) for value in headers]}, ensure_ascii=False)),
            )
            source_id = cur.lastrowid
            count = 0
            for decision in classify_rows(spec, formulas, cancelled=cancelled):
                if progress and decision.row_no % 1000 == 0:
                    progress(decision.row_no)
                if decision.disposition == DISPOSITION_PENDING:
                    raise ValueError(f"第 {decision.row_no} 行：{decision.reason}（未解决的关键解析错误，预检后再导入）")
                if decision.disposition != DISPOSITION_IMPORT:
                    label = EXCLUSION_LABELS.get(decision.disposition, decision.disposition)
                    excluded[label] = excluded.get(label, 0) + 1
                    if decision.row_no in exclusion_reasons:
                        issues.append({"severity": "info", "row_no": decision.row_no,
                                       "reason": f"自动排除：{exclusion_reasons[decision.row_no]}"})
                    continue
                row_no, data = decision.row_no, decision.data
                for warning in decision.warnings:
                    issues.append({"severity": "warning", "row_no": row_no, "reason": warning})
                if spec.kind in REPORT_KINDS:
                    self.db.execute(
                        "INSERT INTO report_rows(source_id,row_no,left_item,left_amount_1_cents,left_amount_2_cents,left_amount_3_cents,right_item,right_amount_1_cents,right_amount_2_cents,right_amount_3_cents,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (source_id, row_no, *(data[field] for field in ("left_item", "left_amount_1_cents", "left_amount_2_cents", "left_amount_3_cents", "right_item", "right_amount_1_cents", "right_amount_2_cents", "right_amount_3_cents", "raw_json"))),
                    )
                elif spec.kind == "entry":
                    debit_total += data["debit_cents"]
                    credit_total += data["credit_cents"]
                    code, name = data["account_code"], data["account_name"]
                    key = account_key(code, name)
                    self.db.execute("INSERT INTO accounts(key,code,name) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE accounts.name END", (key, code, name))
                    self.db.execute(
                        "INSERT INTO entries(source_id,row_no,entry_date,fiscal_year,period,voucher_no,voucher_type,account_key,summary,counterparty,auxiliary,currency,original_amount,maker,debit_cents,credit_cents,raw_json,entry_name) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (source_id, row_no, data["date"], data["fiscal_year"], data["period"], data["voucher_no"], data["voucher_type"], key, data["summary"], data["counterparty"], data["auxiliary"], data["currency"], data["original_amount"], data["maker"], data["debit_cents"], data["credit_cents"], data["raw_json"], name),
                    )
                else:
                    code, name = data["account_code"], data["account_name"]
                    key = account_key(code, name)
                    self.db.execute("INSERT INTO accounts(key,code,name) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE accounts.name END", (key, code, name))
                    self.db.execute(
                        "INSERT INTO balances(source_id,row_no,account_key,opening_debit_cents,opening_credit_cents,period_debit_cents,period_credit_cents,year_debit_cents,year_credit_cents,closing_debit_cents,closing_credit_cents,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (source_id, row_no, key, *(data[field + "_cents"] for field in ("opening_debit", "opening_credit", "period_debit", "period_credit", "year_debit", "year_credit", "closing_debit", "closing_credit")), data["raw_json"]),
                    )
                count += 1
            if count == 0:
                raise ValueError("没有识别到有效数据行，请检查表头和列映射")
            self.db.execute("UPDATE sources SET row_count=? WHERE id=?", (count, source_id))
            self.db.execute("DELETE FROM accounts WHERE key NOT IN (SELECT account_key FROM entries UNION SELECT account_key FROM balances)")
            verdict = f"成功：导入 {count} 行" + (f"；排除 {sum(excluded.values())} 行" if excluded else "")
            self.db.execute(
                "INSERT INTO import_prechecks(source_id,filename,sheet,kind,sha256,header_row,mapping_json,verdict,stats_json,issues_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (source_id, spec.path.name, spec.sheet, spec.kind, digest, spec.header_row,
                 json.dumps({"mapping": spec.mapping, "excluded_rows": list(spec.excluded_rows)}, ensure_ascii=False),
                 verdict,
                 json.dumps({"imported_rows": count, "pending_rows": 0, "excluded": excluded,
                             "debit_cents": debit_total, "credit_cents": credit_total}, ensure_ascii=False),
                 json.dumps(issues, ensure_ascii=False)),
            )
            self._save_template(spec, headers)
            if file_hash(spec.path, cancelled=cancelled) != digest:
                raise ValueError("读取期间原文件发生变化，本工作表未写入，请重新预检")
            if spec.kind == "entry":
                regroup(self.db)
            self._touch_ledger()
        return count

    def _touch_ledger(self):
        self.db.execute("INSERT INTO ledger_meta(key,value) VALUES('setting:data_revision','1') "
                        "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")

    def _save_template(self, spec: ImportSpec, headers: list[str]) -> None:
        """经确认且成功导入的格式保存为本地模板；按表头结构签名去重，与文件名无关。"""
        signature = header_signature(headers)
        if not signature:
            return
        self.db.execute(
            """INSERT INTO import_templates(kind,sheet_label,header_signature,mapping_json)
               VALUES(?,?,?,?)
               ON CONFLICT(kind, header_signature) DO UPDATE SET
                 used_count=used_count+1, last_used_at=CURRENT_TIMESTAMP, mapping_json=excluded.mapping_json, sheet_label=excluded.sheet_label""",
            (spec.kind, f"{spec.sheet} · {len(headers)} 列"[:80], signature,
             json.dumps({"mapping": spec.mapping, "header_row": spec.header_row}, ensure_ascii=False)),
        )

    def list_templates(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM import_templates ORDER BY last_used_at DESC,id DESC").fetchall()

    def template_candidates(self) -> list[dict]:
        """供 classify_sheet 做模板优先匹配的轻量结构。"""
        return [{"kind": row["kind"], "header_signature": row["header_signature"], "mapping": json.loads(row["mapping_json"])["mapping"]} for row in self.list_templates()]

    def precheck_for_source(self, source_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM import_prechecks WHERE source_id=?", (source_id,)).fetchone()

    def export_import_report(self, path: Path) -> int:
        from .precheck import build_import_report

        return build_import_report(self, path)

    def sources(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM sources ORDER BY id").fetchall()

    def delete_source(self, source_id: int) -> bool:
        """Remove one imported worksheet, preserving the source file and voucher marks."""
        with self.db:
            source = self.db.execute("SELECT id FROM sources WHERE id=?", (source_id,)).fetchone()
            if source is None:
                return False
            self.db.execute("UPDATE jev_results SET stale=1 WHERE json_extract(local_json, '$.source_id')=?", (source_id,))
            for table in ("entries", "balances", "report_rows"):
                self.db.execute(f"DELETE FROM {table} WHERE source_id=?", (source_id,))
            self.db.execute("DELETE FROM sources WHERE id=?", (source_id,))
            self.db.execute("DELETE FROM accounts WHERE key NOT IN (SELECT account_key FROM entries UNION SELECT account_key FROM balances)")
            regroup(self.db)
            self._touch_ledger()
        return True

    @staticmethod
    def _account_clause(account: str | list[str] | None, include_descendants: bool = False, alias: str = "e") -> tuple[str, list[str]]:
        if account is None or account == "":
            return "", []
        if isinstance(account, list):
            if not account:
                return "0=1", []
            clauses, args = [], []
            for key in account:
                clause, values = LedgerStore._account_clause(key, include_descendants, alias)
                clauses.append(clause)
                args.extend(values)
            return "(" + " OR ".join(clauses) + ")", args
        if include_descendants and account.startswith("C:"):
            return f"substr({alias}.account_key,1,length(?))=?", [account, account]
        return f"{alias}.account_key=?", [account]

    def report_rows(self, source_id: int) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM report_rows WHERE source_id=? ORDER BY row_no,id", (source_id,)).fetchall()

    def periods(self) -> list[tuple[str, str]]:
        return [(row[0], row[1]) for row in self.db.execute("SELECT DISTINCT fiscal_year,period FROM entries WHERE fiscal_year<>'' AND period<>'' ORDER BY CAST(fiscal_year AS INTEGER),CAST(period AS INTEGER)")]

    def entry_months(self) -> tuple[str, ...]:
        query = f"SELECT DISTINCT substr(e.entry_date, 1, 7) AS month FROM entries e WHERE {VALID_DATE_SQL} ORDER BY month"
        return tuple(row[0] for row in self.db.execute(query))

    def summary(self, search: str = "", balance_source_id: int | None = None) -> list[sqlite3.Row]:
        if balance_source_id is None:
            balance_source_id = self.db.execute("SELECT COALESCE(MAX(id),-1) FROM sources WHERE kind='balance'").fetchone()[0]
        pattern = search
        return self.db.execute("""
          SELECT a.key,a.code,a.name,
          COALESCE(b.od,0) opening_debit,COALESCE(b.oc,0) opening_credit,
          COALESCE(b.pd,0) reported_debit,COALESCE(b.pc,0) reported_credit,
          COALESCE(b.yd,0) year_debit,COALESCE(b.yc,0) year_credit,
          COALESCE(b.cd,0) closing_debit,COALESCE(b.cc,0) closing_credit,
          COALESCE(e.debit,0) detail_debit,COALESCE(e.credit,0) detail_credit,
          COALESCE(e.n,0) detail_count, COALESCE(b.n,0) balance_count
          FROM accounts a
          LEFT JOIN (SELECT account_key,SUM(opening_debit_cents) od,SUM(opening_credit_cents) oc,
            SUM(period_debit_cents) pd,SUM(period_credit_cents) pc,
            SUM(year_debit_cents) yd,SUM(year_credit_cents) yc,
            SUM(closing_debit_cents) cd,SUM(closing_credit_cents) cc,COUNT(*) n
            FROM balances WHERE source_id=? GROUP BY account_key) b ON b.account_key=a.key
          LEFT JOIN (SELECT account_key,SUM(debit_cents) debit,SUM(credit_cents) credit,COUNT(*) n
            FROM entries GROUP BY account_key) e ON e.account_key=a.key
          WHERE instr(lower(a.code),lower(?)) OR instr(lower(a.name),lower(?)) ORDER BY a.code,a.name
        """, (balance_source_id, pattern, pattern)).fetchall()

    def _entry_filter(self, account=None, search="", fiscal_year=None, period=None,
                      period_from=None, period_to=None, include_descendants=False,
                      conditions: tuple[EntryCondition, ...] = (), by_voucher=False, selected_keys=None):
        where = []
        args: list[object] = []
        account_sql, account_args = self._account_clause(account, include_descendants)
        if account_sql:
            where.append(account_sql)
            args.extend(account_args)
        for column, value in (("fiscal_year", fiscal_year), ("period", period)):
            if value:
                where.append(f"e.{column}=?")
                args.append(value)
        if selected_keys is not None:
            where.append(f"e.id IN (SELECT e.id FROM entries e JOIN sources s ON s.id=e.source_id WHERE {KEY_SQL} IN (SELECT value FROM json_each(?)))")
            args.append(json.dumps(list(selected_keys), ensure_ascii=False))
        range_sql, range_args = self._period_range_clause(period_from, period_to)
        if range_sql:
            where.append(range_sql)
            args.extend(range_args)
        if search:
            predicate, values = search_clause(search)
            if by_voucher:
                # Only broaden the keyword within the same verified voucher.
                # Account, period and column conditions still anchor the returned lines.
                predicate = f"""e.id IN (SELECT x.id FROM entries x JOIN sources sx ON sx.id=x.source_id
                    WHERE {KEY_SQL.replace('e.', 'x.').replace('s.', 'sx.')} IN (
                    SELECT {KEY_SQL} FROM entries e JOIN sources s ON s.id=e.source_id
                    JOIN accounts a ON a.key=e.account_key WHERE {predicate}))"""
            where.append(predicate)
            args.extend(values)
        if not getattr(self, "_has_original_comparison", False) and any(
            condition.column == "original" for condition in conditions
        ):
            self.db.create_function("compare_original_amount", 2, compare_original_amount, deterministic=True)
            self._has_original_comparison = True
        for condition in conditions:
            predicate, parameters = condition_clause(condition)
            where.append(predicate)
            args.extend(parameters)
        clause = " WHERE " + " AND ".join(where) if where else ""
        return clause, args

    def entries(self, account: str | list[str] | None = None, search: str = "", limit: int = 3000, fiscal_year: str | None = None, period: str | None = None, period_from: tuple[str, str] | None = None, period_to: tuple[str, str] | None = None, include_descendants: bool = False, sort_by: str = "date", descending: bool = False, offset: int = 0, *, conditions: tuple[EntryCondition, ...] = (), by_voucher=False, selected_keys=None) -> list[sqlite3.Row]:
        clause, args = self._entry_filter(account, search, fiscal_year, period, period_from, period_to, include_descendants, conditions, by_voucher, selected_keys)
        origin, parameters = match_origin(search, by_voucher)
        return self.db.execute(f"""
          SELECT e.*,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) AS name,s.filename,s.sheet,s.original_path
          {origin} FROM entries e JOIN accounts a ON a.key=e.account_key JOIN sources s ON s.id=e.source_id
        """ + clause + " ORDER BY " + self._entry_order(sort_by, descending) + " LIMIT ? OFFSET ?",
          (*parameters, *args, limit, max(0, offset))).fetchall()

    def scope_summary(self, **filters):
        scope = {k: v for k, v in filters.items() if k not in ('sort_by', 'descending')}
        where, args = self._entry_filter(**scope)
        token = (self.query_token(), where, tuple(args))
        cached = getattr(self, '_scope_summary_cache', None)
        if cached and cached[0] == token:
            return cached[1].copy()
        query = f"""SELECT count(*) lines, count(DISTINCT {KEY_SQL}) vouchers,
          coalesce(sum(e.debit_cents),0) debit, coalesce(sum(e.credit_cents),0) credit,
          coalesce(sum(e.voucher_pending),0) pending
          FROM entries e JOIN accounts a ON a.key=e.account_key JOIN sources s ON s.id=e.source_id"""
        result = dict(self.db.execute(query + where, args).fetchone())
        result['undated'] = 0
        if any(c.column == 'date' for c in scope.get('conditions', ())):
            scope['conditions'] = tuple(c for c in scope['conditions'] if c.column != 'date')
            base, args = self._entry_filter(**scope)
            result['undated'] = self.db.execute("SELECT count(*) FROM entries e JOIN accounts a ON a.key=e.account_key" +
                base + (' AND ' if base else ' WHERE ') + f'NOT coalesce(({VALID_DATE_SQL}),0)', args).fetchone()[0]
        self._scope_summary_cache = token, result.copy()
        self._entry_count_cache = token, result['lines']
        return result

    def entries_page(self, *, offset=0, page_size=500, **filters):
        """Return a bounded page and the total matching the same filter scope."""
        if not 1 <= page_size <= 5000:
            raise ValueError("分页大小须为 1 至 5000")
        scope = {key: value for key, value in filters.items() if key not in ("sort_by", "descending")}
        clause, args = self._entry_filter(**scope)
        token = (self.query_token(), clause, tuple(args))
        cached = getattr(self, "_entry_count_cache", None)
        if cached is None or cached[0] != token:
            total = self.db.execute("SELECT COUNT(*) FROM entries e JOIN accounts a ON a.key=e.account_key" + clause, args).fetchone()[0]
            self._entry_count_cache = (token, total)
        else:
            total = cached[1]
        offset = min(max(0, offset), max(0, (total - 1) // page_size * page_size))
        return self.entries(**filters, limit=page_size, offset=offset), total, offset

    @staticmethod
    def _period_int(value: str) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _period_range_clause(cls, period_from: tuple[str, str] | None, period_to: tuple[str, str] | None) -> tuple[str, list]:
        """闭区间筛选（含起止期），可与 periods() 的 CAST 排序口径一致地跨年比较。"""
        clauses: list[str] = []
        args: list[object] = []
        if period_from:
            year, period = cls._period_int(period_from[0]), cls._period_int(period_from[1])
            clauses.append("(CAST(e.fiscal_year AS INTEGER)>? OR (CAST(e.fiscal_year AS INTEGER)=? AND CAST(e.period AS INTEGER)>=?))")
            args.extend((year, year, period))
        if period_to:
            year, period = cls._period_int(period_to[0]), cls._period_int(period_to[1])
            clauses.append("(CAST(e.fiscal_year AS INTEGER)<? OR (CAST(e.fiscal_year AS INTEGER)=? AND CAST(e.period AS INTEGER)<=?))")
            args.extend((year, year, period))
        return " AND ".join(clauses), args

    def _entry_order(self, sort_by: str, descending: bool) -> str:
        if sort_by == "original" and not getattr(self, "_has_decimal_collation", False):
            from .importer import decimal_amount
            def compare(left, right):
                def key(raw):
                    try:
                        return (1, decimal_amount(raw))
                    except ValueError:
                        return (0, raw)
                a, b = key(left), key(right)
                return (a > b) - (a < b)
            self.db.create_collation("ledger_decimal", compare)
            self._has_decimal_collation = True
        direction = " DESC" if descending else " ASC"
        return ",".join(column + direction for column in ENTRY_SORT_COLUMNS.get(sort_by, ENTRY_SORT_COLUMNS["date"])) + ",e.id"

    def entry(self, entry_id: int) -> sqlite3.Row | None:
        return self.db.execute("""SELECT e.*,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) AS name,s.filename,s.sheet,s.original_path
            FROM entries e JOIN accounts a ON a.key=e.account_key JOIN sources s ON s.id=e.source_id
            WHERE e.id=?""", (entry_id,)).fetchone()

    def voucher_navigation(self, entry_id: int, **filters) -> dict[str, int | None] | None:
        """Navigate de-duplicated vouchers in the active query.

        The first query builds a compact sequence from only the fields needed for
        voucher identity. Subsequent opens reuse it until data or scope changes.
        """
        target = self.entry(entry_id)
        if target is None:
            return None
        from .voucher_notes import voucher_key

        scope = {key: value for key, value in filters.items() if key not in ('sort_by', 'descending')}
        clause, args = self._entry_filter(**scope)
        order = self._entry_order(filters.get('sort_by', 'date'), filters.get('descending', False))
        cache_key = (self.query_token(), clause, tuple(args), order)
        cache = getattr(self, '_voucher_navigation_cache', None)
        if cache is None or cache['key'] != cache_key:
            cursor = self.db.execute("""SELECT e.id,e.entry_date,e.fiscal_year,e.period,
                e.voucher_type,e.voucher_no,e.voucher_part,e.row_no,s.original_path,s.sheet
                FROM entries e JOIN accounts a ON a.key=e.account_key
                JOIN sources s ON s.id=e.source_id""" + clause +
                " ORDER BY " + order, args)
            sequence = []
            positions = {}
            for row in cursor:
                key = voucher_key(row)
                if key not in positions:
                    positions[key] = len(sequence)
                    sequence.append((key, row['id']))
            cache = {'key': cache_key, 'sequence': tuple(sequence), 'positions': positions}
            self._voucher_navigation_cache = cache
        position = cache['positions'].get(voucher_key(target))
        if position is None:
            return None
        sequence = cache['sequence']
        previous_id = sequence[position - 1][1] if position > 0 else None
        next_id = sequence[position + 1][1] if position + 1 < len(sequence) else None
        return {'previous_entry_id': previous_id, 'next_entry_id': next_id,
                'position': position + 1, 'total': len(sequence)}

    def voucher_lines(self, entry_id: int) -> list[sqlite3.Row]:
        target = self.entry(entry_id)
        if not target:
            return []
        if not target["voucher_no"]:
            return [target]
        if target["fiscal_year"] and target["period"]:
            where = "e.fiscal_year=? AND e.period=? AND e.voucher_type=? AND e.voucher_no=?"
            args = (target["fiscal_year"], target["period"], target["voucher_type"], target["voucher_no"])
        elif target["entry_date"]:
            where = "e.entry_date=? AND e.voucher_type=? AND e.voucher_no=? AND (e.fiscal_year='' OR e.period='')"
            args = (target["entry_date"], target["voucher_type"], target["voucher_no"])
        else:
            return [target]
        where += " AND e.voucher_part=?"
        args += (target["voucher_part"],)
        return self.db.execute("""SELECT e.*,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) AS name,s.filename,s.sheet,s.original_path
            FROM entries e JOIN accounts a ON a.key=e.account_key JOIN sources s ON s.id=e.source_id
            WHERE """ + where + " ORDER BY e.source_id,e.row_no", args).fetchall()

    def auxiliary_totals(self, account: str | list[str] | None = None, fiscal_year: str | None = None, period: str | None = None, include_descendants: bool = False) -> list[sqlite3.Row]:
        account_sql, account_args = self._account_clause(account, include_descendants)
        return self.db.execute("""SELECT COALESCE(NULLIF(e.auxiliary,''),NULLIF(e.counterparty,''),'未注明') label,
          SUM(e.debit_cents) debit,SUM(e.credit_cents) credit,COUNT(*) n
          FROM entries e WHERE """ + (account_sql if account_sql else "1=1") + """ AND (? IS NULL OR e.fiscal_year=?) AND (? IS NULL OR e.period=?)
          GROUP BY label ORDER BY n DESC,label LIMIT 1000""", (*account_args, fiscal_year, fiscal_year, period, period)).fetchall()

    def export_entries(self, path: Path, account: str | list[str] | None = None, search: str = "", fiscal_year: str | None = None, period: str | None = None, period_from: tuple[str, str] | None = None, period_to: tuple[str, str] | None = None, include_descendants: bool = False, sort_by: str = "date", descending: bool = False, *, conditions: tuple[EntryCondition, ...] = (), by_voucher=False, selected_keys=None) -> int:
        import csv
        from .related_parties import build_party_index, indexed_party_match

        party_index = build_party_index(self.related_parties())
        origin, parameters = match_origin(search, by_voucher)
        query = f"""SELECT e.*,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) AS name,s.filename,s.sheet {origin} FROM entries e
            JOIN accounts a ON a.key=e.account_key JOIN sources s ON s.id=e.source_id"""
        clause, args = self._entry_filter(account, search, fiscal_year, period, period_from, period_to, include_descendants, conditions, by_voucher, selected_keys)
        query += clause + " ORDER BY " + self._entry_order(sort_by, descending)
        cursor = self.db.execute(query, (*parameters, *args))
        count = 0
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["日期", "会计年度", "期间", "凭证字", "凭证号", "科目编码", "科目名称", "摘要", "往来单位", "辅助核算", "币别", "原币金额", "制单人", "借方金额", "贷方金额", "源文件", "工作表", "原行号", "用户标注关联方"]
                            + (["全文匹配范围"] if origin else []))
            for row in cursor:
                writer.writerow([row["entry_date"], row["fiscal_year"], row["period"], row["voucher_type"], row["voucher_no"], row["code"], row["name"], row["summary"], row["counterparty"], row["auxiliary"], row["currency"], row["original_amount"], row["maker"], format_money(row["debit_cents"]), format_money(row["credit_cents"]), row["filename"], row["sheet"], row["row_no"], indexed_party_match(row, party_index)]
                                + ([row["match_origin"]] if origin else []))
                count += 1
        return count
