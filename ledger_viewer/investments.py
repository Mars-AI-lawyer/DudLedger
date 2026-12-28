"""Explicit one-level lookups. No accounting data or credentials in the project."""

import hashlib
import http.client
import json
import time
from urllib.parse import urlencode

from .deepseek_mapping import _ca_context

YUAN = '元典'
QCC = '企查查'
LIMIT = 20


def credentials(provider, values=None):
    import keyring

    if provider not in (YUAN, QCC):
        raise ValueError('未知服务')
    service = 'DudLedger.Investment.' + provider
    if values is not None:
        if not all(v.strip() for v in values):
            raise ValueError('请完整填写密钥')
        keyring.set_password(service, 'credentials', json.dumps(values))
        return
    raw = keyring.get_password(service, 'credentials')
    if not raw:
        raise ValueError('请先设置' + provider + '密钥并确认接口授权')
    return json.loads(raw)


def request(provider, values, identifier, page, search=False):
    if provider == YUAN:
        host = 'open.chineselaw.com'
        path = '/open/rh_enterpriseSearch' if search else '/open/rh_enterpriseOutInvest'
        params = {'name': identifier} if search else dict(identifier, pageNo=page)
        headers = {'X-API-Key': values[0]}
    else:
        host, path = 'api.qichacha.com', '/InvestmentCheck/GetList'
        key, secret = values
        stamp = str(int(time.time()))
        token = hashlib.md5((key + stamp + secret).encode()).hexdigest().upper()
        headers = {'Token': token, 'Timespan': stamp}
        params = dict(key=key, searchKey=identifier, pageIndex=page, pageSize=20)
    connection = http.client.HTTPSConnection(host, timeout=15, context=_ca_context())
    try:
        connection.request('GET', path + '?' + urlencode(params), headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError
        payload = json.loads(response.read(8_000_000))
        if provider == YUAN:
            if str(payload.get('code')) != '200':
                raise ValueError
            return payload['data']
        if str(payload.get('Status')) != '200':
            raise ValueError
        result = payload['Result']
        return dict(result, paging=payload.get('Paging') or result.get('Paging') or {})
    except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError, AttributeError):
        raise ValueError('查询未完成，请检查网络、密钥、接口授权及额度') from None
    finally:
        connection.close()


def fetch(provider, values, identifier, stop, progress, *, call=request, limit=LIMIT):
    candidates, known, complete, error = [], set(), False, ''
    pages = 0
    total = None
    for page in range(1, min(limit, LIMIT) + 1):
        if stop.is_set():
            error = '已取消'
            break
        progress(f'{provider} · 正在读取第 {page} 页')
        try:
            data = call(provider, values, identifier, page)
            if provider == YUAN:
                items = data['list']
                if int(data['pageNo']) != page or type(data['hasMore']) is not bool:
                    raise ValueError
                more = data['hasMore']
                count = int(data['total'])
            else:
                items = data['Data']
                paging = data.get('paging', {})
                if int(paging.get('PageIndex', page)) != page:
                    raise ValueError
                count = int(paging['TotalRecords']) if 'TotalRecords' in paging else None
                more = page * 20 < count if count is not None else len(items) == 20
            if not isinstance(items, list) or (not items and more) or (page > 1 and total != count):
                raise ValueError
            total = count
            block = []
            for item in items:
                name = (item.get('被投资企业名称') or item.get('Name') or '').strip()
                code = (item.get('统一社会信用代码') or item.get('CreditCode') or '').strip().upper()
                key = code or item.get('KeyNo') or name
                if not name or key in known:
                    raise ValueError
                known.add(key)
                block.append(
                    dict(
                        name=name,
                        code=code,
                        ratio=str(item.get('出资比例', item.get('FundedRatio', ''))),
                        external=item.get('KeyNo') or item.get('id') or '',
                    )
                )
            candidates.extend(block)
            pages += 1
            if not more:
                if total is not None and total != len(candidates):
                    raise ValueError
                complete = True
                break
        except (ValueError, KeyError, TypeError, AttributeError, OSError):
            error = '分页或授权失败，请核对权限、额度和返回内容'
            break
    return dict(
        rows=candidates, pages=pages, complete=complete, error=error or ('' if complete else '达到查询上限')
    )


def changes(project, parent, provider, result):
    prior = {e['child']: e for e in project.edges if e['parent'] == parent and e['source'] == provider}
    codes = {v['code']: k for k, v in project.companies.items() if v['code']}
    ids = {e['external']: e['child'] for e in project.edges if e['source'] == provider and e.get('external')}
    for row in result['rows']:
        cid = codes.get(row['code']) or ids.get(row['external'])
        # Some providers return no identifier for the investee. Reuse only an
        # already confirmed provider observation on this edge, never a bare name.
        if not cid and not row['code'] and not row['external']:
            known = [k for k, e in prior.items() if e.get('original') == row['name']]
            if len(known) == 1:
                cid = known[0]
        old = prior.pop(cid, None)
        if (
            old
            and old['ratio'] == row['ratio']
            and old.get('original', project.companies[cid]['name']) == row['name']
        ):
            continue
        yield dict(row, cid=cid, change=('比例或名称变更 · 原 ' + old['ratio'] if old else '新增'))
    if result['complete']:
        for cid, old in prior.items():
            yield dict(project.companies[cid], cid=cid, ratio=old['ratio'], change='本次未见，保留待核')
