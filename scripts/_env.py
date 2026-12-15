import os, pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_env(path=None):
    """Load KEY=VALUE lines into os.environ without overriding existing values."""
    p = pathlib.Path(path) if path else ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
