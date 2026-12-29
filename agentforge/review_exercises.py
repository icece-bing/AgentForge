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


def event_exercises():
    """Each pair differs only in deployed code. Never send IDs or labels to the reviewer."""
    cases = {}
    def pair(prefix, before, after, context, versions, *, broken, categories=("contract",), shared=None):
        for tag, files in zip(("a", "b"), versions, strict=True):
            expected = [(2, list(categories))] if tag == broken else []
            cases[f"{prefix}-{tag}"] = example(
                "publisher.py", "def publish(x):\n    return " + before + "\n",
                "def publish(x):\n    return " + after + "\n",
                context + " 发布返回的字典原样传给附件中的 consume。仅考虑附件所示部署路径。",
                expected, **(shared or {}), **files)

    pair("unit", '{"amount_cents": x}', '{"amount_micros": x * 10000}',
         "x 是非负整数分，1 元等于 100 分或 1000000 微元。consume 返回整数分，不允许舍入误差。",
         [{"units.py": 'DIVISORS = {"amount_cents": 1, "amount_micros": 10_000}\n'},
          {"units.py": 'DIVISORS = {"amount_cents": 1, "amount_micros": 1_000}\n'}],
         broken="b", shared={"consumer.py":
             'from units import DIVISORS\n\ndef consume(event):\n'
             '    for key, scale in DIVISORS.items():\n'
             '        if key in event:\n            return event[key] // scale\n'
             '    return 0\n'})

    dual = '{"gross_cents": 500, "net": x, "net_cents": x}'
    fallback = 'event.get("net", event["gross_cents"])'
    pair("net", dual, '{"gross_cents": 500, "net_cents": x}',
         "原价固定 500 分，折后实付 x 为 0 到 500 的任意整数分，consume 必须返回实付分数。",
         [{"consumer.py": 'def consume(event):\n    return event.get("net_cents") or ' + fallback + '\n'},
          {"consumer.py": 'def consume(event):\n    return event.get("net_cents", ' + fallback + ')\n'}],
         broken="a")

    def receiver(predicate):
        return {"consumer.py":
                'def consume(event):\n'
                '    attrs = {k: v for k, v in event.items() if v is not None}\n'
                '    if ' + predicate + ':\n        return "retry"\n'
                '    return "new"\n'}
    pair("retry", '{"id": x}', '{"id": x, "retry": False}',
         "此发布器只发送首次投递，x 是非空订单编号。consume 的路由结果必须为 new。重试由别的发布器产生。",
         [receiver('"retry" in attrs'), receiver('attrs.get("retry", False)')], broken="a")

    def routing(zone):
        return {"dispatch.py":
                'from handlers import legacy_bridge, current\n\n'
                'def consume(event):\n'
                '    handler = legacy_bridge if event["zone"] == "' + zone + '" else current\n'
                '    return handler(event)\n'}
    pair("route", '{"zone": x[0], "acct": x[1]}', '{"zone": x[0], "account_id": x[1]}',
         "x 为 (区域, 账户编号)，区域只可能是 east 或 west，编号为非空字符串。dispatch.consume 必须返回编号，无上层异常处理。",
         [routing("north"), routing("west")], broken="b", categories=("contract", "exception_path"),
         shared={"handlers.py":
                 'def legacy_bridge(event):\n    return event.get("account_id", event["acct"])\n\n'
                 'def current(event):\n    return event["account_id"] if "account_id" in event else event["acct"]\n'})
    return cases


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
        **event_exercises(),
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

