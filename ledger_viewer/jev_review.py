"""Consent-bound snapshots, bounded Jev jobs, and evidence-linked review results."""
from __future__ import annotations

import hashlib
import json
import math
import copy
import re
import sqlite3
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from queue import Queue

from typesafe_sdk import Choice, Noul, NoulCriteria, TypeSafeClient, RetryPolicy

from .analysis_api import iter_entries
from .background import check_cancelled, cooperate
from .dd_features import FeatureContext, closing_voucher, low_value_voucher, voucher_feature
from .importer import format_money
from .jev_rules import load_rules
from .related_parties import party_names, role_grouped_names, review_party_context
from .review_providers import provider_order
from .voucher_notes import voucher_key, voucher_lines_for_key
from .jev_runtime import REQUEST_SLOTS
from .specialist_rules import topic_question

SCHEMA = '''
CREATE TABLE IF NOT EXISTS jev_rules (
 id INTEGER PRIMARY KEY, body_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS jev_batches (
 id INTEGER PRIMARY KEY, rule_id INTEGER NOT NULL REFERENCES jev_rules(id), model TEXT NOT NULL,
 scope_json TEXT NOT NULL, snapshot_hash TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'preview',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, confirmed_at TEXT, finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_jev_one_running ON jev_batches(status) WHERE status='running';
CREATE TABLE IF NOT EXISTS jev_results (
 id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL REFERENCES jev_batches(id),
 entry_id INTEGER NOT NULL, voucher_key TEXT NOT NULL, local_json TEXT NOT NULL,
 input_json TEXT NOT NULL, fingerprint TEXT NOT NULL, cache_key TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', stale INTEGER NOT NULL DEFAULT 0,
 response_json TEXT, score REAL, confidence REAL, insufficient REAL,
 error TEXT NOT NULL DEFAULT '', cached INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, features_json TEXT,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(batch_id,entry_id)
);
CREATE INDEX IF NOT EXISTS ix_jev_results_batch ON jev_results(batch_id,status);
CREATE INDEX IF NOT EXISTS ix_jev_voucher_batch ON jev_results(batch_id,voucher_key,id);
CREATE INDEX IF NOT EXISTS ix_jev_cache ON jev_results(cache_key,status,stale);
CREATE TABLE IF NOT EXISTS jev_reviews (
 voucher_key TEXT PRIMARY KEY, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
 feedback TEXT NOT NULL DEFAULT '',
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS dd_category_overrides (
 voucher_key TEXT NOT NULL, category TEXT NOT NULL, action TEXT NOT NULL,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(voucher_key,category)
);
'''
REVIEW_STATES = ('待核', '需补材料', '已核查无异常', '继续关注')
FEEDBACKS = ('', 'ignore')
STATUS_LABELS = {'preview': '待确认', 'pending': '未分析', 'running': '分析中',
                 'success': '已分析', 'failed': '分析失败', 'cancelled': '已取消',
                 'interrupted': '已中断', 'completed': '已完成', 'partial': '部分失败',
                 'auth_failed': '认证失败', 'stale': '已过期', 'skipped': '已跳过（未送 AI）'}
BOUNDARY = '账簿记载及 AI 判断均为核查线索，不代表关联关系、违法事实或最终法律结论已获证实。'
SEND_FIELDS = {'entry_date': '日期', 'name': '科目', 'summary': '摘要', 'counterparty': '往来单位',
               'auxiliary': '辅助核算', 'debit': '借方金额', 'credit': '贷方金额'}
REQUEST_VERSION = 'dd-voucher-v4'
PRIORITY_LEVELS = ('宽松', '中', '谨慎')
PRIORITY_LABELS = {'宽松': '优先查看', '中': '建议查看', '谨慎': '一般线索'}
# UTF-8 bytes are a conservative proxy, not an exact tokenizer count.
MAX_STATE_BYTES = 6000
MAX_PARTY_BYTES = 16000
MAX_REQUEST_BYTES = 64000
MAX_CONTEXT_BYTES = 40000
_ACTIVE = {}
_ACTIVE_LOCK = threading.Lock()


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(encode(value).encode('utf-8')).hexdigest()


def send_fields(row, parties=None) -> dict:
    """Only send useful per-row fields: blanks and the zero-amount side stay local."""
    payload = {'entry_date': row['entry_date'], 'name': row['name'], 'summary': row['summary']}
    counterparty = (row['counterparty'] or '').strip()
    auxiliary = (row['auxiliary'] or '').strip()
    if counterparty:
        payload['counterparty'] = counterparty
    if auxiliary:
        payload['auxiliary'] = auxiliary
    if row['debit_cents']:
        payload['debit'] = format_money(row['debit_cents'])
    if row['credit_cents']:
        payload['credit'] = format_money(row['credit_cents'])
    return payload


