"""Test harness.

Runs against a real Postgres (docker-compose) for constraint/enum/RLS
fidelity. A dedicated `af3cache_test` database is dropped, recreated, and
migrated once per session; each test runs inside a transaction that is rolled
back, so tests are isolated and fast.

The DATABASE_URL env var is set BEFORE app modules import so the lru_cached
Settings pick up the test DSN.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import tempfile
from collections.abc import AsyncGenerator

import pytest

# Overridable so two suites can run at once without dropping each other's
# database (each session drops and recreates TEST_DB).
TEST_DB = os.environ.get("AF3_TEST_DB", "af3cache_test")
# Host/port of the docker-compose test Postgres. Overridable so the suite can
# run on a box where 5432 is already taken (e.g. the production VM, where the
# prod db is bound to 127.0.0.1:5432 with a different password):
#   docker run -d --name af3cache-test-pg -p 127.0.0.1:5433:5432 \
#     -e POSTGRES_USER=af3 -e POSTGRES_PASSWORD=af3 -e POSTGRES_DB=af3cache postgres:16
#   AF3_TEST_PG_PORT=5433 uv run pytest -q
_PG_HOST = os.environ.get("AF3_TEST_PG_HOST", "localhost")
_PG_PORT = os.environ.get("AF3_TEST_PG_PORT", "5432")
_ADMIN_DSN = f"postgresql://af3:af3@{_PG_HOST}:{_PG_PORT}/postgres"
TEST_DATABASE_URL = f"postgresql+asyncpg://af3:af3@{_PG_HOST}:{_PG_PORT}/{TEST_DB}"

# Access policy: the shipped auth.yaml.example, which is `enabled: false`
# (the pre-OIDC behaviour), so every pre-existing test runs unchanged. Tests
# of the policy itself install their own config with the `install_auth`
# fixture. Set at import time, BEFORE app.main is imported: the file is
# mandatory and create_app() refuses to start without it.
_AUTH_FILE = pathlib.Path(tempfile.mkdtemp()) / "auth.yaml"
_AUTH_FILE.write_text(
    (
        pathlib.Path(__file__).resolve().parent.parent
        / "deploy" / "jetstream2" / "auth.yaml.example"
    ).read_text()
)

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ.setdefault("API_KEYS", "test-key")
os.environ.setdefault("ADMIN_API_KEY", "admin-test-key")
os.environ.setdefault("TOKEN_ISSUER_IMPL", "stub")
os.environ.setdefault("OSDF_CLIENT_IMPL", "stub")
# /v1/stats caches its library counts in-process; every test has its own
# rolled-back data, so the suite runs with the cache off (tests/test_stats.py
# turns it on where the cache itself is under test).
os.environ.setdefault("STATS_CACHE_SECONDS", "0")
os.environ["AUTH_CONFIG_FILE"] = str(_AUTH_FILE)


async def _recreate_database() -> None:
    import asyncpg

    conn = await asyncpg.connect(_ADMIN_DSN)
    try:
        await conn.execute(
            f"select pg_terminate_backend(pid) from pg_stat_activity "
            f"where datname = '{TEST_DB}' and pid <> pg_backend_pid()"
        )
        await conn.execute(f'drop database if exists "{TEST_DB}"')
        await conn.execute(f'create database "{TEST_DB}"')
    finally:
        await conn.close()


def _run_migrations() -> None:
    from alembic import command
    from alembic.config import Config

    from app.core.config import get_settings

    get_settings.cache_clear()
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session", autouse=True)
def _migrated_db():
    asyncio.run(_recreate_database())
    _run_migrations()
    yield


@pytest.fixture
async def db_session() -> AsyncGenerator:
    """A session on a connection whose outer transaction is rolled back."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.db.base import make_engine

    engine = make_engine(TEST_DATABASE_URL)
    conn = await engine.connect()
    trans = await conn.begin()
    maker = async_sessionmaker(
        bind=conn, expire_on_commit=False, class_=AsyncSession,
        join_transaction_mode="create_savepoint",
    )
    session = maker()
    try:
        yield session
    finally:
        await session.close()
        await trans.rollback()
        await conn.close()
        await engine.dispose()


