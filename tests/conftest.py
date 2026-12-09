from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Изолированное хранилище для тестов — до первого импорта app.config
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="provod-test-")
os.environ["COOKIE_SECURE"] = "false"
os.environ["PANEL_PASSWORD"] = "test-password"
os.environ["SECRET_KEY"] = "test-secret-key"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_ADMIN_IDS"] = ""
os.environ["AI_API_KEY"] = ""