def _sum_amounts(values: list[str]) -> str:
    # Amounts are plain two-decimal strings; summing happens in code, never in the model.
    total = sum((Decimal(value) for value in values), Decimal(0))
    cents = int((total * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    return format_money(cents)


def merge_duplicate_rows(payloads):
    """Merge rows identical apart from amounts: total each side locally and mark repeat counts."""
    groups: dict[tuple, dict] = {}
    order: list[tuple] = []
    for payload in payloads:
        base = {key: value for key, value in payload.items() if key not in ('debit', 'credit')}
        key = (encode(base), 'debit' in payload, 'credit' in payload)
        if key not in groups:
            groups[key] = {'base': base, 'debit': [], 'credit': []}
            order.append(key)
        for side in ('debit', 'credit'):
            if side in payload:
                groups[key][side].append(payload[side])
    merged = []
    for key in order:
        group = groups[key]
        row = dict(group['base'])
        for side in ('debit', 'credit'):
            if group[side]:
                row[side] = _sum_amounts(group[side])
        count = len(group['debit'] or group['credit'])
        if count > 1:
            row['repeat'] = count
        merged.append(row)
    return merged


def compact_state(payloads, parties=None, features=None):
    """Merge repeated rows, hoist shared fields, and attach grouped parties and program facts."""
    merged = merge_duplicate_rows(payloads)
    common = {}
    for key in merged[0] if merged else ():
        if all(row.get(key) == merged[0].get(key) for row in merged):
            common[key] = merged[0][key]
    entries = [{k: v for k, v in row.items() if k not in common} for row in merged]
    state = {}
    if parties:
        state['related_parties'] = parties
    if features:
        state['features'] = features
    state.update({'common': common, 'entries': entries})
    return state


def request_parts(payloads):
    pieces = []
    for payload in payloads:
        summary = payload['summary']
        if len(summary.encode('utf-8')) > 2400:
            # Overlap preserves words/negations around a split; never drop a tail.
            for start in range(0, len(summary), 520):
                pieces.append({**payload, 'summary': summary[start:start + 600]})
        else:
            pieces.append(payload)
    chunk = []
    for piece in pieces:
        if len(encode(compact_state([piece])).encode('utf-8')) > MAX_STATE_BYTES:
            raise ValueError('科目或日期字段过长，请核对导入列映射后重试；未截断分析')
        if chunk and len(encode(compact_state(chunk + [piece])).encode('utf-8')) > MAX_STATE_BYTES:
            yield chunk
            chunk = []
        chunk.append(piece)
    if chunk:
        yield chunk


def fingerprint(row, payload) -> str:
    # Include local provenance to invalidate results even when source IDs are reused.
    return digest({'input': payload, 'voucher': voucher_key(row),
                   'source': [row[k] for k in ('sha256', 'original_path', 'sheet', 'row_no', 'raw_json', 'maker')]})


def active_job(path):
    with _ACTIVE_LOCK:
        return _ACTIVE.get(str(Path(path).resolve()))


def recover_interrupted(store):
    if active_job(store.path):
        return
    with store.db:
        store.db.execute("UPDATE jev_results SET status='interrupted' WHERE status='running'")
        store.db.execute("UPDATE jev_batches SET status='interrupted' WHERE status='running'")


def prepare_batch(store, scope: dict, *, cancelled=None, progress=None) -> int:
    from .specialist_snapshot import prepare_batch as prepare_specialist
    return prepare_specialist(store, scope, cancelled=cancelled, progress=progress)


def prepare_legacy_batch(store, scope: dict, *, cancelled=None, progress=None) -> int:
    """Save a complete local snapshot; never invokes the network or credentials."""
    version, rules = load_rules(store)
    feature_context = FeatureContext(store)
    parties = party_names(store.related_parties())
    grouped_parties = feature_context.grouped_parties
    basis_hash = digest({'config': feature_context.config, 'bases': feature_context.bases})
    scope = {k: v for k, v in scope.items() if k in ('account', 'search', 'fiscal_year', 'period', 'include_descendants', 'source_ids')}
    hashes = []
    with store.db:
        batch_id = store.db.execute('INSERT INTO jev_batches(rule_id,model,scope_json,snapshot_hash) VALUES(?,?,?,?)',
            (version, rules['model'], encode(scope), '')).lastrowid
        for row in iter_entries(store, **scope):
            if cancelled is not None:
                check_cancelled(cancelled)
            payload = send_fields(row)
            fp = fingerprint(row, payload)
            hashes.append(fp)
            if cancelled is not None and len(hashes) % 250 == 0:
                cooperate(cancelled)
            if progress and len(hashes) % 1000 == 0:
                progress(f"已整理 {len(hashes):,} 条分录")
            cache = ''
            store.db.execute('''INSERT INTO jev_results(batch_id,entry_id,voucher_key,local_json,input_json,fingerprint,cache_key)
                VALUES(?,?,?,?,?,?,?)''', (batch_id, row['id'], voucher_key(row), encode(row), encode(payload), fp, cache))
        if not hashes:
            raise ValueError('选定范围没有分录')
        for number, group in enumerate(iter_voucher_groups(store, batch_id), 1):
            if cancelled is not None:
                check_cancelled(cancelled)
                if number % 50 == 0:
                    cooperate(cancelled)
            if progress and number % 500 == 0:
                progress(f"已计算 {number:,} 张凭证特征")
            voucher_rows = ([json.loads(row['local_json']) for row in group] if not scope
                            else voucher_lines_for_key(store, group[0]['voucher_key']))
            feature = voucher_feature(feature_context, voucher_rows)
            context = [json.loads(row['input_json']) for row in group]
            group_hash = digest([REQUEST_VERSION, context, grouped_parties, feature['facts'], basis_hash, version, rules, rules['model']])
            for index, row in enumerate(group):
                cache = digest([group_hash, index])
                store.db.execute('UPDATE jev_results SET cache_key=?,features_json=? WHERE id=?',
                                 (cache, encode(feature), row['id']))
            if closing_voucher(voucher_rows):
                store.db.executemany("UPDATE jev_results SET status='skipped',error='结转损益凭证，未发送 Jev' WHERE id=?",
                                     [(r['id'],) for r in group])
            elif low_value_voucher(voucher_rows, feature, feature_context.amount_line_cents):
                store.db.executemany("UPDATE jev_results SET status='skipped',"
                    "error='低价值凭证（折旧／摊销／汇兑等机械处理），未发送 Jev；出现主体、摘要或金额异常特征时自动恢复送审' WHERE id=?",
                    [(r['id'],) for r in group])
        store.db.execute('UPDATE jev_batches SET snapshot_hash=? WHERE id=?',
            (digest({'entries': hashes, 'parties': parties}), batch_id))
        if cancelled is not None:
            check_cancelled(cancelled)
    return batch_id


def discard_preview(store, batch_id):
    with store.db:
        if store.db.execute("SELECT 1 FROM jev_batches WHERE id=? AND status='preview'", (batch_id,)).fetchone():
            store.db.execute('DELETE FROM jev_results WHERE batch_id=?', (batch_id,))
            store.db.execute('DELETE FROM jev_batches WHERE id=?', (batch_id,))


def preview_page(store, batch_id, page=0, page_size=20):
    return store.db.execute('SELECT id,input_json,status,features_json,voucher_key FROM jev_results WHERE batch_id=? ORDER BY id LIMIT ? OFFSET ?',
                            (batch_id, page_size, page * page_size)).fetchall()


def batch_info(store, batch_id):
    info = store.db.execute('''SELECT b.*,r.body_json FROM jev_batches b JOIN jev_rules r ON r.id=b.rule_id
        WHERE b.id=?''', (batch_id,)).fetchone()


    if info and (question := json.loads(info['scope_json']).get('question')):
        from .specialist_snapshot import with_question
        return {**dict(info), 'body_json': encode(with_question(json.loads(info['body_json']), question))}
    return info


def batch_counts(store, batch_id) -> dict:
    counts = {row['status']: row['n'] for row in store.db.execute(
        'SELECT status,COUNT(*) n FROM jev_results WHERE batch_id=? GROUP BY status', (batch_id,))}
    counts['total'] = sum(counts.values())
    counts['uncertain'] = store.db.execute('''SELECT COUNT(*) FROM jev_results WHERE batch_id=? AND status='success'
        AND stale=0 AND (confidence<0.5 OR insufficient>=0.5 OR json_extract(response_json,'$.needs_manual_review')=1)''', (batch_id,)).fetchone()[0]
    counts['stale'] = store.db.execute('SELECT COUNT(*) FROM jev_results WHERE batch_id=? AND stale=1', (batch_id,)).fetchone()[0]
    counts['vouchers'] = store.db.execute('SELECT COUNT(DISTINCT voucher_key) FROM jev_results WHERE batch_id=?', (batch_id,)).fetchone()[0]
    groups = store.db.execute('''SELECT
        MIN(status IN ('success','failed','skipped')) finished,
        MIN(status='success' AND NOT stale) successful,
        MAX(stale) outdated,
        MAX(status IN ('failed','interrupted','cancelled') AND NOT stale) retryable,
        MAX(status='failed') failed
        FROM jev_results WHERE batch_id=? GROUP BY voucher_key''', (batch_id,)).fetchall()
    counts['finished_vouchers'] = sum(row['finished'] for row in groups)
    counts['successful_vouchers'] = sum(row['successful'] for row in groups)
    counts['stale_vouchers'] = sum(row['outdated'] for row in groups)
    counts['retryable_vouchers'] = sum(row['retryable'] for row in groups)
    counts['failed_vouchers'] = sum(row['finished'] and row['failed'] for row in groups)
    counts['skipped_vouchers'] = store.db.execute("SELECT COUNT(DISTINCT voucher_key) FROM jev_results WHERE batch_id=? AND status='skipped'", (batch_id,)).fetchone()[0]
    counts['cached'] = store.db.execute('SELECT COUNT(*) FROM jev_results WHERE batch_id=? AND cached=1', (batch_id,)).fetchone()[0]
    return counts


def refresh_staleness(store, batch_id):
    info = batch_info(store, batch_id)
    if info and json.loads(info['body_json']).get('profile'):
        from .specialist_snapshot import snapshot_current
        if not snapshot_current(store, info):
            with store.db:
                store.db.execute('UPDATE jev_results SET stale=1 WHERE batch_id=?', (batch_id,))
            return
    current = {row['id']: fingerprint(row, send_fields(row)) for row in store.db.execute('''
        SELECT e.*,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) AS name,s.sha256,s.original_path,s.sheet FROM jev_results r
        JOIN entries e ON e.id=r.entry_id JOIN accounts a ON a.key=e.account_key
        JOIN sources s ON s.id=e.source_id WHERE r.batch_id=?''', (batch_id,))}
    with store.db:
        for result in store.db.execute('SELECT id,entry_id,fingerprint,stale FROM jev_results WHERE batch_id=?', (batch_id,)).fetchall():
            stale = int(current.get(result['entry_id']) != result['fingerprint'])
            # Once invalidated, a prior result remains historical even after another re-import.
            if stale and not result['stale']:
                store.db.execute('UPDATE jev_results SET stale=1 WHERE id=?', (result['id'],))


def questions_for(rules):
    common = rules['common'] + '\n\n'
    if rules.get('decision_mode') == 'prompt':
        questions = {}
        for topic in rules['topics']:
            questions[topic['id']] = Choice(instructions=common + topic_question(topic), criteria={
                'hit': '输入有当前问题要求的具体依据，符合本问题的命中条件。',
                'no_hit': '输入不符合本问题的命中条件，缺少具体依据，或属于本问题明确排除的情形。'})
        questions['insufficient'] = Choice(instructions=common + rules['insufficient'], criteria={
            'hit': '具体交易文字相互矛盾或严重含糊，无法按本次审查问题分类，需要人工复核。',
            'no_hit': '凭证足以识别交易，或仅缺少外部附件、账龄、银行流水等补充资料；或者没有具体待核线索。'})
        return questions
    criteria = NoulCriteria(
        true='输入提供了当前问题要求的具体主体、交易或记录，并满足该问题的命中条件。',
        false='输入没有当前问题要求的具体依据，或只符合其排除情形。不能借用其他审查问题的命中理由。') if rules.get('profile') else None
    questions = {topic['id']: Noul(instructions=common + topic['question'],
        criteria=criteria)
        for topic in rules['topics']}
    if rules.get('review'):
        questions['review'] = Noul(instructions=common + rules['review'])
    questions['insufficient'] = Noul(instructions=common + rules['insufficient'], criteria=NoulCriteria(
        true='原始字段对具体交易存在矛盾，或具体交易线索严重含糊到无法分类。',
        false='凭证描述足以识别交易，或仅缺少外部文件、账龄、银行流水等补充资料；或者完全没有具体线索。') if rules.get('profile') else None)
    return questions


def voucher_questions(payloads, rules):
    adapted = copy.deepcopy(rules)
    adapted['common'] = ('判断当前凭证片段整体是否存在该事项，而非逐条分录评分。'
        '`common` 是各行共用字段，与 `entries` 各行合并理解；内容相同仅金额不同的行已合并为一行，'
        '金额为合并后合计、`repeat` 为行数，不能据此还原每行原始金额。'
        '`features`（如有）是程序预计算的事实，直接采信，不需要自行推算。'
        '片段可能不是完整凭证，不能据此判断借贷不平。\n' + adapted['common'])
    return questions_for(adapted)


def response_keys(rules) -> list[str]:
    keys = [topic['id'] for topic in rules['topics']]
    if rules.get('review'):
        keys.append('review')
    return [*keys, 'insufficient']


def validate_response(data, rules):
    if not isinstance(data, dict) or not isinstance(data.get('model'), str) or not data['model']:
        raise ValueError('响应缺少模型')
    if data['model'] != rules['model']:
        raise ValueError('响应模型与本批次固定模型不一致')
    def number(value, maximum):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= maximum:
            raise ValueError('响应数值无效')
        return value
    answers = data['answers']
    keys = response_keys(rules)
    prompt = rules.get('decision_mode') == 'prompt'
    for key in keys:
        if prompt:
            if answers[key].get('type') != 'choice' or answers[key].get('choice') not in ('hit', 'no_hit'):
                raise ValueError('响应须直接返回命中或不命中')
            continue
        if answers[key]['type'] != 'noul':
            raise ValueError('响应类型无效')
        number(answers[key]['noul'], 1)
    usage = data['usage']
    if any(type(usage[k]) is not int or usage[k] < 0 for k in ('input_tokens', 'output_tokens')):
        raise ValueError('响应用量无效')
    # Persist only documented structured fields, never arbitrary headers/error bodies.
    clean = {'model': data['model'], 'answers': {
        key: ({'type': 'choice', 'choice': answers[key]['choice']} if prompt else
              {'type': 'noul', 'noul': answers[key]['noul']}) for key in keys},
        'usage': {k: usage[k] for k in ('input_tokens', 'output_tokens')}}
    if prompt:
        clean['decision_mode'] = 'prompt'
    return clean


def merge_answer(answers):
    if answers[0]['type'] == 'choice':
        return {'type': 'choice', 'choice': 'hit' if any(answer['choice'] == 'hit' for answer in answers) else 'no_hit'}
    return {'type': 'noul', 'noul': max(answer['noul'] for answer in answers)}


def error_kind(exc):
    name = type(exc).__name__
    status = getattr(exc, 'status_code', None)
    code = str(getattr(exc, 'code', '')).lower().replace('_', '')
    if name == 'ReviewCancelled':
        return 'cancelled', '已取消'
    if name == 'ReviewSnapshotChanged':
        return 'stale', '来源已变化，请重新预览'
    if status == 402 or any(word in code for word in ('arrearage', 'insufficientbalance', 'balanceexhausted', 'insufficientquota', 'allocationquota')) or any(word in str(exc).lower() for word in ('insufficient balance', 'insufficient_balance', 'insufficient credits', 'insufficient_credits', 'credit balance', '余额不足', 'quota_exceeded', 'insufficient_quota')):
        return 'quota', '模型余额或额度不足'
    if status == 404:
        return 'unavailable', '模型接口不可用（404）'
    if status in (401, 403) or name in ('TypeSafeAuthenticationError', 'TypeSafePermissionDeniedError'):
        return 'auth', '认证失败，请检查或替换 API Key'
    if status == 413 or (status in (400, 422) and any(word in str(exc).lower() for word in ('context length', 'context_length', 'too many tokens', 'token limit', 'context window', 'maximum context'))):
        return 'length', '请求内容超出模型限制'
    if status in (408, 429) or (isinstance(status, int) and 500 <= status < 600) or name in (
        'TypeSafeRateLimitError', 'TypeSafeAPIConnectionError', 'TypeSafeAPITimeoutError', 'TimeoutError', 'ConnectionError'):
        return 'retry', '网络、限流或服务暂时异常'
    if isinstance(exc, (ValueError, KeyError, TypeError)) or name == 'TypeSafeAPIResponseValidationError':
        return 'invalid', '返回字段缺失或格式无效'
    return 'error', '请求失败，请检查服务状态或规则配置'


def _request_once(payload, rules, api_key, cancel, client_factory=TypeSafeClient, before_send=None, parties=None, features=None):
    for attempt in range(1, 4):
        if cancel.is_set():
            return {'status': 'cancelled', 'attempts': attempt - 1}
        while not REQUEST_SLOTS.acquire(timeout=0.1):
            if cancel.is_set():
                return {'status': 'cancelled', 'attempts': attempt - 1}
        try:
            if cancel.is_set():
                return {'status': 'cancelled', 'attempts': attempt - 1}
            if before_send is not None and not before_send():
                return {'status': 'interrupted', 'stale': True, 'error': '来源已变化，请重新预览', 'attempts': attempt - 1}
            with client_factory(api_key=api_key, model=rules['model'], timeout=25.0, retry=RetryPolicy(max_retries=0)) as client:
                grouped = isinstance(payload, list)
                response = client.system_one(state=compact_state(payload, parties, features) if grouped else payload,
                    questions=voucher_questions(payload, rules) if grouped else questions_for(rules))
            raw = response.model_dump(mode='json')
            if grouped:
                data = validate_response(raw, rules)
                return {'status': 'success', 'data': data, 'attempts': attempt}
            data = validate_response(raw, rules)
            return {'status': 'success', 'data': data, 'attempts': attempt}
        except Exception as exc:
            kind, message = error_kind(exc)
            if kind in ('cancelled', 'stale'):
                return {'status': 'cancelled' if kind == 'cancelled' else 'interrupted',
                        'stale': kind == 'stale', 'error': message, 'attempts': attempt}
            if kind == 'auth':
                cancel.set()
            if kind != 'retry' or attempt == 3:
                return {'status': 'failed', 'error': message, 'auth': kind == 'auth', 'quota': kind == 'quota',
                        'unavailable': kind == 'unavailable', 'length': kind == 'length', 'attempts': attempt}
        finally:
            REQUEST_SLOTS.release()
        cancel.wait(min(2 ** (attempt - 1), 4))
    raise AssertionError('unreachable')


def request_review(payload, rules, api_key, cancel, client_factory=TypeSafeClient, before_send=None, parties=None, features=None):
    if not isinstance(payload, list):
        return _request_once(payload, rules, api_key, cancel, client_factory, before_send)
    if rules.get('profile') and len(rules['topics']) > 10:
        # Keep each question group below the native 16-question limit and the
        # serialized request budget. Every group sees the same complete state.
        results, attempts = [], 0
        for start in range(0, len(rules['topics']), 10):
            subset = copy.deepcopy(rules)
            subset['topics'] = rules['topics'][start:start + 10]
            result = request_review(payload, subset, api_key, cancel, client_factory, before_send, parties, features)
            attempts += result['attempts']
            if result['status'] != 'success':
                return {**result, 'attempts': attempts}
            results.append(result['items'][0])
        merged = copy.deepcopy(results[0])
        merged['answers'] = {key: value for data in results for key, value in data['answers'].items() if key != 'insufficient'}
        merged['answers']['insufficient'] = merge_answer([data['answers']['insufficient'] for data in results])
        merged['usage'] = {key: sum(data['usage'][key] for data in results) for key in ('input_tokens', 'output_tokens')}
        merged.update(question_batches=len(results), chunks=max(data['chunks'] for data in results),
            needs_manual_review=any(data['needs_manual_review'] for data in results), question_results=results,
            request_group=digest([REQUEST_VERSION, payload, rules, parties]))
        return {'status': 'success', 'items': [merged for _ in payload], 'attempts': attempts}
    questions = voucher_questions(payload, rules)
    serialized = {k: q.model_dump(mode='json') for k, q in questions.items()}
    question_bytes = len(encode(serialized).encode('utf-8'))
    longest = max(len(encode(q).encode('utf-8')) for q in serialized.values())
    party_bytes = len(encode(parties or {}).encode('utf-8'))
    feature_bytes = len(encode(features or []).encode('utf-8'))
    if party_bytes > MAX_PARTY_BYTES:
        return {'status': 'failed', 'error': '尽调主体名单过长，请精简名单或别名后重试', 'attempts': 0}
    if (question_bytes + MAX_STATE_BYTES + party_bytes + feature_bytes > MAX_REQUEST_BYTES
            or longest + MAX_STATE_BYTES + party_bytes + feature_bytes > MAX_CONTEXT_BYTES):
        return {'status': 'failed', 'error': '审查规则、尽调主体名单或程序特征过长，请缩短后重试', 'attempts': 0}
    try:
        queue = list(request_parts(payload))
    except ValueError as exc:
        return {'status': 'failed', 'error': str(exc), 'attempts': 0}
    results, attempts = [], 0
    while queue:
        part = queue.pop(0)
        result = _request_once(part, rules, api_key, cancel, client_factory, before_send, parties, features)
        attempts += result['attempts']
        if result.get('length'):
            if len(part) > 1:
                middle = len(part) // 2
                queue[:0] = [part[:middle], part[middle:]]
                continue
            summary = part[0]['summary']
            if len(summary) > 160:
                middle = len(summary) // 2
                queue[:0] = [[{**part[0], 'summary': summary[:middle + 30]}],
                             [{**part[0], 'summary': summary[middle - 30:]}]]
                continue
            result['error'] = '精简后仍超过服务限制，请缩短规则或检查导入字段；未认定为低风险'
        if result['status'] != 'success':
            return {**result, 'attempts': attempts}
        results.append(result['data'])
    if not results:
        return {'status': 'failed', 'error': '没有可核查内容', 'attempts': 0}
    # Keep each topic's maximum across chunks; never average away a hit.
    merged = copy.deepcopy(results[0])
    for key in response_keys(rules):
        merged['answers'][key] = merge_answer([r['answers'][key] for r in results])
    merged['usage'] = {k: sum(r['usage'][k] for r in results) for k in ('input_tokens', 'output_tokens')}
    merged.update(review_unit='voucher', shared_entries=len(payload), chunks=len(results),
                  needs_manual_review=len(results) > 1,
                  request_group=digest([REQUEST_VERSION, payload, rules, parties]))
    if len(results) > 1:
        merged['part_results'] = results
    return {'status': 'success', 'items': [merged for _ in payload], 'attempts': attempts}


def test_connection(api_key, client_factory=TypeSafeClient):
    from .jev_rules import default_rules
    payload = {'entry_date': '2026-01-05', 'name': '管理费用', 'summary': '虚构样例：支付办公文具采购款', 'debit': '10.00'}
    return request_review(payload, default_rules(), api_key, threading.Event(), client_factory)


def snapshot_is_current(path, snapshot):
    # A separate connection belongs to this worker; validate again after waiting for a slot.
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("""SELECT e.*,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) AS name,s.sha256,s.original_path,s.sheet FROM entries e
            JOIN accounts a ON a.key=e.account_key JOIN sources s ON s.id=e.source_id WHERE e.id=?""", (snapshot['entry_id'],)).fetchone()
        stale = db.execute('SELECT stale FROM jev_results WHERE id=?', (snapshot['id'],)).fetchone()
        return bool(row and stale and not stale[0] and fingerprint(row, send_fields(row)) == snapshot['fingerprint'])
    finally:
        db.close()


def iter_voucher_groups(store, batch_id):
    # Only keys are retained; each voucher's selected entries are loaded once.
    keys = store.db.execute('SELECT voucher_key FROM jev_results WHERE batch_id=? GROUP BY voucher_key ORDER BY MIN(id)', (batch_id,)).fetchall()
    for key in keys:
        yield store.db.execute('SELECT * FROM jev_results WHERE batch_id=? AND voucher_key=? ORDER BY id', (batch_id, key[0])).fetchall()


class ReviewJob:
    def __init__(self, path, batch_id, api_key, client_factory=TypeSafeClient, *, deepseek_key='', deepseek_chat=None):
        self.path = Path(path)
        self.batch_id = batch_id
        self._key = api_key
        self.client_factory = client_factory
        self._deepseek_key = deepseek_key
        self.deepseek_chat = deepseek_chat
        self._jev_exhausted = threading.Event()
        self._provider_order = provider_order()
        self.cancel = threading.Event()
        self.events = Queue()
        self.thread = None

    def start(self, store):
        """Validate and start a locally prepared batch after a user start action."""
        path = str(self.path.resolve())
        with _ACTIVE_LOCK:
            if path in _ACTIVE:
                raise ValueError('当前账套已有正在运行的审查批次')
            with store.db:
                info = batch_info(store, self.batch_id)
                if not info or info['status'] != 'preview':
                    raise ValueError('批次已开始或失效，请重新开始抽查')
                special = json.loads(info['body_json']).get('profile') == 'account-special-v1'
                route = json.loads(info['scope_json']).get('route', 'auto')
                policy = store.setting('send_policy')
                if policy == 'local' or (policy in ('jev', 'deepseek') and policy != route):
                    raise ValueError('本账套的外发设置已变，请重新预览。')
                if special and route in ('jev', 'deepseek'):
                    self._provider_order = (route,)
                    if not (self._key if route == 'jev' else self._deepseek_key):
                        raise ValueError('所选服务未配置密钥，请在设置中配置，或返回更换服务。')
                if not self._key and not (special and self._deepseek_key):
                    raise ValueError('请先在设置中保存 Jev 或 DeepSeek API Key')
                # Lock the database while validating the scope and marking consent.
                store.db.execute('UPDATE jev_batches SET snapshot_hash=snapshot_hash WHERE id=?', (self.batch_id,))
                if special:
                    from .specialist_snapshot import snapshot_current
                    current = snapshot_current(store, info)
                else:
                    hashes = [fingerprint(row, send_fields(row)) for row in iter_entries(store, **json.loads(info['scope_json']))]
                    current = digest({'entries': hashes, 'parties': party_names(store.related_parties())}) == info['snapshot_hash']
                if not current or store.db.execute('SELECT 1 FROM jev_results WHERE batch_id=? AND stale=1 LIMIT 1', (self.batch_id,)).fetchone():
                    raise ValueError('分录或关联方名单已变化，请重新选择范围并确认')
                if special:
                    from .specialist_rules import load_rules as load_specialist_rules
                    current_rule, _ = load_specialist_rules(store)
                else:
                    current_rule, _ = load_rules(store)
                if current_rule != info['rule_id']:
                    raise ValueError('规则已变化，请重新开始抽查')
                store.db.execute("UPDATE jev_batches SET status='running',confirmed_at=CURRENT_TIMESTAMP WHERE id=?", (self.batch_id,))
            _ACTIVE[path] = self
        self.thread = threading.Thread(target=self._run, daemon=True, name='jev-review')
        self.thread.start()

    def _save(self, store, row, result, cached=False):
        with store.db:
            if result['status'] == 'success':
                data = result['data']
                # A voucher's headline probability is its strongest hit (any category or
                # the overall review judgment), never an average.
                deepseek = data.get('provider') == 'deepseek'
                prompt = data.get('decision_mode') == 'prompt'
                score = None if deepseek or prompt else max(value['noul'] for key, value in data['answers'].items() if key != 'insufficient') * 100
                insufficient = (int(data['insufficient']) if deepseek else
                    int(data['answers']['insufficient']['choice'] == 'hit') if prompt else data['answers']['insufficient']['noul'])
                store.db.execute('''UPDATE jev_results SET status='success',response_json=?,score=?,confidence=NULL,
                    insufficient=?,cached=?,attempts=?,error='',updated_at=CURRENT_TIMESTAMP WHERE id=?''',
                    (encode(data), score, insufficient,
                     int(cached), result.get('attempts', 0), row['id']))
            else:
                store.db.execute('UPDATE jev_results SET status=?,error=?,attempts=?,stale=MAX(stale,?),updated_at=CURRENT_TIMESTAMP WHERE id=?',
                    (result['status'], result.get('error', ''), result.get('attempts', 0), int(result.get('stale', False)), row['id']))

    def _run(self):
        from .store import LedgerStore
        store = None
        auth_failed = False
        try:
            store = LedgerStore(self.path)
            info = batch_info(store, self.batch_id)
            rules = json.loads(info['body_json'])
            # Freeze the grouped party list for the whole run so cache keys and sent content match.
            party_rows = store.related_parties() if json.loads(info['scope_json']).get('include_parties', True) else []
            parties = (review_party_context(party_rows) if rules.get('profile') == 'account-special-v1'
                       else role_grouped_names(store.related_parties()))
            # Queue at most four tasks, so cancellation never leaves a large request backlog.
            groups = iter_voucher_groups(store, self.batch_id)
            exhausted = False
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix='jev-call') as pool:
                pending = {}
                while pending or not exhausted:
                    while not self.cancel.is_set() and not exhausted and len(pending) < 4:
                        group = next(groups, None)
                        if group is None:
                            exhausted = True
                            break
                        if all(row['status'] == 'skipped' for row in group):
                            self.events.put(('progress', None))
                            continue
                        if not all(snapshot_is_current(self.path, row) for row in group):
                            for row in group:
                                self._save(store, row, {'status': 'interrupted', 'stale': True,
                                    'error': '本凭证的选定分录已变化，请重新预览'})
                            self.events.put(('progress', None))
                            continue
                        special = rules.get('profile') == 'account-special-v1'
                        provider = self._preferred_available()
                        # Never let an old Flash answer suppress a newly available Jev review.
                        cached = [store.db.execute("SELECT response_json FROM jev_results WHERE cache_key=? AND status='success' AND stale=0 AND id<>? AND (?=0 OR COALESCE(json_extract(response_json,'$.provider'),'jev')=?) ORDER BY id DESC LIMIT 1", (row['cache_key'], row['id'], int(special), provider)).fetchone() for row in group]
                        if all(cached):
                            for row, previous in zip(group, cached):
                                self._save(store, row, {'status': 'success', 'data': json.loads(previous['response_json'])}, cached=True)
                            self.events.put(('progress', None))
                            continue
                        with store.db:
                            store.db.executemany("UPDATE jev_results SET status='running' WHERE id=?", [(row['id'],) for row in group])
                        payloads = [json.loads(row['input_json']) for row in group]
                        feature = json.loads(group[0]['features_json']) if group[0]['features_json'] else {}
                        before_send = lambda snapshots=group: all(snapshot_is_current(self.path, row) for row in snapshots)
                        if special:
                            future = pool.submit(self._request_specialist, payloads, rules, feature, parties, before_send, info)
                        else:
                            future = pool.submit(request_review, payloads, rules, self._key, self.cancel, self.client_factory,
                                before_send, parties, feature.get('facts'))
                        pending[future] = group
                    if self.cancel.is_set():
                        exhausted = True
                    if pending:
                        done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                        for future in done:
                            group = pending.pop(future)
                            result = future.result()
                            auth_failed |= result.get('auth', False)
                            for index, row in enumerate(group):
                                entry_result = {'status': 'success', 'data': result['items'][index], 'attempts': result['attempts']} if result['status'] == 'success' else result
                                self._save(store, row, entry_result)
                        if done:
                            self.events.put(('progress', None))
            with store.db:
                if self.cancel.is_set():
                    store.db.execute("UPDATE jev_results SET status='cancelled' WHERE batch_id=? AND status IN ('pending','running')", (self.batch_id,))
                counts = batch_counts(store, self.batch_id)
                status = 'auth_failed' if auth_failed else 'cancelled' if self.cancel.is_set() else 'completed' if counts.get('success', 0) + counts.get('skipped', 0) == counts['total'] else 'partial'
                store.db.execute('UPDATE jev_batches SET status=?,finished_at=CURRENT_TIMESTAMP WHERE id=?', (status, self.batch_id))
            refresh_staleness(store, self.batch_id)
        except Exception:
            # Do not surface exception text: SDK errors may contain request headers or inputs.
            self.events.put(('error', '审查中断，已完成结果保留；可重新预览后恢复。'))
            if store:
                with store.db:
                    store.db.execute("UPDATE jev_results SET status='interrupted' WHERE batch_id=? AND status IN ('pending','running')", (self.batch_id,))
                    store.db.execute("UPDATE jev_batches SET status='interrupted' WHERE id=?", (self.batch_id,))
        finally:
            self._key = ''
            self._deepseek_key = ''
            if store:
                store.close()
            with _ACTIVE_LOCK:
                _ACTIVE.pop(str(self.path.resolve()), None)
            self.events.put(('done', self.batch_id))

    def _preferred_available(self):
        for provider in self._provider_order:
            if provider == 'jev' and self._key and not self._jev_exhausted.is_set():
                return provider
        return self._provider_order[-1]

    def _request_specialist(self, payloads, rules, feature, parties, before_send, info):
        from .specialist_rules import rules_for_accounts
        from .specialist_snapshot import route_allowed, snapshot_current
        from .deepseek_review import request_review as flash_review, chat
        from .store import LedgerStore
        adapted = rules_for_accounts(rules, feature['review_accounts'])
        route = json.loads(info['scope_json']).get('route', 'auto')

        def current():
            reader = LedgerStore.connect_existing(self.path)
            try:
                return (route_allowed(reader, route) and before_send()
                        and snapshot_current(reader, info, check_entries=False))
            finally:
                reader.close()
        attempts, reasons = 0, []
        for provider in self._provider_order:
            if provider == 'jev':
                if not self._key or self._jev_exhausted.is_set():
                    continue
                result = request_review(payloads, adapted, self._key, self.cancel, self.client_factory, current,
                    parties, {'facts': feature['facts'], 'background': feature['background']})
            else:
                if not self._deepseek_key:
                    continue
                result = flash_review(payloads, adapted, self._deepseek_key, self.cancel, before_send=current,
                    parties=parties, features=feature['facts'], background=feature['background'],
                    chat_fn=self.deepseek_chat or chat)
            attempts += result['attempts']
            if (result.get('quota') or result.get('unavailable')) and provider != self._provider_order[-1]:
                self._jev_exhausted.set()
                reasons.append(result['error'] if result.get('unavailable') else 'Jev 余额或额度不足')
                continue
            if result['status'] == 'success':
                for item in result['items']:
                    item['provider'] = provider
                    if reasons:
                        item['fallback_reason'] = '；'.join(reasons)
            result['attempts'] = attempts
            return result
        return {'status': 'failed', 'error': '没有可用的模型，请检查 API Key 或余额', 'attempts': attempts}


def save_review(store, key, status, note):
    if status not in REVIEW_STATES:
        raise ValueError('无效复核状态')
    with store.db:
        store.db.execute('''INSERT INTO jev_reviews(voucher_key,status,note) VALUES(?,?,?) ON CONFLICT(voucher_key)
            DO UPDATE SET status=excluded.status,note=excluded.note,updated_at=CURRENT_TIMESTAMP''', (key, status, note))


def feedback_evidence(lines):
    # Fingerprint binds raw source, cache key binds prompt, history and parties.
    # Include the actual judgment so new hits on the same input return to review.
    return digest(sorted((r['fingerprint'], r['cache_key'], r['response_json'] or '') for r in lines))


def save_feedback(store, key, feedback, batch_id=None):
    """律师反馈第一阶段只保存，不参与自动训练；'' 表示取消忽略。"""
    if feedback not in (*FEEDBACKS, 'linked'):
        raise ValueError('无效反馈')
    if batch_id is None:
        batch_id = store.db.execute('SELECT max(batch_id) FROM jev_results WHERE voucher_key=?', (key,)).fetchone()[0]
    lines = store.db.execute('SELECT * FROM jev_results WHERE voucher_key=? AND batch_id=?', (key, batch_id)).fetchall()
    with store.db:
        if lines:
            store.db.execute('INSERT OR REPLACE INTO voucher_feedback(voucher_key,evidence,decision) VALUES(?,?,?)',
                             (key, feedback_evidence(lines), feedback))
        store.db.execute('''INSERT INTO jev_reviews(voucher_key,status,note,feedback) VALUES(?,?,?,?) ON CONFLICT(voucher_key)
            DO UPDATE SET feedback=excluded.feedback,updated_at=CURRENT_TIMESTAMP''', (key, '待核', '', feedback))


def category_overrides(store) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for row in store.db.execute('SELECT voucher_key,category,action FROM dd_category_overrides'):
        result.setdefault(row['voucher_key'], {})[row['category']] = row['action']
    return result


def set_category_override(store, key, category, action):
    if action not in ('add', 'remove'):
        raise ValueError('分类调整只能是 add 或 remove')
    with store.db:
        store.db.execute('''INSERT INTO dd_category_overrides(voucher_key,category,action) VALUES(?,?,?)
            ON CONFLICT(voucher_key,category) DO UPDATE SET action=excluded.action,updated_at=CURRENT_TIMESTAMP''',
            (key, category, action))


def clear_category_override(store, key, category):
    with store.db:
        store.db.execute('DELETE FROM dd_category_overrides WHERE voucher_key=? AND category=?', (key, category))


CATEGORY_SOURCE_LABELS = {'rule': '规则', 'jev': 'Jev', 'bailian': '百炼', 'deepseek': 'DeepSeek Flash', 'user': '用户'}


def prompt_hit_ids(data):
    if data.get('provider') == 'deepseek':
        return {hit['id'] for hit in data.get('hits', [])}
    return {key for key, answer in data.get('answers', {}).items()
            if key != 'insufficient' and answer.get('type') == 'choice' and answer.get('choice') == 'hit'}


def effective_categories(successful, rules, features, overrides, *, minimum=None):
    """一张凭证可同时进入多个尽调分类：Jev 命中 ∪ 规则命中 ± 律师调整。"""
    if rules.get('decision_mode') == 'prompt':
        sources = {}
        for row in successful:
            data = json.loads(row['response_json']) if row['response_json'] else {}
            for identifier in prompt_hit_ids(data):
                sources.setdefault(identifier, set()).add(data.get('provider', 'jev'))
        for identifier, action in overrides.items():
            if action == 'add':
                sources.setdefault(identifier, set()).add('user')
            elif action == 'remove':
                sources.pop(identifier, None)
        return [(topic['id'], topic['label'], sources[topic['id']], None)
                for topic in rules['topics'] if topic['id'] in sources]
    probabilities: dict[str, float] = {}
    sources = {}
    for row in successful:
        provider = json.loads(row['response_json']).get('provider', 'jev') if row['response_json'] else 'jev'
        for key, value in topic_probabilities(row).items():
            probabilities[key] = max(probabilities.get(key, 0.0), value)
            sources.setdefault(key, set()).add(provider)
    topics = {topic['id']: topic for topic in rules['topics']}
    entries: dict[str, dict] = {}
    if minimum is None:
        minimum = rules['thresholds']['谨慎'] / 100 if rules.get('profile') else 0.35
    for identifier, probability in probabilities.items():
        if identifier in topics and probability >= minimum:
            entries[identifier] = {'label': topics[identifier]['label'], 'sources': sources[identifier], 'probability': probability}
    for row in successful:
        data = json.loads(row['response_json']) if row['response_json'] else {}
        if data.get('provider') == 'deepseek':
            for hit in data.get('hits', []):
                identifier = hit['id']
                if identifier in topics:
                    entries[identifier] = {'label': topics[identifier]['label'], 'sources': {'deepseek'}, 'probability': None}
    for identifier in features.get('rule_categories', []):
        if identifier in topics:
            item = entries.setdefault(identifier, {'label': topics[identifier]['label'], 'sources': set(), 'probability': None})
            item['sources'].add('rule')
    for identifier, action in overrides.items():
        if identifier not in topics:
            continue
        if action == 'add':
            item = entries.setdefault(identifier, {'label': topics[identifier]['label'], 'sources': set(), 'probability': None})
            item['sources'].add('user')
        elif action == 'remove':
            entries.pop(identifier, None)
    return [(identifier, entries[identifier]['label'], entries[identifier]['sources'], entries[identifier]['probability'])
            for identifier in (topic['id'] for topic in rules['topics']) if identifier in entries]


def priority_label(score, thresholds) -> str:
    """查看优先级反映尽调相关程度，不是法律风险评级。"""
    if score is None:
        return ''
    for level in PRIORITY_LEVELS:
        if score >= thresholds[level]:
            return PRIORITY_LABELS[level]
    return ''


def topic_labels(result, rules):
    if not result['response_json']:
        return []
    data = json.loads(result['response_json'])
    if rules.get('decision_mode') == 'prompt':
        identifiers = prompt_hit_ids(data)
        return [(topic['id'], topic['label']) for topic in rules['topics'] if topic['id'] in identifiers]
    if data.get('provider') == 'deepseek':
        identifiers = {hit['id'] for hit in data['hits']}
        return [(topic['id'], topic['label']) for topic in rules['topics'] if topic['id'] in identifiers]
    answers = data['answers']
    model_thresholds = rules.get('bailian_thresholds', rules['thresholds']) if data.get('provider') == 'bailian' else rules['thresholds']
    minimum = model_thresholds['谨慎'] / 100 if rules.get('profile') else 0.35
    return [(topic['id'], topic['label'] + ('（主题待确认）' if answers[topic['id']]['noul'] < 0.65 else ''))
            for topic in rules['topics'] if topic['id'] in answers and answers[topic['id']]['noul'] >= minimum]


def topic_probabilities(row) -> dict:
    if not row['response_json']:
        return {}
    answers = json.loads(row['response_json']).get('answers', {})
    return {key: float(value['noul']) for key, value in answers.items()
            if key != 'insufficient' and isinstance(value, dict) and 'noul' in value}


def has_topic_hit(row, threshold=None) -> bool:
    """Any single topic reaching the tier threshold makes the voucher a problem voucher."""
    data = json.loads(row['response_json']) if row['response_json'] else {}
    if data.get('provider') == 'deepseek':
        return bool(data.get('hits'))
    if data.get('decision_mode') == 'prompt':
        return bool(prompt_hit_ids(data))
    return any(probability * 100 >= threshold for probability in topic_probabilities(row).values())


def is_uncertain(row):
    data = json.loads(row['response_json']) if row['response_json'] else {}
    legacy_confidence = row['confidence'] is not None and row['confidence'] < 0.5
    return legacy_confidence or (row['insufficient'] or 0) >= 0.5 or data.get('needs_manual_review', False)


def needs_review(row, threshold, tier=None):
    return has_topic_hit(row, threshold) or is_uncertain(row)


def voucher_totals(store):
    """Count voucher membership in SQLite, without loading every ledger row."""
    revision = store.setting('data_revision', '0')
    cached = getattr(store, '_voucher_total_cache', None)
    if cached and cached[0] == revision:
        return cached[1]
    from .ledger_integrity import KEY_SQL as expression
    totals = {row['key']: row['n'] for row in store.db.execute(
        f"SELECT {expression} key,COUNT(*) n FROM entries e JOIN sources s ON s.id=e.source_id GROUP BY key")}
    store._voucher_total_cache = (revision, totals)
    return totals


def voucher_result_context(store, batch_id, totals=None):
    info = batch_info(store, batch_id)
    if not info:
        return None
    rules = json.loads(info['body_json'])
    if rules.get('profile'):
        from .specialist_rules import load_rules as load_specialist_rules
        _, display_rules = load_specialist_rules(store)
    else:
        _, display_rules = load_rules(store)
    groups = {}
    for number, raw in enumerate(store.db.execute('SELECT * FROM jev_results WHERE batch_id=? ORDER BY id', (batch_id,)), 1):
        cancelled = getattr(store, 'cancelled', None)
        if cancelled is not None and number % 250 == 0:
            cooperate(cancelled)
        row = dict(raw)
        row['local'] = json.loads(row['local_json'])
        row['themes'] = topic_labels(row, rules)
        groups.setdefault(row['voucher_key'], []).append(row)
    historical_thresholds = display_rules.get('thresholds', rules.get('thresholds', {}))
    return dict(info=dict(info), rules=rules, thresholds=historical_thresholds,
        bailian_thresholds=display_rules.get('bailian_thresholds', rules.get('bailian_thresholds', historical_thresholds)),
        notes={r['voucher_key']: dict(r) for r in store.db.execute('SELECT * FROM jev_reviews')},
        feedback_map={(r['voucher_key'], r['evidence']): r['decision'] for r in store.db.execute('SELECT * FROM voucher_feedback')},
        overrides=category_overrides(store), totals=voucher_totals(store) if totals is None else totals, groups=groups)


def voucher_results(store, batch_id, tier='谨慎', lane='scored', account='', category='', period='', include_ignored=False, *, context=None):
    context = context if context is not None else voucher_result_context(store, batch_id)
    if context is None:
        return []
    rules = context['rules']
    prompt = rules.get('decision_mode') == 'prompt'
    notes, overrides, totals, groups = (context[key] for key in ('notes', 'overrides', 'totals', 'groups'))
    result = []
    for key, lines in groups.items():
        successful = [r for r in lines if r['status'] == 'success' and not r['stale']]
        provider = json.loads(successful[0]['response_json']).get('provider', 'jev') if successful else ''
        thresholds = context.get('bailian_thresholds', context['thresholds']) if provider == 'bailian' else context['thresholds']
        threshold = None if prompt else thresholds[tier or '谨慎']
        max_score = None if prompt else max((r['score'] for r in successful if r['score'] is not None), default=None)
        feedback = context.get('feedback_map', {}).get((key, feedback_evidence(lines)), '')
        if lane in ('linked', 'ignore'):
            hits = lines if feedback == lane else []
        elif lane == 'review':
            hits = [r for r in successful if needs_review(r, threshold, tier)]
        elif lane == 'completed':
            hits = lines if all(r['status'] in ('success', 'failed', 'skipped') for r in lines) else []
        elif lane == 'candidates':
            hits = [r for r in lines if r['stale'] or r['status'] in ('failed', 'interrupted', 'cancelled')
                or (r['status'] == 'success' and needs_review(r, threshold, tier))
                or (r['status'] == 'pending' and context['info']['status'] not in ('preview', 'running'))]
        elif lane == 'scored':
            hits = [r for r in successful if has_topic_hit(r, threshold)]
        elif lane == 'uncertain':
            hits = [r for r in successful if is_uncertain(r)]
        elif lane == 'unfinished':
            hits = [r for r in lines if r['status'] not in ('success', 'skipped') or r['stale']]
        else:
            hits = lines
        if not hits:
            continue
        if feedback in ('ignore', 'linked') and not include_ignored and lane in ('candidates', 'scored', 'uncertain', 'review'):
            continue
        if account:
            hits = [r for r in hits if account.casefold() in (r['local']['code'] + ' ' + r['local']['name']).casefold()]
        features = None
        for line in lines:
            if line['features_json']:
                features = json.loads(line['features_json'])
                break
        categories = effective_categories(successful, rules, features or {}, overrides.get(key, {}),
            minimum=threshold / 100 if rules.get('profile') and not prompt else None)
        if rules.get('profile') and not prompt:
            # Display and filter the exact questions which met the selected Jev threshold.
            accepted = {identifier for row in successful for identifier, probability in topic_probabilities(row).items()
                        if probability * 100 >= threshold}
            accepted.update(hit['id'] for row in successful
                for hit in json.loads(row['response_json']).get('hits', []))
            categories = [item for item in categories if item[0] in accepted or 'user' in item[2]]
        if category:
            identifiers = [identifier for identifier, _label, _sources, _probability in categories]
            if category == 'unclassified':
                if identifiers:
                    continue
            elif category not in identifiers:
                continue
        if period:
            hits = [r for r in hits if period == f"{r['local']['fiscal_year']}/{r['local']['period']}"]
        if not hits:
            continue
        totals_by_currency = {}
        for row in lines:
            local = row['local']
            currency = local['currency'] or '币种未注明'
            sums = totals_by_currency.setdefault(currency, [0, 0])
            sums[0] += local['debit_cents']
            sums[1] += local['credit_cents']
        amounts = {c: debit if debit == credit else max(abs(debit), abs(credit))
                   for c, (debit, credit) in totals_by_currency.items()}
        amount_label = '、'.join((c + ' ' if c != '币种未注明' else '') +
            (format_money(d, True) if d == cr else f'借 {format_money(d, True)} / 贷 {format_money(cr, True)}')
            for c, (d, cr) in totals_by_currency.items())
        currencies = tuple(sorted(amounts))
        result.append({'key': key, 'lines': lines, 'hits': hits, 'score': max_score,
            'review_accounts': (features or {}).get('review_accounts', []),
            'provider': provider,
            'priority': priority_label(max_score, thresholds) if max_score is not None else ('明确命中' if categories else ''),
            'categories': categories,
            'labels': [label for _identifier, label, _sources, _probability in categories] or ['待分类'],
            'reasons': (features or {}).get('facts', []),
            'amounts': amounts, 'amount_label': amount_label, 'sort_currency': currencies,
            'sort_amount': amounts[currencies[0]] if len(currencies) == 1 else 0,
            'partial': len(successful) + sum(r['status'] == 'skipped' for r in lines) < max(totals.get(key, 0), len(lines)),
            'local_total': totals.get(key, 0),
            'review': notes.get(key, {'status': '待核', 'note': '', 'feedback': ''}),
            'feedback': feedback, 'previous_feedback': notes.get(key, {}).get('feedback', '')})
    # Group currency before amounts; no numeric comparison across different currencies.
    return result if prompt else sorted(result, key=lambda g: (-(g['score'] if g['score'] is not None else -1), g['sort_currency'], -g['sort_amount'], g['key']))
