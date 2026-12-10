from __future__ import annotations

import ast
import argparse
import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from starlette.middleware.sessions import SessionMiddleware

from app.config import BASE_DIR, Settings, settings
from app.web.routes import require_auth


@pytest.mark.parametrize("placeholder", ["", "change-me-please", "change-me-too"])
def test_generated_session_secret_persists_and_rejects_known_cookies(tmp_path, placeholder):
    config = Settings(_env_file=None, secret_key=placeholder, data_dir=str(tmp_path))
    key = config.session_secret_key
    assert len(key) >= 64
    assert key == Settings(
        _env_file=None, secret_key=placeholder, data_dir=str(tmp_path)
    ).session_secret_key
    assert (tmp_path / "session_secret.key").read_text(encoding="ascii") == key

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key=key, session_cookie="provod_session")

    @app.get("/private", dependencies=[Depends(require_auth)])
    def private():
        return {"ok": True}

    payload = base64.b64encode(json.dumps({"auth": True}).encode())
    with TestClient(app, follow_redirects=False) as client:
        for known_key in ("", "change-me-please", "change-me-too"):
            forged = TimestampSigner(known_key).sign(payload).decode()
            result = client.get("/private", headers={"Cookie": f"provod_session={forged}"})
            assert result.status_code == 303
            assert result.headers["location"] == "/login"
        valid = TimestampSigner(key).sign(payload).decode()
        assert client.get(
            "/private", headers={"Cookie": f"provod_session={valid}"}
        ).status_code == 200


def test_explicit_session_key_is_preserved_without_creating_files(tmp_path):
    config = Settings(_env_file=None, secret_key="explicit configured key", data_dir=str(tmp_path))
    assert config.session_secret_key == "explicit configured key"
    assert not list(tmp_path.iterdir())


def test_concurrent_starts_share_complete_private_key(tmp_path):
    def load(_):
        return Settings(_env_file=None, secret_key="", data_dir=str(tmp_path)).session_secret_key

    with ThreadPoolExecutor(max_workers=8) as pool:
        keys = list(pool.map(load, range(32)))
    assert len(set(keys)) == 1
    assert list(tmp_path.iterdir()) == [tmp_path / "session_secret.key"]
    if os.name != "nt":
        assert (tmp_path / "session_secret.key").stat().st_mode & 0o777 == 0o600


def test_corrupt_saved_session_key_does_not_fall_back_to_known_key(tmp_path):
    (tmp_path / "session_secret.key").write_text("", encoding="ascii")
    config = Settings(_env_file=None, secret_key="", data_dir=str(tmp_path))
    with pytest.raises(ValueError, match="ключ сессии"):
        _ = config.session_secret_key


@pytest.mark.parametrize("filename,function_name", [("run.py", "main"), ("start.py", "run_server")])
@pytest.mark.parametrize("trust_proxy", [False, True])
def test_server_entrypoints_honor_proxy_trust(monkeypatch, filename, function_name, trust_proxy):
    # Load only the entry function: importing start.py also installs packages,
    # starts the tunnel and builds the WSGI runtime.
    source = ast.parse((Path(BASE_DIR) / filename).read_text(encoding="utf-8"))
    node = next(item for item in source.body if isinstance(item, ast.FunctionDef) and item.name == function_name)
    namespace = {"os": SimpleNamespace(environ={}), "argparse": argparse}
    exec(compile(ast.Module(body=[node], type_ignores=[]), filename, "exec"), namespace)
    monkeypatch.setattr(settings, "trust_proxy", trust_proxy)
    monkeypatch.setattr("sys.argv", [filename])
    captured = {}
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: captured.update(kwargs))
    namespace[function_name]()

    app = FastAPI()

    @app.get("/")
    def connection(request: Request):
        return {"scheme": request.url.scheme, "host": request.client.host}

    config = uvicorn.Config(
        app,
        proxy_headers=captured["proxy_headers"],
        forwarded_allow_ips=captured["forwarded_allow_ips"],
    )
    config.load()
    with TestClient(config.loaded_app) as client:
        result = client.get("/", headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.7"})
    assert result.json() == (
        {"scheme": "https", "host": "203.0.113.7"}
        if trust_proxy else {"scheme": "http", "host": "testclient"}
    )