@pytest.fixture
async def client(db_session) -> AsyncGenerator:
    """ASGI client with the request session bound to the rolled-back db_session."""
    import httpx

    from app.db.session import get_session
    from app.main import app
    from app.services.deps import get_background_verifier

    async def _override():
        yield db_session

    app.dependency_overrides[get_session] = _override
    # Background upload verification runs INLINE in tests (awaited inside the
    # request) on the same rolled-back session, so a POST /complete's DB
    # outcome is observable right after the response. The real @lru_cache
    # verifier must never schedule a task here: each test has its own event
    # loop and a task left on a closed loop fails the suite via
    # filterwarnings=error.
    app.dependency_overrides[get_background_verifier] = lambda: _inline_verifier(
        db_session
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        yield c
    app.dependency_overrides.clear()


def _inline_verifier(db_session):
    """One BackgroundVerifier per test, memoised on the session so the route
    and the `inline_verifier` fixture see the same instance."""
    from contextlib import asynccontextmanager

    from app.services.upload_verifier import BackgroundVerifier

    v = getattr(db_session, "_af3_inline_verifier", None)
    if v is None:

        @asynccontextmanager
        async def _same_session():
            yield db_session  # never closed here: the db_session fixture owns it

        v = BackgroundVerifier(_same_session, inline=True)
        db_session._af3_inline_verifier = v
    return v


@pytest.fixture
def inline_verifier(client, db_session):
    """The inline BackgroundVerifier the `client` fixture installed, for tests
    that want to spy on / replace `submit`."""
    return _inline_verifier(db_session)


NS_ISSUER = "https://issuer.test/api/v1.0/issuer/ns/af3-msa-library"


@pytest.fixture
def namespaces_yaml(tmp_path):
    """Factory writing a namespaces.yaml plus fake key files under tmp_path.

    `_write(entries=None, *, min_headroom_pct=None, filename=...)` returns the
    file path. Entries default to the single live namespace; an entry may omit
    `private_key` to get a generated fake key, or set it to a path of its own.
    """
    import yaml

    def _key(name: str) -> str:
        k = tmp_path / f"{name}.pem"
        if not k.exists():
            k.write_text("-----BEGIN FAKE KEY-----\nnot-a-real-key\n-----END FAKE KEY-----\n")
        return str(k)

    def _write(entries=None, *, min_headroom_pct=None, filename="namespaces.yaml"):
        if entries is None:
            entries = [{"namespace": "af3-msa-library", "issuer": NS_ISSUER,
                        "capacity_tb": 50}]
        out = []
        for e in entries:
            e = dict(e)
            e.setdefault("private_key", _key(e["namespace"].replace("/", "_")))
            out.append(e)
        doc = {"namespaces": out}
        if min_headroom_pct is not None:
            doc["min_headroom_pct"] = min_headroom_pct
        path = tmp_path / filename
        path.write_text(yaml.safe_dump(doc, sort_keys=False))
        return path

    _write.key = _key
    return _write


@pytest.fixture
def registry_override(namespaces_yaml):
    """Install a NamespaceRegistry (built from `entries`) as the app's process
    registry + capacity gate for one test. Returns the registry."""
    from app.core.namespaces import load_namespaces
    from app.main import app
    from app.services.deps import get_capacity_gate, get_namespace_registry
    from app.services.namespace_capacity import NamespaceCapacityGate

    def _install(entries=None, *, min_headroom_pct=None, ttl_seconds=60):
        reg = load_namespaces(
            namespaces_yaml(entries, min_headroom_pct=min_headroom_pct), required=True
        )
        gate = NamespaceCapacityGate(reg, ttl_seconds)
        app.dependency_overrides[get_namespace_registry] = lambda: reg
        app.dependency_overrides[get_capacity_gate] = lambda: gate
        return reg

    yield _install
    app.dependency_overrides.pop(get_namespace_registry, None)
    app.dependency_overrides.pop(get_capacity_gate, None)


@pytest.fixture(autouse=True)
def _no_discovery_backoff(monkeypatch):
    """Tests flip the fake identity provider between down and up within one
    test; the real few-second pause after a failed discovery would make the
    recovery half fail. tests/test_oidc.py covers the pause itself."""
    import app.auth.oidc as oidc

    monkeypatch.setattr(oidc, "_DISCOVERY_RETRY_SECONDS", 0.0)


@pytest.fixture
def clock():
    from tests.fake_cilogon import FakeClock

    return FakeClock()


@pytest.fixture
def fake_cilogon(clock):
    from tests.fake_cilogon import FakeCILogon

    return FakeCILogon(clock)


@pytest.fixture
async def install_auth(fake_cilogon, clock):
    """Install an access policy on the app for one test.

    `install_auth(doc=None, **top)` builds a config from `doc` (default: the
    shipped example, enabled + enforce, pointed at the fake CILogon; keyword
    arguments replace top-level keys), binds it to the app's routes and puts
    it on `app.state.auth`. Returns the AuthRuntime. The previous runtime is
    restored afterwards. Time is the `clock` fixture; device-flow polling
    sleeps are skipped."""
    from app.auth.access import AuthRuntime
    from app.core.auth_config import parse_auth_config
    from app.main import app
    from tests.fake_cilogon import base_auth_doc

    previous = app.state.auth
    http = fake_cilogon.client()
    installed: list = []

    async def _no_sleep(seconds: float) -> None:
        clock.advance(seconds)

    def _install(doc: dict | None = None, **top):
        cfg = parse_auth_config(doc if doc is not None else base_auth_doc(**top))
        runtime = AuthRuntime(
            cfg, http=http, clock=clock, monotonic=clock, sleep=_no_sleep
        )
        runtime.bind(app)
        app.state.auth = runtime
        installed.append(runtime)
        return runtime

    yield _install
    app.state.auth = previous
    await http.aclose()
