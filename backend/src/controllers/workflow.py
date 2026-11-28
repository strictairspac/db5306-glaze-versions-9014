from fastapi import HTTPException

from starlette.responses import Response

from src.config.settings import engine
from src.models.tables import evidence
from src.services import bodies, workflow
from src.utils.encoding import canonical


def download(identity):
    with engine.connect() as conn:
        data = workflow.found(conn, evidence, identity)
        digests = bodies.digests_in(data['report'])
        available = bodies.load_bodies(conn, digests)
    if any(text is None for text in available.values()):
        raise HTTPException(409, '该证据的正文已经释放，无法导出')
    data['report'] = bodies.materialize_strict(data['report'], available)
    return Response(canonical(data), media_type='application/json', headers={
        'Content-Disposition': f'attachment; filename="evidence-{identity}.json"'})
