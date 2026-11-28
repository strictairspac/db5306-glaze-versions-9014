from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from src.config.settings import IS_MYSQL, engine
from src.constants.workflow import Role
from src.models.tables import cases, ensure_schema, users
from src.services import bodies
from src.services.domain import SPEC
from src.services.security import hash_password
from src.utils.time import utc_time


def keep_existing(conn, table, key, values):
    if IS_MYSQL:
        statement = mysql_insert(table).values(**values).on_duplicate_key_update(id=table.c.id)
    else:
        statement = postgres_insert(table).values(**values).on_conflict_do_nothing(index_elements=[key])
    conn.execute(statement)


def seed():
    with engine.begin() as conn:
        for role in Role:
            keep_existing(conn, users, 'username', {'username': role.value, 'role': role.value,
                'password_hash': hash_password('Demo-Walkthrough-2026')})
        if conn.execute(select(cases.c.id).where(cases.c.slug == 'demo')).first() is None:
            stored, mapping = bodies.shred_case_payload(SPEC['sample'])
            body_ids = bodies.ensure_bodies(conn, mapping)
            case_id = conn.execute(cases.insert().values(slug='demo', title=SPEC['name'],
                                  payload=stored, author='demo', created_at=utc_time())).inserted_primary_key[0]
            bodies.record_refs(conn, bodies.CASE, case_id, body_ids.values())
        return {table.name: conn.execute(select(func.count()).select_from(table)).scalar_one()
                for table in (users, cases)}


if __name__ == '__main__':
    ensure_schema(engine)
    print(seed())
