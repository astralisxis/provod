#!/usr/bin/env python
"""Provod — единая точка входа для панелей, которые запускают один .py.

Что делает:
  * запускается как обычный скрипт (uvicorn) — если файл выполняется напрямую;
  * отдаёт WSGI-приложение `application` — если панель импортирует файл
    (cPanel «Setup Python App», Passenger, mod_wsgi);
  * подхватывает PORT/HOST, которые выдаёт хостинг;
  * при отсутствии зависимостей пытается их установить;
  * если в .env задан TUNNEL_TOKEN — поднимает Cloudflare Tunnel,
    чтобы панель открывалась по домену, а не по IP.

Запуск: выберите этот файл (start.py) как «главный файл» в панели хостинга.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------------- #
# .env и зависимости
# --------------------------------------------------------------------------- #
def read_env_value(key: str) -> str:
    env_file = ROOT / ".env"
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, value = line.split("=", 1)
                if name.strip() == key:
                    return value.strip().strip('"').strip("'")
        except Exception:
            pass
    return os.environ.get(key, "")


def ensure_dependencies() -> None:
    try:
        import a2wsgi  # noqa: F401
        import fastapi  # noqa: F401
        import jinja2  # noqa: F401
        import phonenumbers  # noqa: F401
        import sqlalchemy  # noqa: F401
        import telethon  # noqa: F401
        import uvicorn  # noqa: F401
        return
    except ImportError as exc:
        print(f"[start] Не хватает зависимости: {exc}")
        print("[start] Пробую установить requirements.txt ...")

    requirements = ROOT / "requirements.txt"
    if not requirements.exists():
        print("[start] requirements.txt не найден — установите зависимости вручную.")
        return

    attempts = [
        [sys.executable, "-m", "pip", "install", "--user", "-r", str(requirements)],
        [sys.executable, "-m", "pip", "install", "--target", str(ROOT / ".deps"), "-r", str(requirements)],
    ]
    for cmd in attempts:
        try:
            subprocess.check_call(cmd)
            deps = ROOT / ".deps"
            if deps.exists() and str(deps) not in sys.path:
                sys.path.insert(0, str(deps))
            print("[start] Зависимости установлены.")
            return
        except Exception as exc:  # noqa: BLE001
            print(f"[start] Не удалось ({' '.join(cmd[3:])}): {exc}")

    print("[start] Автоустановка не удалась. Установите пакеты через панель хостинга.")


# --------------------------------------------------------------------------- #
# Cloudflare Tunnel (домен вместо IP)
# --------------------------------------------------------------------------- #
# Туннель раньше запускался один раз. Если при старте не было сети, бинарник
# скачался не полностью или в pid-файле остался чужой процесс, туннель больше
# не поднимался до перезагрузки сервера. Теперь его ведёт сторожевой поток:
# проверяет процесс, перезапускает упавший и повторяет запуск с паузой.
TUNNEL_CHECK_SECONDS = 15
_TUNNEL_STARTED = False
_TUNNEL_PROC = None
_TUNNEL_LOCK = None


def _start_log(message: str) -> None:
    print(f"[start] {message}", flush=True)


def _binary_ok(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 1_000_000:
            return False
    except OSError:
        return False
    return os.access(path, os.X_OK) or not sys.platform.startswith("linux")


def find_cloudflared() -> str | None:
    found = shutil.which("cloudflared")
    if found:
        return found

    local = ROOT / "bin" / "cloudflared"
    if _binary_ok(local):
        return str(local)
    # Недокачанный или битый файл удаляем, чтобы скачать заново.
    local.unlink(missing_ok=True)

    if not sys.platform.startswith("linux"):
        return None

    machine = os.uname().machine.lower() if hasattr(os, "uname") else ""
    arch_map = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "armv7l": "arm",
        "armv6l": "arm",
    }
    arch = arch_map.get(machine)
    if not arch:
        _start_log(f"Неизвестная архитектура {machine!r} — туннель пропущен.")
        return None

    url = (
        "https://github.com/cloudflare/cloudflared/releases/latest/download/"
        f"cloudflared-linux-{arch}"
    )
    local.parent.mkdir(parents=True, exist_ok=True)
    tmp = local.with_name("cloudflared.download")
    tmp.unlink(missing_ok=True)
    _start_log("Скачиваю cloudflared ...")
    try:
        import urllib.request

        urllib.request.urlretrieve(url, tmp)
        tmp.chmod(0o755)
        os.replace(tmp, local)
        return str(local)
    except Exception as exc:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        _start_log(f"Не удалось скачать cloudflared: {exc}")
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return False


def _is_cloudflared(pid: int) -> bool:
    """Живой ли это именно cloudflared, а не переиспользованный PID."""
    if not _pid_alive(pid):
        return False
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        # Без /proc нельзя проверить, чей это PID. Не трогаем процесс,
        # чтобы случайно не убить чужой (актуально для Windows/macOS).
        return False
    try:
        raw = (proc_dir / str(pid) / "cmdline").read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return b"cloudflared" in raw


def _current_tunnel_pid() -> int:
    pid_file = ROOT / "data" / "tunnel.pid"
    try:
        pid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        pid = 0
    if pid and _is_cloudflared(pid):
        return pid
    pid_file.unlink(missing_ok=True)
    return 0


def _stop_pid(pid: int) -> None:
    try:
        os.kill(pid, 15)  # SIGTERM
    except OSError:
        return
    for _ in range(20):
        time.sleep(0.5)
        if not _pid_alive(pid):
            return
    try:
        os.kill(pid, 9)  # SIGKILL
    except OSError:
        pass


def _tail(path: Path, size: int = 2000) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            data = fh.read()
        return data.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def _acquire_tunnel_lock() -> bool:
    """Один сторож туннеля на все воркеры/процессы."""
    global _TUNNEL_LOCK
    try:
        import fcntl
    except ImportError:
        return True
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (data_dir / "tunnel.lock").open("w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return False
    _TUNNEL_LOCK = lock_file
    return True


def _tunnel_supervisor() -> None:
    global _TUNNEL_PROC

    token = read_env_value("TUNNEL_TOKEN")
    if not token or token in {"change-me", "your-token"}:
        return
    shown = False
    while not _acquire_tunnel_lock():
        if not shown:
            _start_log(
                "Туннель обслуживается другим процессом — жду освобождения "
                "блокировки ..."
            )
            shown = True
        time.sleep(3)

    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    pid_file = data_dir / "tunnel.pid"
    log_path = data_dir / "tunnel.log"

    # Туннель прошлого запуска мог остаться жить и «зависнуть» без соединения.
    # Всегда поднимаем свежий, чтобы не зависеть от старого процесса.
    old_pid = _current_tunnel_pid()
    if old_pid:
        _start_log(f"Останавливаю туннель прошлого запуска (pid {old_pid}) ...")
        _stop_pid(old_pid)
        pid_file.unlink(missing_ok=True)

    backoff = 5
    while True:
        exe = find_cloudflared()
        if not exe:
            _start_log("cloudflared недоступен — повторю через минуту.")
            time.sleep(60)
            continue

        _start_log("Запускаю Cloudflare Tunnel ...")
        env = dict(os.environ)
        env["TUNNEL_TOKEN"] = token
        log_file = None
        try:
            log_file = log_path.open("ab", buffering=0)
            proc = subprocess.Popen(
                [exe, "tunnel", "--no-autoupdate", "run"],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except Exception as exc:  # noqa: BLE001
            _start_log(f"Не удалось запустить туннель: {exc}")
            time.sleep(min(backoff, 60))
            backoff = min(backoff * 2, 120)
            continue
        finally:
            if log_file is not None:
                try:
                    log_file.close()
                except OSError:
                    pass

        _TUNNEL_PROC = proc
        pid_file.write_text(str(proc.pid))

        # Ждём несколько секунд: если cloudflared сразу упал, повторим запуск.
        deadline = time.time() + 8
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.5)

        code = proc.poll()
        if code is not None:
            _start_log(
                f"Туннель завершился с кодом {code}. Перезапуск через {backoff} сек."
            )
            tail = _tail(log_path)
            if tail:
                _start_log("Последние строки tunnel.log:\n" + tail)
            pid_file.unlink(missing_ok=True)
            _TUNNEL_PROC = None
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)
            continue

        _start_log(f"Туннель запущен (pid {proc.pid}).")
        backoff = 5

        # Сторож: если процесс умер, поднимаем его заново, пока жив сервер.
        while proc.poll() is None:
            time.sleep(TUNNEL_CHECK_SECONDS)

        _start_log(f"Туннель остановился (код {proc.returncode}) — поднимаю заново.")
        pid_file.unlink(missing_ok=True)
        _TUNNEL_PROC = None
        time.sleep(backoff)
        backoff = min(backoff * 2, 120)


def start_tunnel() -> None:
    """Запустить сторожевой поток туннеля (не блокирует старт приложения)."""
    global _TUNNEL_STARTED
    if _TUNNEL_STARTED:
        return
    _TUNNEL_STARTED = True
    if not read_env_value("TUNNEL_TOKEN"):
        return
    import threading

    threading.Thread(
        target=_tunnel_supervisor,
        name="provod-tunnel",
        daemon=True,
    ).start()


# --------------------------------------------------------------------------- #
# WSGI-режим (gunicorn / Passenger / cPanel)
# --------------------------------------------------------------------------- #
_RUNTIME_LOCK = None
_IS_RUNTIME = False
# Сильные ссылки на фоновую задачу lifespan и её future. Без них сборщик
# мусора может уничтожить ожидающую задачу, и приложение «тихо» останавливает
# планировщик, Telegram и Telegram-бота, продолжая отвечать на HTTP-запросы.
_LIFESPAN_TASK = None
_LIFESPAN_FUTURE = None


def _acquire_runtime_lock() -> bool:
    """Один процесс на всё приложение.

    SQLite и Telegram-сессия не терпят несколько процессов: будут дубли
    отправки и конфликт за файл сессии. Поэтому «ведущим» (с планировщиком,
    ботом и Telegram) становится только один воркер, остальные обслуживают
    лишь HTTP. На Linux используется flock, на Windows блокировки нет —
    там всегда один процесс.
    """
    global _RUNTIME_LOCK
    try:
        import fcntl
    except ImportError:
        return True

    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (data_dir / "runtime.lock").open("w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return False
    _RUNTIME_LOCK = lock_file
    return True


def build_wsgi_application():
    """WSGI-обёртка для gunicorn/Passenger.

    Создаём один постоянный event loop в фоновом потоке: на нём живут
    планировщик, Telegram-клиент и Telegram-бот. a2wsgi выполняет и HTTP-запросы
    на этом же loop, поэтому asyncio-объекты не конфликтуют между собой.
    """
    import asyncio
    import threading

    global _IS_RUNTIME

    # Панель может не вызывать ASGI-lifespan — готовим БД заранее.
    try:
        from app.config import ensure_dirs
        from app.db import init_db

        ensure_dirs()
        init_db()
    except Exception as exc:  # noqa: BLE001
        print(f"[start] Не удалось инициализировать БД: {exc}")

    try:
        from a2wsgi import ASGIMiddleware

        from app.main import app as asgi_app
        from app.main import lifespan
    except Exception as exc:  # noqa: BLE001
        import traceback

        print(f"[start] WSGI-режим недоступен: {exc}")
        traceback.print_exc()
        return None

    loop = asyncio.new_event_loop()
    threading.Thread(
        target=loop.run_forever,
        name="provod-loop",
        daemon=True,
    ).start()

    async def _run_lifespan() -> None:
        global _LIFESPAN_TASK
        _LIFESPAN_TASK = asyncio.current_task()
        restart_delay = 2
        while True:
            try:
                async with lifespan(asgi_app):
                    # Держим lifespan открытым, пока жив процесс.
                    restart_delay = 2
                    await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"[start] Ошибка запуска приложения: {exc}")
            else:
                print("[start] Lifespan завершился — перезапускаю фоновые сервисы ...")

            # Если фоновые сервисы неожиданно остановились, поднимаем их снова.
            await asyncio.sleep(restart_delay)
            restart_delay = min(restart_delay * 2, 60)

    def _launch_lifespan() -> None:
        global _LIFESPAN_FUTURE
        if _LIFESPAN_FUTURE is not None:
            return
        _LIFESPAN_FUTURE = asyncio.run_coroutine_threadsafe(_run_lifespan(), loop)
        print("[start] Приложение запущено в фоновом event loop.")

    def _promote_when_free() -> None:
        """Стать основным воркером, когда старый освободит блокировку.

        При graceful-перезапуске gunicorn новый воркер стартует, пока старый
        ещё жив. Раньше такой воркер навсегда оставался «только HTTP»: без
        планировщика, бота и туннеля — до перезагрузки сервера. Теперь он
        ждёт и автоматически подхватывает работу.
        """
        global _IS_RUNTIME
        shown = False
        while not _acquire_runtime_lock():
            if not shown:
                print(
                    "[start] Основной воркер ещё работает — жду освобождения "
                    "блокировки, чтобы запустить планировщик, бота и туннель ..."
                )
                shown = True
            time.sleep(2)
        _IS_RUNTIME = True
        print("[start] Блокировка освободилась — этот воркер стал основным.")
        _launch_lifespan()

    if _acquire_runtime_lock():
        _IS_RUNTIME = True
        _launch_lifespan()
    else:
        print(
            "[start] ВНИМАНИЕ: Workers > 1. Этот воркер обслуживает только HTTP; "
            "планировщик, Telegram и бот работают в другом. "
            "Рекомендуется workers=1 (см. gunicorn.conf.py)."
        )
        threading.Thread(
            target=_promote_when_free,
            name="provod-promote",
            daemon=True,
        ).start()

    return ASGIMiddleware(asgi_app, loop=loop)


# --------------------------------------------------------------------------- #
# Обычный запуск
# --------------------------------------------------------------------------- #
def run_server() -> None:
    import uvicorn

    from app.config import settings

    port = int(os.environ.get("PORT") or os.environ.get("SERVER_PORT") or settings.port)
    if os.environ.get("HOST"):
        host = os.environ["HOST"]
    elif os.environ.get("PORT") or os.environ.get("SERVER_PORT"):
        host = "0.0.0.0"
    else:
        host = settings.host

    print(f"[start] Provod на http://{host}:{port}")
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        proxy_headers=settings.trust_proxy,
        forwarded_allow_ips="*" if settings.trust_proxy else "",
        log_level="info",
        reload=False,
    )


ensure_dependencies()
# Туннель поднимаем сразу и в фоне: скачивание cloudflared не должно
# задерживать старт воркера (иначе gunicorn убьёт его по таймауту).
start_tunnel()

if __name__ == "__main__":
    run_server()
else:
    # Панель импортирует файл и ищет объект `application` (Passenger)
    # или `app` (gunicorn start:app). Оба имени указывают на одно WSGI-приложение.
    application = build_wsgi_application()
    app = application
