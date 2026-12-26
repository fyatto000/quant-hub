import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
KRONOS_DIR = Path(os.environ.get("KRONOS_DIR") or (ROOT_DIR.parent / "Kronos"))
TRADING_AGENTS_CLI = Path(
    os.environ.get("TRADING_AGENTS_CLI") or (ROOT_DIR.parent / "TradingAgents" / "dist" / "cli" / "main.js")
)
FRONTEND_DIR = ROOT_DIR / "frontend"
DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "quant_hub.db"
# Point this at another disk or a synced folder. Same-disk copies do not survive a disk failure.
BACKUP_ROOT = os.environ.get("QUANT_HUB_BACKUP_DIR")
BACKUP_DIR = Path(BACKUP_ROOT) if BACKUP_ROOT else DATA_DIR / "backups"
OHLCV_CACHE_DIR = DATA_DIR / "ohlcv_cache"
PARQUET_STORE_PATH = DATA_DIR / "ohlcv_store.parquet"
FUNDAMENTALS_PARQUET_PATH = DATA_DIR / "fundamentals.parquet"
DATA_PROVIDERS_CONFIG_PATH = DATA_DIR / "data_providers.json"

KRONOS_TOKENIZER_ID = "NeoQuasar/Kronos-Tokenizer-base"
KRONOS_MODEL_ID = "NeoQuasar/Kronos-base"
MODELS_DIR = ROOT_DIR / "models"
LOCAL_TOKENIZER_DIR = MODELS_DIR / "Kronos-Tokenizer-base"
LOCAL_MODEL_DIR = MODELS_DIR / "Kronos-base"
KRONOS_MAX_CONTEXT = 512

HOST = "127.0.0.1"
PORT = 8788
