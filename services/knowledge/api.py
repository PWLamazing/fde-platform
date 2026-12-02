"""Loopback P7 prototype. The server account owns the index and document directories."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .operator import _unique, load_config, run_authenticated
from .service import Conflict, Denied, KnowledgeStore, StaleEvidence


Project = Annotated[int, Field(gt=0, lt=2**63)]
ObjectId = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]


class Command(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class Ask(Command):
    command: Literal['ask']
    project: Project
    question: str = Field(min_length=1, max_length=2000)


class Replay(Command):
    command: Literal['replay']
    answer_id: ObjectId


class Queue(Command):
    command: Literal['queue']
    project: Project


class Enqueue(Command):
    command: Literal['enqueue']
    project: Project
    answer_id: ObjectId


class Decide(Command):
    command: Literal['decide']
    project: Project
    decision_id: ObjectId
    version: int = Field(gt=0)
    decision: Literal['confirm', 'reject']
    text: str = Field(min_length=1, max_length=4000)


COMMAND = TypeAdapter(Annotated[Ask | Replay | Queue | Enqueue | Decide, Field(discriminator='command')])
MAX_BODY = 32*1024


def _response(value, status=200, **headers):
    return JSONResponse(value, status_code=status, headers={
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
        **headers,
    })


def create_app(config, *, container_loopback=False, managed_product=False):
    cfg = load_config(config, allow_empty=managed_product)

    @asynccontextmanager
    async def lifespan(_app):
        _, database, projects, roots = cfg
        await run_in_threadpool(KnowledgeStore, database, roots=roots, authorization=lambda *_: 0,
                                project_roots={pid: project['roots'] for pid, project in projects.items()})
        yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    if container_loopback:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])

    @app.get('/health')
    def health():
        return _response({'status':'ok','mode':'p7-loopback-prototype'})

    @app.post('/v1/commands')
    async def command(request: Request):
        auth = request.headers.getlist('authorization')
        if len(auth) != 1 or not auth[0].startswith('Bearer ') or not 8 <= len(auth[0]) <= 4103:
            return _response({'error':'GitLab Bearer credential required'}, 401, **{'WWW-Authenticate':'Bearer'})
        if (request.headers.get('origin') or request.headers.get('content-encoding')
                or request.headers.get('content-type','').partition(';')[0].strip().lower() != 'application/json'):
            return _response({'error':'JSON command transport required'}, 400)
        try:
            body = bytearray()
            async with asyncio.timeout(10):
                async for chunk in request.stream():
                    if len(body)+len(chunk) > MAX_BODY:
                        return _response({'error':'command exceeds size limit'}, 413)
                    body.extend(chunk)
            args = COMMAND.validate_python(json.loads(body, object_pairs_hook=_unique))
            active = load_config(config, allow_empty=True) if managed_product else cfg
            result = await run_in_threadpool(run_authenticated, *active, auth[0][7:], args)
        except Denied:
            return _response({'error':'current GitLab or document access denied'}, 403)
        except (StaleEvidence, Conflict):
            return _response({'error':'document or decision state changed'}, 409)
        except (ValueError, TypeError):
            return _response({'error':'invalid knowledge command'}, 400)
        except TimeoutError:
            return _response({'error':'command body timed out'}, 408)
        except (OSError, sqlite3.Error):
            return _response({'error':'knowledge store unavailable'}, 503)
        return _response(result)

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--port', type=int, default=18107)
    parser.add_argument('--container-loopback', action='store_true',
                        help='bind inside a container with a host loopback-only port mapping')
    args = parser.parse_args()
    app = create_app(args.config, container_loopback=args.container_loopback,
                     managed_product=os.getenv('FDE_PRODUCT_MODE') == '1')
    uvicorn.run(app, host='0.0.0.0' if args.container_loopback else '127.0.0.1',
                port=args.port, access_log=False, proxy_headers=False)


if __name__ == '__main__':
    main()
