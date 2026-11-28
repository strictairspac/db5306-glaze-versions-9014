from sqlalchemy import (JSON, Column, ForeignKey, Integer, MetaData, String,
                        Table, Text, UniqueConstraint, inspect, text)

schema = MetaData()
users = Table('accounts', schema,
    Column('id', Integer, primary_key=True),
    Column('username', String(40), nullable=False, unique=True),
    Column('password_hash', String(200), nullable=False),
    Column('role', String(20), nullable=False))
cases = Table('business_cases', schema,
    Column('id', Integer, primary_key=True),
    Column('slug', String(64), nullable=False, unique=True),
    Column('title', String(120), nullable=False),
    Column('payload', JSON, nullable=False),
    Column('author', String(40), nullable=False),
    Column('created_at', String(32), nullable=False),
    Column('withdrawn_at', String(32)),
    Column('withdrawn_by', String(40)))
runs = Table('business_runs', schema,
    Column('id', Integer, primary_key=True),
    Column('case_id', ForeignKey('business_cases.id'), nullable=False, index=True),
    Column('status', String(20), nullable=False, index=True),
    Column('owner', String(40), nullable=False),
    Column('attempt_token', String(36)),
    Column('started_at', String(32)),
    Column('finished_at', String(32)),
    Column('created_at', String(32), nullable=False),
    Column('error', Text),
    Column('input_payload', JSON))
evidence = Table('business_evidence', schema,
    Column('id', Integer, primary_key=True),
    Column('run_id', ForeignKey('business_runs.id'), nullable=False, unique=True),
    Column('report', JSON, nullable=False),
    Column('digest', String(64), nullable=False),
    Column('reviewer', String(40)),
    Column('review_note', String(500)),
    Column('reviewed_at', String(32)),
    Column('withdrawn_at', String(32)),
    Column('withdrawn_by', String(40)))
audit = Table('audit_events', schema,
    Column('id', Integer, primary_key=True),
    Column('actor', String(40), nullable=False),
    Column('action', String(32), nullable=False),
    Column('reference', String(50), nullable=False),
    Column('created_at', String(32), nullable=False))

# 一字不差的釉方正文只保存一份；版次本身仍记在各自档案/证据里。
formula_bodies = Table('formula_bodies', schema,
    Column('id', Integer, primary_key=True),
    Column('digest', String(64), nullable=False, unique=True),
    Column('body', Text),
    Column('body_size', Integer, nullable=False, default=0),
    Column('created_at', String(32), nullable=False),
    Column('released_at', String(32)))
# 每份档案、执行、证据对正文的占用；撤档或撤证时删除对应占用。
formula_refs = Table('formula_refs', schema,
    Column('id', Integer, primary_key=True),
    Column('body_id', ForeignKey('formula_bodies.id'), nullable=False, index=True),
    Column('owner_kind', String(16), nullable=False, index=True),
    Column('owner_id', Integer, nullable=False),
    UniqueConstraint('body_id', 'owner_kind', 'owner_id', name='uq_formula_ref_owner'))


def ensure_schema(engine):
    """初始结构加上后续可空列。重复调用安全，便于中断后重新启动。"""
    schema.create_all(engine)
    additions = {
        'business_cases': [('withdrawn_at', 'VARCHAR(32)'), ('withdrawn_by', 'VARCHAR(40)')],
        'business_evidence': [('withdrawn_at', 'VARCHAR(32)'), ('withdrawn_by', 'VARCHAR(40)')],
        'business_runs': [('input_payload', 'JSON')],
    }
    inspector = inspect(engine)
    for table_name, columns in additions.items():
        existing = {column['name'] for column in inspector.get_columns(table_name)}
        for column_name, definition in columns:
            if column_name in existing:
                continue
            with engine.begin() as conn:
                conn.execute(text(f'ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}'))
            existing.add(column_name)
