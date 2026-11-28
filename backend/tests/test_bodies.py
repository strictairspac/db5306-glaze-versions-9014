"""正文去重、撤档/撤证、排队预检、释放与中断续做的还原测试。

运行：AUTH_KEY=test python -m pytest tests -q
"""

import hashlib

import pytest
from sqlalchemy import create_engine, func, select

from src.config.settings import cache
from src.models.tables import cases, ensure_schema, evidence, formula_bodies, formula_refs, runs
from src.services import bodies, workflow
from src.services.domain import SPEC, solve
from src.utils.encoding import canonical

WRITE_ROWS = [row for row in SPEC['sample']['versions'] if row['operation'] == '写入']
DISTINCT_RECIPES = len({row['recipe'] for row in WRITE_ROWS})


@pytest.fixture(autouse=True)
def schema_fresh(tmp_path, monkeypatch):
    test_engine = create_engine(f'sqlite:///{tmp_path / "test.db"}')
    ensure_schema(test_engine)
    monkeypatch.setattr(workflow, 'engine', test_engine)
    monkeypatch.setattr(cache, 'lpush', lambda *a, **k: None)
    monkeypatch.setattr(cache, 'ltrim', lambda *a, **k: None)
    yield test_engine


def _case(engine, payload, title='样例'):
    with engine.begin() as conn:
        return workflow.make_case(title, payload, 'operator')['id']


def _run(engine, payload):
    """完整走一遍：建档案 -> 入档 -> claim -> solve -> finish，返回执行与证据。"""
    case_id = _case(engine, payload)
    run = workflow.enqueue(case_id, 'operator')
    job = workflow.claim()
    assert job and job[0] == run['id']
    workflow.finish(job[0], job[1], result=solve(job[2], engine))
    with engine.connect() as conn:
        row = conn.execute(select(evidence).where(evidence.c.run_id == run['id'])).mappings().first()
    return run, dict(row)


def _stored_case(engine, identity):
    with engine.connect() as conn:
        return conn.execute(select(cases.c.payload).where(cases.c.id == identity)).scalar_one()


def test_identical_recipes_share_one_body(schema_fresh):
    first = _case(schema_fresh, SPEC['sample'])
    second = _case(schema_fresh, SPEC['sample'], '另一份档案')
    stored = _stored_case(schema_fresh, first)
    assert schema_fresh.connect().execute(select(func.count()).select_from(formula_bodies)).scalar_one() == DISTINCT_RECIPES
    # 一字段不差的正文只存一份；档案里是摘要引用，版次行数和顺序原样保留。
    assert [row['commit_seq'] for row in stored['versions']] == [row['commit_seq'] for row in SPEC['sample']['versions']]
    assert all(isinstance(row['recipe'], dict) for row in stored['versions'] if row['operation'] == '写入')
    assert len(stored['versions']) == len(SPEC['sample']['versions'])
    listed = [row for row in workflow.list_cases() if row['id'] in (first, second)]
    assert all(row['payload'] == SPEC['sample'] for row in listed)


def test_queued_run_survives_case_withdrawal_and_digest_is_stable(schema_fresh):
    case_id = _case(schema_fresh, SPEC['sample'])
    run = workflow.enqueue(case_id, 'operator')
    # 撤档不等待预检：已排队执行持有自己的正文引用。
    result = workflow.withdraw_case(case_id, 'operator')
    assert result['released'] == 0
    with schema_fresh.connect() as conn:
        assert conn.execute(select(func.count()).select_from(formula_bodies)
                            .where(formula_bodies.c.released_at.is_not(None))).scalar_one() == 0
    job = workflow.claim()
    assert job[0] == run['id']
    workflow.finish(job[0], job[1], result=solve(job[2], schema_fresh))
    with schema_fresh.connect() as conn:
        row = conn.execute(select(evidence).where(evidence.c.run_id == run['id'])).mappings().first()
    expected = hashlib.sha256(canonical(solve(SPEC['sample'], schema_fresh))).hexdigest()
    assert row['digest'] == expected
    restored = [item for item in workflow.list_evidence() if item['id'] == row['id']][0]['report']
    assert restored['metrics']['回收低水位'] == SPEC['expect']['回收低水位']
    assert restored['sections'] == solve(SPEC['sample'], schema_fresh)['sections']


def test_withdrawn_shared_bodies_release_only_when_unused(schema_fresh):
    _, ev = _run(schema_fresh, SPEC['sample'])
    result = workflow.withdraw_evidence(ev['id'], 'reviewer')
    assert result['released'] == 0  # 档案还在用同一份正文
    assert workflow.storage()['released'] == 0


