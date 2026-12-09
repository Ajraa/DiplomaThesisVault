"""Sdílený helper pro připojení k PostgreSQL (env DATABASE_URL, případně z .env vedle skriptu)."""
import os

import psycopg


def load_dotenv(path=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
    """Jednoduché KEY=VALUE z .env; existující proměnné prostředí mají přednost."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def connect():
    load_dotenv()
    return psycopg.connect(os.environ.get("DATABASE_URL", "postgresql://typo:typo@localhost:5432/typo"))
