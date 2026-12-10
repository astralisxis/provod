from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description="Provod — панель рассылки Telegram")
    parser.add_argument("--host", help="Адрес (по умолчанию из .env)")
    parser.add_argument("--port", type=int, help="Порт (по умолчанию из .env)")
    parser.add_argument("--reload", action="store_true", help="Автоперезагрузка для разработки")
    parser.add_argument(
        "--migrate", action="store_true", help="Применить миграции базы и выйти"
    )
    args = parser.parse_args()

    if args.migrate:
        from app.db import init_db

        init_db()
        print("База обновлена")
        return

    import uvicorn

    from app.config import settings

    uvicorn.run(
        "app.main:app",
        host=args.host or settings.host,
        port=args.port or settings.port,
        reload=args.reload,
        proxy_headers=settings.trust_proxy,
        forwarded_allow_ips="*" if settings.trust_proxy else "",
        log_level="info",
    )


if __name__ == "__main__":
    main()
