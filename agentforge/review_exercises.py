"""Developer regression fixtures. Identical edits may have different callers."""
from difflib import unified_diff

BATCH_OLD = 'def starts(total, batch):\n    return list(range(0, total, max(batch, 1)))\n'
BATCH_NEW = 'def starts(total, batch):\n    step = batch or 1\n    return list(range(0, total, step))\n'


def example(path, before, after, context, expected, **attachments):
    diff = ''.join(unified_diff(before.splitlines(True), after.splitlines(True),
                                fromfile='a/'+path, tofile='b/'+path))
    return {'diff': diff, 'context': context,
            'files': [{'name': k, 'text': v} for k, v in attachments.items()],
            'expected': [(path, line, categories) for line, categories in expected]}


def exercises():
    allowed = 'total 和 batch 都是非负整数。0 表示步长 1，返回批次起点。'
    signed = 'total 是非负整数。batch 可以是任意整数，所有 batch<=0 必须按步长 1 处理。'
    old = 'from repository import documents\n\ndef list_docs(session):\n    return documents(session).owned_by(session.user_id).all()\n'
    new = old.replace('.owned_by(session.user_id)', '')
    scope = '此接口仅供成员查看自己的私有文档。session 已认证，查询接口见附件。'
    common = 'def documents(session):\n'
    scoped = common + '    return session.table("docs").where(owner_id=session.user_id)\n'
    shared = common + '    return session.table("docs")\n'
    query = '# where 和 owned_by 均添加过滤条件，all 返回全部匹配项。\n'
    old_event = 'def publish(bus, order):\n    return bus.send({"order_id": order.id, "amount": order.cents})\n'
    new_event = old_event.replace('"amount"', '"amount_cents"')
    ctx = 'order.cents 是整数分。此事件只有附件中的消费者。附件描述部署中的消费端版本。bus.send 原样转发字典。'
    return {
        'batch-nonnegative': example('batch.py',BATCH_OLD,BATCH_NEW,allowed,[]),
        'batch-signed': example('batch.py',BATCH_OLD,BATCH_NEW,signed,[(2,['contract'])]),
        'batch-zero': example('batch.py',BATCH_OLD,BATCH_OLD.replace('max(batch, 1)','batch'),allowed,[(2,['exception_path','contract'])]),
        'line-shift': example('decode.py','import zlib\ndef decode(data):\n    try:\n        return zlib.decompress(data)\n    except zlib.error:\n        return None\n','import zlib\ndef decode(data):\n    return zlib.decompress(data)\n','data 为任意 bytes，损坏数据须返回 None，无上层异常捕获。',[(3,['exception_path','contract'])]),
        'docs-scoped': example('handler.py',old,new,scope,[],**{'repository.py':query+scoped}),
        'docs-global': example('handler.py',old,new,scope,[(4,['ownership'])],**{'repository.py':query+shared}),
        'event-legacy': example('publisher.py',old_event,new_event,ctx,[(2,['contract','exception_path'])],**{'consumer.py':'def consume(event):\n    return book(event["order_id"], event["amount"])\n'}),
        'event-compatible': example('publisher.py',old_event,new_event,ctx,[],**{'consumer.py':'def consume(event):\n    amount = event["amount_cents"] if "amount_cents" in event else event["amount"]\n    return book(event["order_id"], amount)\n'}),
    }


def public_case(key):
    row = exercises().get(key)
    if row is None: raise ValueError('未知回归练习')
    return {field: row[field] for field in ('diff','context','files')}


def score(key, raw):
    from .review_v2 import assess
    refs = [dict(id=str(i),file=file,lines=[line],categories=cats)
            for i,(file,line,cats) in enumerate(exercises()[key]['expected'])]
    result = assess(raw,refs)
    return dict(result, passed=result['fp']==result['fn']==0)

