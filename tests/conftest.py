import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["TWIGGY_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.db")
os.environ["LLM_API_KEY"] = ""  # tests never call a model, whatever .env says