def test_withdraw_case_releases_then_reuse_restores_same_rows(schema_fresh):
    case_id = _case(schema_fresh, SPEC['sample'])
    before = workflow.storage()
    assert before['total'] == DISTINCT_RECIPES and before['released'] == 0
    workflow.withdraw_case(case_id, 'operator')
    after = workflow.storage()
    assert after['released'] == DISTINCT_RECIPES and after['live'] == 0
    # 再入一份一字不差的档案：复用同一行正文并恢复内容，不新增份数。
    reuse = _case(schema_fresh, SPEC['sample'], '复刻')
    assert schema_fresh.connect().execute(select(func.count()).select_from(formula_bodies)).scalar_one() == DISTINCT_RECIPES
    assert workflow.storage()['live'] == DISTINCT_RECIPES
    assert _stored_case(schema_fresh, reuse)['versions'][0]['commit_seq'] == 10
    assert [row for row in workflow.list_cases() if row['id'] == reuse][0]['payload'] == SPEC['sample']


def test_shared_body_not_released_until_last_owner_withdraws(schema_fresh):
    first = _case(schema_fresh, SPEC['sample'], '甲')
    second = _case(schema_fresh, SPEC['sample'], '乙')
    workflow.withdraw_case(first, 'operator')
    assert workflow.storage()['released'] == 0
    workflow.withdraw_case(second, 'operator')
    assert workflow.storage()['released'] == DISTINCT_RECIPES


def test_interrupted_cleanup_resumes_without_releasing_new_reference(schema_fresh):
    first = _case(schema_fresh, SPEC['sample'], '甲')
    second = _case(schema_fresh, SPEC['sample'], '乙')
    for case_id in (first, second):
        with schema_fresh.begin() as conn:
            bodies.drop_refs(conn, bodies.CASE, case_id)
    # 模拟清理中断：先只释放 3 份，剩余留待续做。
    assert bodies.release_orphan_bodies(schema_fresh, limit=3) == 3
    assert workflow.storage()['released'] == 3
    # 并发入档又用上其中一份尚未释放的正文：加引用后不能被误删。
    text = next(row['recipe'] for row in WRITE_ROWS)
    digest = bodies.digest_of(text)
    with schema_fresh.begin() as conn:
        body_id = conn.execute(select(formula_bodies.c.id)
                               .where(formula_bodies.c.digest == digest)).scalar_one()
        bodies.record_refs(conn, bodies.CASE, 9999, [body_id])
    remaining = bodies.release_orphan_bodies(schema_fresh)
    assert remaining == DISTINCT_RECIPES - 3 - 1
    assert workflow.storage()['released'] == DISTINCT_RECIPES - 1
    with schema_fresh.connect() as conn:
        kept = conn.execute(select(formula_bodies.c.body).where(formula_bodies.c.id == body_id)).scalar_one()
    assert kept == text
    # 残留引用清掉后，下一次续做能接着释放，且重复调用安全。
    with schema_fresh.begin() as conn:
        bodies.drop_refs(conn, bodies.CASE, 9999)
    assert bodies.release_orphan_bodies(schema_fresh) == 1
    assert bodies.release_orphan_bodies(schema_fresh) == 0
    assert workflow.storage()['released'] == DISTINCT_RECIPES


def test_each_owner_records_one_ref_per_distinct_body(schema_fresh):
    case_id = _case(schema_fresh, SPEC['sample'])
    with schema_fresh.connect() as conn:
        refs = conn.execute(select(func.count()).select_from(formula_refs)
                            .where(formula_refs.c.owner_kind == bodies.CASE,
                                   formula_refs.c.owner_id == case_id)).scalar_one()
    assert refs == DISTINCT_RECIPES


def test_exported_report_digest_still_matches_original(schema_fresh):
    _, ev = _run(schema_fresh, SPEC['sample'])
    original = solve(SPEC['sample'], schema_fresh)
    stored_report = [item for item in workflow.list_evidence() if item['id'] == ev['id']][0]['report']
    # 去重只换了存放方式，读回的报告与第一次执行完全一致，校验码照旧。
    assert stored_report == original
    assert ev['digest'] == hashlib.sha256(canonical(original)).hexdigest()
    assert hashlib.sha256(canonical(stored_report)).hexdigest() == ev['digest']


def test_withdrawing_case_blocks_new_runs_but_keeps_queued_reference(schema_fresh):
    case_id = _case(schema_fresh, SPEC['sample'])
    workflow.withdraw_case(case_id, 'operator')
    with pytest.raises(Exception) as error:
        workflow.enqueue(case_id, 'operator')
    assert getattr(error.value, 'status_code', None) == 409
    # 撤档后再入一份一字不差的档案仍能用上同一份正文。
    again = _case(schema_fresh, SPEC['sample'], '复刻')
    run = workflow.enqueue(again, 'operator')
    assert run['status'] == 'queued'
    assert schema_fresh.connect().execute(
        select(func.count()).select_from(formula_bodies)
        .where(formula_bodies.c.released_at.is_(None))).scalar_one() == DISTINCT_RECIPES
