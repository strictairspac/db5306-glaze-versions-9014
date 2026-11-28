"""一字不差的釉方正文按内容摘要共用一份，各档案、执行与证据只记引用。

正文在 `formula_bodies` 中一行一份正文；`formula_refs` 记录每个占用者。
释放只清空正文内容并留下去重摘要；之后若再次入档，会在原行上恢复正文。
"""

import hashlib
from copy import deepcopy

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.models.tables import formula_bodies as bodies
from src.models.tables import formula_refs as refs
from src.utils.time import utc_time

REF_KEY = '$body'
RELEASED_TEXT = '〔正文已释放〕'
CASE = 'case'
RUN = 'run'
EVIDENCE = 'evidence'
RECIPE_LABEL = '釉料配方'


class BodyReleased(RuntimeError):
    """试图读取一份已经被释放的正文。"""


def digest_of(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def locked(conn, statement):
    """按数据库能力加行锁；SQLite 没有行锁，测试时按单事务串行即可。"""
    return statement if conn.dialect.name == 'sqlite' else statement.with_for_update()


def collect_case_bodies(payload):
    """取出档案中所有写入行的一字不差正文，返回 摘要 -> 正文。"""
    mapping = {}
    versions = payload.get('versions') if isinstance(payload, dict) else None
    if not isinstance(versions, list):
        return mapping
    for row in versions:
        if not isinstance(row, dict) or row.get('operation') != '写入':
            continue
        recipe = row.get('recipe')
        if isinstance(recipe, str) and recipe.strip():
            mapping[digest_of(recipe)] = recipe
    return mapping


def shred_case_payload(payload):
    """把档案里的配方正文替换成摘要引用，返回 引用后的负载 与 摘要 -> 正文。"""
    shredded = deepcopy(payload)
    mapping = collect_case_bodies(shredded)
    versions = shredded.get('versions') if isinstance(shredded, dict) else None
    if isinstance(versions, list):
        for row in versions:
            if not isinstance(row, dict) or row.get('operation') != '写入':
                continue
            recipe = row.get('recipe')
            if isinstance(recipe, str) and recipe.strip():
                row['recipe'] = {REF_KEY: digest_of(recipe)}
    return shredded, mapping


def digests_in(value):
    """递归收集负载里的正文摘要引用。"""
    found = set()

    def walk(item):
        if isinstance(item, dict):
            if len(item) == 1 and REF_KEY in item and isinstance(item[REF_KEY], str):
                found.add(item[REF_KEY])
                return
            for child in item.values():
                walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return found


def shred_report(report):
    """把证据报告中的「釉料配方」替换成摘要引用，返回 引用后的报告 与 摘要 -> 正文。"""
    shredded = deepcopy(report)
    mapping = {}

    def walk(item):
        if isinstance(item, dict):
            for key, value in item.items():
                if key == RECIPE_LABEL and isinstance(value, str) and value.strip():
                    digest = digest_of(value)
                    mapping[digest] = value
                    item[key] = {REF_KEY: digest}
                else:
                    walk(value)
        elif isinstance(item, list):
            for value in item:
                walk(value)

    walk(shredded)
    return shredded, mapping


def materialize(value, loader):
    """用 loader(摘要) 把引用还原成正文；loader 自行决定缺失正文时的行为。"""
    if isinstance(value, dict):
        if len(value) == 1 and REF_KEY in value and isinstance(value[REF_KEY], str):
            return loader(value[REF_KEY])
        return {key: materialize(item, loader) for key, item in value.items()}
    if isinstance(value, list):
        return [materialize(item, loader) for item in value]
    return value


def load_bodies(conn, digests):
    """批量读取正文，返回 摘要 -> 正文；已释放或不存在时为 None。"""
    result = {digest: None for digest in digests}
    if not result:
        return result
    rows = conn.execute(select(bodies.c.digest, bodies.c.body)
                        .where(bodies.c.digest.in_(result))).mappings()
    for row in rows:
        result[row['digest']] = row['body']
    return result


def materialize_or_keep(value, available):
    def loader(digest):
        text = available.get(digest)
        return text if text is not None else RELEASED_TEXT

    return materialize(value, loader)


def materialize_strict(value, available):
    def loader(digest):
        text = available.get(digest)
        if text is None:
            raise BodyReleased('正文已经释放，无法还原')
        return text

    return materialize(value, loader)


def ensure_body(conn, text):
    """确保正文存在且未被释放；若已释放则就地恢复，返回正文行编号。

    新正文用数据库 upsert 插入：并发入档同一份正文时由唯一索引收敛到一行，
    不会因为「先查后插」在唯一索引间隙上互相等待。
    """
    digest = digest_of(text)
    size = len(text.encode('utf-8'))
    values = {'digest': digest, 'body': text, 'body_size': size,
              'created_at': utc_time(), 'released_at': None}
    if conn.dialect.name == 'mysql':
        statement = mysql_insert(bodies).values(**values)
        conn.execute(statement.on_duplicate_key_update(
            body=statement.inserted.body, body_size=statement.inserted.body_size,
            released_at=None))
    elif conn.dialect.name == 'postgresql':
        statement = postgres_insert(bodies).values(**values)
        conn.execute(statement.on_conflict_do_update(
            index_elements=[bodies.c.digest],
            set_={'body': statement.excluded.body, 'body_size': statement.excluded.body_size,
                  'released_at': None}))
    else:
        statement = sqlite_insert(bodies).values(**values)
        conn.execute(statement.on_conflict_do_update(
            index_elements=[bodies.c.digest],
            set_={'body': statement.excluded.body, 'body_size': statement.excluded.body_size,
                  'released_at': None}))
    row = conn.execute(select(bodies.c.id).where(bodies.c.digest == digest)).scalar_one()
    # 已被并发释放的正文在击穿到这里之前不会出现，这里只做一次幂等恢复。
    conn.execute(update(bodies).where(bodies.c.id == row, bodies.c.released_at.is_not(None))
                 .values(body=text, body_size=size, released_at=None))
    return row


def ensure_bodies(conn, mapping):
    """按摘要排序依次加锁，避免并发入档时锁顺序反转。"""
    return {digest: ensure_body(conn, mapping[digest]) for digest in sorted(mapping)}


def record_refs(conn, owner_kind, owner_id, body_ids):
    for body_id in sorted(set(body_ids)):
        conn.execute(refs.insert().values(body_id=body_id, owner_kind=owner_kind, owner_id=owner_id))


def drop_refs(conn, owner_kind, owner_id):
    conn.execute(delete(refs).where(refs.c.owner_kind == owner_kind, refs.c.owner_id == owner_id))


def refs_of(conn, digest):
    row = conn.execute(select(bodies.c.id).where(bodies.c.digest == digest)).mappings().first()
    if row is None:
        return 0
    return conn.execute(select(func.count()).select_from(refs)
                        .where(refs.c.body_id == row['id'])).scalar_one()


def release_orphan_bodies(engine, limit=500):
    """逐份释放没有引用的正文。每份正文单独提交，清理中断后重跑即可续上。"""
    released = 0
    attempts = 0
    while released < limit and attempts < limit * 4:
        attempts += 1
        with engine.begin() as conn:
            orphan = ~exists(select(refs.c.id).where(refs.c.body_id == bodies.c.id))
            candidate = conn.execute(select(bodies.c.id)
                                     .where(bodies.c.released_at.is_(None), orphan)
                                     .order_by(bodies.c.id).limit(1)).scalar_one_or_none()
            if candidate is None:
                break
            # 与并发入档共用正文行锁：入档先加引用则跳过；释放先提交则入档会恢复正文。
            row = conn.execute(locked(conn, select(bodies.c.id, bodies.c.released_at)
                                      .where(bodies.c.id == candidate))).mappings().first()
            if row is None or row['released_at'] is not None:
                continue
            has_ref = conn.execute(locked(conn, select(refs.c.id)
                                         .where(refs.c.body_id == candidate).limit(1))).first()
            if has_ref is not None:
                continue
            conn.execute(update(bodies).where(
                bodies.c.id == candidate, bodies.c.released_at.is_(None))
                .values(body=None, released_at=utc_time()))
            released += 1
    return released


def storage_report(conn):
    total = conn.execute(select(func.count()).select_from(bodies)).scalar_one()
    released = conn.execute(select(func.count()).select_from(bodies)
                            .where(bodies.c.released_at.is_not(None))).scalar_one()
    live = total - released
    released_bytes = conn.execute(select(func.coalesce(func.sum(bodies.c.body_size), 0))
                                  .where(bodies.c.released_at.is_not(None))).scalar_one()
    live_bytes = conn.execute(select(func.coalesce(func.sum(bodies.c.body_size), 0))
                              .where(bodies.c.released_at.is_(None))).scalar_one()
    ref_count = conn.execute(select(func.count()).select_from(refs)).scalar_one()
    rows = conn.execute(
        select(bodies.c.id, bodies.c.digest, bodies.c.body_size, bodies.c.created_at,
               bodies.c.released_at,
               select(func.count()).select_from(refs).where(refs.c.body_id == bodies.c.id)
               .scalar_subquery().label('ref_count'))
        .order_by(bodies.c.id.desc()).limit(200)).mappings().all()
    body_rows = [{
        'id': row['id'],
        'digest': row['digest'],
        'size': row['body_size'],
        'state': '已释放' if row['released_at'] is not None else '在用',
        'refs': row['ref_count'],
        'created_at': row['created_at'],
        'released_at': row['released_at'],
    } for row in rows]
    return {
        'total': total,
        'live': live,
        'released': released,
        'released_bytes': released_bytes,
        'live_bytes': live_bytes,
        'refs': ref_count,
        'metrics': {
            '正文份数': total,
            '在用正文': live,
            '已释放正文': released,
            '已释放字节': released_bytes,
            '在用字节': live_bytes,
            '引用总数': ref_count,
        },
        'bodies': body_rows,
    }
