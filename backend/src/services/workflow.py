import hashlib
import uuid

from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from src.config.settings import cache, engine
from src.constants.workflow import Status
from src.models.tables import audit, cases, evidence, runs
from src.services import bodies, domain
from src.utils.encoding import canonical
from src.utils.time import utc_time


def log(conn, actor, action, reference):
    conn.execute(audit.insert().values(actor=actor, action=action, reference=str(reference), created_at=utc_time()))


def recent(table):
    with engine.connect() as conn:
        # 不向前端暴露执行快照负载，正文引用只在服务端使用。
        columns = [column for column in table.c if column.name != 'input_payload']
        return [dict(row) for row in conn.execute(
            select(*columns).order_by(table.c.id.desc()).limit(100)).mappings()]


def found(conn, table, identity):
    row = conn.execute(select(table).where(table.c.id == identity)).mappings().first()
    if row is None:
        raise HTTPException(404, '找不到该记录')
    return dict(row)


def locked_case(conn, identity):
    row = conn.execute(bodies.locked(conn, select(cases).where(cases.c.id == identity))).mappings().first()
    if row is None:
        raise HTTPException(404, '找不到该记录')
    return dict(row)


def make_case(title, payload, actor):
    title = title.strip()
    if not title:
        raise HTTPException(422, '档案名称不能为空')
    try:
        if len(canonical(payload)) > 512 * 1024:
            raise ValueError('业务输入超过 512 KiB')
        if callable(getattr(domain, 'validate', None)):
            domain.validate(payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from None
    stored, mapping = bodies.shred_case_payload(payload)
    with engine.begin() as conn:
        body_ids = bodies.ensure_bodies(conn, mapping)
        case_id = conn.execute(cases.insert().values(slug=uuid.uuid4().hex, title=title, payload=stored,
                               author=actor, created_at=utc_time())).inserted_primary_key[0]
        # 档案只占自己的引用；正文与版次分开记。
        bodies.record_refs(conn, bodies.CASE, case_id, body_ids.values())
        log(conn, actor, 'create_case', case_id)
        # 接口仍按完整正文返回新建的档案；内部只存摘要引用。
        return bodies.materialize_strict(found(conn, cases, case_id), bodies.load_bodies(conn, mapping))


def enqueue(case_id, actor):
    with engine.begin() as conn:
        # 与撤档串行：撤档先提交则拒绝新建；入档先提交则执行快照已经拿到正文。
        case = locked_case(conn, case_id)
        if case['withdrawn_at'] is not None:
            raise HTTPException(409, '该档案已经撤档，不能新建预检')
        stored = case['payload']
        available = bodies.load_bodies(conn, bodies.digests_in(stored))
        if any(text is None for text in available.values()):
            raise HTTPException(409, '档案正文已经释放，无法建立执行快照')
        body_ids = bodies.ensure_bodies(conn, {
            digest: text for digest, text in available.items() if text is not None
        }).values()
        run_id = conn.execute(runs.insert().values(case_id=case_id, status=Status.QUEUED,
                              owner=actor, created_at=utc_time(), input_payload=stored)).inserted_primary_key[0]
        # 已排队的预检占住正文的引用，撤档也不会让它缺少正文。
        bodies.record_refs(conn, bodies.RUN, run_id, body_ids)
        log(conn, actor, 'enqueue', run_id)
        result = found(conn, runs, run_id)
        result.pop('input_payload', None)
    try:
        cache.lpush('worker:wake', 'queued')
        cache.ltrim('worker:wake', 0, 99)
    except Exception:
        # The durable database queue is polled even if Redis is temporarily unavailable.
        pass
    return result


def claim():
    ready = or_(runs.c.status == Status.QUEUED,
                and_(runs.c.status == Status.RUNNING, runs.c.started_at < utc_time(-600)))
    with engine.begin() as conn:
        run = conn.execute(select(runs.c.id, runs.c.case_id, runs.c.input_payload).where(ready)
                           .order_by(runs.c.id).limit(1).with_for_update(skip_locked=True)).first()
        if not run:
            return None
        token = str(uuid.uuid4())
        conn.execute(runs.update().where(runs.c.id == run.id).values(
            started_at=utc_time(), status=Status.RUNNING, attempt_token=token))
        stored = run.input_payload if run.input_payload is not None else found(conn, cases, run.case_id)['payload']
        payload = bodies.materialize_strict(stored, bodies.load_bodies(conn, bodies.digests_in(stored)))
        return run.id, token, payload


def finish(run_id, token, result=None, error=None):
    digest = hashlib.sha256(canonical(result)).hexdigest() if result is not None else None
    status = Status.FAILED if error else Status.COMPLETE
    with engine.begin() as conn:
        count = conn.execute(runs.update().where(runs.c.id == run_id,
                        runs.c.attempt_token == token, runs.c.status == Status.RUNNING)
                        .values(status=status, finished_at=utc_time(), error=error)).rowcount
        if not count:
            return
        if result is not None:
            stored, mapping = bodies.shred_report(result)
            body_ids = bodies.ensure_bodies(conn, mapping)
            evidence_id = conn.execute(evidence.insert().values(
                run_id=run_id, report=stored, digest=digest)).inserted_primary_key[0]
            # 证据占自己的引用；校验码按完整报告的规范化序列计算，去重不影响它。
            bodies.record_refs(conn, bodies.EVIDENCE, evidence_id, body_ids.values())
        # 执行快照的引用到完成即结束。
        bodies.drop_refs(conn, bodies.RUN, run_id)
        log(conn, 'worker', status.value, run_id)


def review(identity, note, actor):
    note = note.strip()
    if not note:
        raise HTTPException(422, '复核意见不能为空')
    with engine.begin() as conn:
        row = conn.execute(bodies.locked(conn, select(evidence)
                                         .where(evidence.c.id == identity))).mappings().first()
        if row is None:
            raise HTTPException(404, '找不到该记录')
        if row['withdrawn_at'] is not None:
            raise HTTPException(409, '该证据已经撤证，不能复核')
        count = conn.execute(evidence.update().where(evidence.c.id == identity, evidence.c.reviewed_at.is_(None))
                            .values(review_note=note, reviewer=actor, reviewed_at=utc_time())).rowcount
        if count != 1:
            raise HTTPException(409, '该证据已经复核')
        log(conn, actor, 'review', identity)
        return found(conn, evidence, identity)


def withdraw_case(identity, actor):
    with engine.begin() as conn:
        row = locked_case(conn, identity)
        if row['withdrawn_at'] is not None:
            raise HTTPException(409, '该档案已经撤档')
        conn.execute(cases.update().where(cases.c.id == identity, cases.c.withdrawn_at.is_(None))
                     .values(withdrawn_at=utc_time(), withdrawn_by=actor))
        bodies.drop_refs(conn, bodies.CASE, identity)
        log(conn, actor, 'withdraw_case', identity)
    # 撤档立即结束，不等待排队中的预检；它们各自持有自己的引用。
    released = bodies.release_orphan_bodies(engine)
    return {'withdrawn': identity, 'released': released}


def withdraw_evidence(identity, actor):
    with engine.begin() as conn:
        row = conn.execute(bodies.locked(conn, select(evidence)
                                         .where(evidence.c.id == identity))).mappings().first()
        if row is None:
            raise HTTPException(404, '找不到该记录')
        if row['withdrawn_at'] is not None:
            raise HTTPException(409, '该证据已经撤证')
        count = conn.execute(evidence.update().where(evidence.c.id == identity, evidence.c.withdrawn_at.is_(None))
                             .values(withdrawn_at=utc_time(), withdrawn_by=actor)).rowcount
        if count != 1:
            raise HTTPException(409, '该证据已经撤证')
        bodies.drop_refs(conn, bodies.EVIDENCE, identity)
        log(conn, actor, 'withdraw_evidence', identity)
    released = bodies.release_orphan_bodies(engine)
    return {'withdrawn': identity, 'released': released}


def storage():
    with engine.connect() as conn:
        return bodies.storage_report(conn)


def cleanup():
    """后台续做被中断的释放清理；幂等且可反复调用。"""
    return bodies.release_orphan_bodies(engine)


def list_cases():
    with engine.connect() as conn:
        rows = [dict(row) for row in conn.execute(select(cases).order_by(cases.c.id.desc()).limit(100)).mappings()]
        digests = set()
        for row in rows:
            digests |= bodies.digests_in(row['payload'])
        available = bodies.load_bodies(conn, digests)
    for row in rows:
        row['payload'] = bodies.materialize_or_keep(row['payload'], available)
    return rows


def list_evidence():
    with engine.connect() as conn:
        rows = [dict(row) for row in conn.execute(select(evidence).order_by(evidence.c.id.desc()).limit(100)).mappings()]
        digests = set()
        for row in rows:
            digests |= bodies.digests_in(row['report'])
        available = bodies.load_bodies(conn, digests)
    for row in rows:
        row['report'] = bodies.materialize_or_keep(row['report'], available)
    return rows
