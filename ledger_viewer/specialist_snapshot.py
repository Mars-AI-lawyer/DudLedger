"""Local snapshots for selected-account vouchers and bounded historical context."""
from __future__ import annotations

import json

from .analysis_api import iter_entries
from .background import check_cancelled, cooperate
from .dd_features import closing_voucher
from .related_parties import review_party_context, role_grouped_names
from .specialist_rules import account_for, account_prefixes, load_rules, selected_accounts, review_accounts
from .voucher_notes import voucher_key


def with_question(rules, question):
    # Stored in this batch only. Never turn a case-specific question into a template.
    return {**rules, 'topics': [dict(id='one_time', account='本次提问', category='本次提问',
        label=question[:40], question=question, advice='对照凭证原文和原始付款材料核实。')]}


def route_allowed(store, route):
    policy = store.setting('send_policy')
    return route in ('auto', 'jev', 'deepseek') and policy != 'local' and (
        policy not in ('jev', 'deepseek') or policy == route)


def prepare_batch(store, scope, *, cancelled=None, progress=None):
    from .jev_review import digest, encode, fingerprint, send_fields
    version, rules = load_rules(store)
    accounts = selected_accounts(scope.get('review_accounts'), rules)
    available = review_accounts(rules)
    prefixes = account_prefixes(store, rules)
    filters = {k: v for k, v in scope.items() if k in (
        'account', 'search', 'fiscal_year', 'period', 'include_descendants', 'source_ids',
        'period_from', 'period_to', 'conditions', 'by_voucher', 'selected_keys')}
    if store.setting('legacy_index') == '1':
        raise ValueError('旧账套需先在账套菜单中核对并更新索引。未发送任何内容。')
    restricted = bool(filters) or bool(scope.get('restricted'))
    include_history = bool(scope.get('include_history', not restricted))
    include_parties = bool(scope.get('include_parties', not restricted))
    question = scope.get('question', '').strip()
    if len(question) > 2000:
        raise ValueError('本次提问请控制在 2,000 字以内')
    if question:
        rules = with_question(rules, question)
    # Match the search before testing the *whole* voucher against the rules.
    # Do not throw away a hit on the bank line of a receivables voucher.
    keys = set()
    if restricted:
        for index, row in enumerate(iter_entries(store, **filters)):
            if cancelled is not None and index % 250 == 0:
                cooperate(cancelled)
            keys.add(voucher_key(row))
        if not keys:
            raise ValueError('当前范围没有凭证，请返回查账页调整筛选或勾选。')
    relevant_parties, hits, pending = set(), set(), set()
    for index, row in enumerate(iter_entries(store)):
        if cancelled is not None and index % 250 == 0:
            cooperate(cancelled)
        key = voucher_key(row)
        if restricted and key not in keys:
            continue
        if row['voucher_pending']:
            pending.add(key)
            continue
        if question or account_for(row, prefixes, available) in accounts:
            hits.add(key)
            if include_history and row['counterparty']:
                relevant_parties.add(row['counterparty'].strip())
    if not hits:
        raise ValueError('没有可抽查的凭证。请先核对同号凭证。' if pending else
                         '选定范围没有待审查科目。可填写本次问题，或调整科目设置。')
    parties = review_party_context(store.related_parties() if include_parties else [])
    groups, history_index = {}, {}
    for index, row in enumerate(iter_entries(store)):
        if cancelled is not None and index % 250 == 0:
            cooperate(cancelled)
        if row['voucher_pending']:
            continue
        key = voucher_key(row)
        if key in hits:
            groups.setdefault(key, []).append(row)
        party = (row['counterparty'] or '').strip()
        if party in relevant_parties:
            history_index.setdefault(party, []).append(row)
    route = scope.get('route', 'auto')
    if not route_allowed(store, route):
        raise ValueError('本账套未允许所选 AI 服务，请到设置中核对。')
    saved_scope = {**filters, 'review_accounts': accounts, 'profile': rules['profile'],
                   'preferred_provider': 'jev', 'route': route, 'question': question,
                   'include_history': include_history, 'include_parties': include_parties,
                   'uncovered': len(keys - hits - pending), 'conflicts': len(pending),
                   'origin': scope.get('origin', '当前筛选' if restricted else '全账专项科目'),
                   'data_revision': store.setting('data_revision', '0'),
                   'party_context_version': 1,
                   'party_hash': digest(parties)}
    hashes = []
    with store.db:
        batch = store.db.execute('INSERT INTO jev_batches(rule_id,model,scope_json,snapshot_hash) VALUES(?,?,?,?)',
            (version, rules['model'], encode(saved_scope), '')).lastrowid
        for number, (key, rows) in enumerate(groups.items(), 1):
            if cancelled is not None:
                check_cancelled(cancelled)
            active = [name for name in accounts if any(account_for(row, prefixes, available) == name for row in rows)]
            if question:
                active = ['本次提问']
            feature = {'decision_mode': 'prompt', 'facts': [], 'rule_categories': []}
            feature['review_accounts'] = active
            feature['check_ids'] = [t['id'] for t in rules['topics'] if t['account'] in active]
            history = []
            seen = set()
            # Exact same counterparty, 90-day window, same currency and amount.
            # These are candidate records, never a finding of capital withdrawal.
            if any(name in active for name in ('实收资本', '其他应收款', '其他应付款')):
                from datetime import date
                for row in rows:
                    if not row['counterparty'] or not row['entry_date']:
                        continue
                    try:
                        day = date.fromisoformat(row['entry_date'])
                    except ValueError:
                        continue
                    amount = max(abs(row['debit_cents']), abs(row['credit_cents']))
                    for previous in history_index.get(row['counterparty'].strip(), []):
                        if previous['id'] in seen or voucher_key(previous) == key or previous['currency'] != row['currency']:
                            continue
                        try:
                            distance = (date.fromisoformat(previous['entry_date']) - day).days
                        except (ValueError, TypeError):
                            continue
                        if abs(distance) <= 90 and amount and max(abs(previous['debit_cents']), abs(previous['credit_cents'])) == amount:
                            seen.add(previous['id'])
                            history.append({**send_fields(previous), 'day_offset': distance,
                                'match_basis': '往来单位文字、币种及分录金额相同；不代表实际资金流向或未清偿'})
            total = len(history)
            history = history[:20]
            feature['background'] = {'historical_transactions': history, 'history_candidates': total,
                'history_truncated': total > len(history),
                'limits': '未提供账龄及完整银行流水；历史为同名往来单位90日内同金额候选，不证明资金流转、未清偿或关联关系。不得自行推断长期挂账或抽逃出资。'}
            payloads = [send_fields(row) for row in rows]
            base = digest(['account-special-v1', payloads, parties, feature, version, rules])
            for index, (row, payload) in enumerate(zip(rows, payloads)):
                fp = fingerprint(row, payload)
                hashes.append(fp)
                store.db.execute('''INSERT INTO jev_results(batch_id,entry_id,voucher_key,local_json,input_json,fingerprint,cache_key,features_json,status,error)
                    VALUES(?,?,?,?,?,?,?,?,?,?)''', (batch, row['id'], key, encode(row), encode(payload), fp,
                    digest([base, index]), encode(feature), 'skipped' if closing_voucher(rows) else 'pending',
                    '结转损益凭证，未送 AI' if closing_voucher(rows) else ''))
            if progress and number % 100 == 0:
                progress(f'已整理 {number:,} 张专项凭证及完整分录')
        store.db.execute('UPDATE jev_batches SET snapshot_hash=? WHERE id=?',
                         (digest({'entries': hashes, 'scope': saved_scope}), batch))
    return batch


def snapshot_current(store, info, *, check_entries=True):
    from .jev_review import digest, fingerprint, send_fields
    scope = json.loads(info['scope_json'])
    if scope['data_revision'] != store.setting('data_revision', '0'):
        return False
    parties = (review_party_context(store.related_parties() if scope.get("include_parties", True) else []) if scope.get('party_context_version') == 1
               else role_grouped_names(store.related_parties()))
    if scope['party_hash'] != digest(parties):
        return False
    if not check_entries:
        return True
    rows = store.db.execute('''SELECT e.*,a.code,COALESCE(NULLIF(e.entry_name,''),a.name) AS name,s.sha256,s.original_path,s.sheet FROM jev_results r
        JOIN entries e ON e.id=r.entry_id JOIN accounts a ON a.key=e.account_key
        JOIN sources s ON s.id=e.source_id WHERE r.batch_id=? ORDER BY r.id''', (info['id'],)).fetchall()
    hashes = [fingerprint(row, send_fields(row)) for row in rows]
    return digest({'entries': hashes, 'scope': scope}) == info['snapshot_hash']
