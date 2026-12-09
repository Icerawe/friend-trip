"""Entrypoint — the one start command for every webapp app, local and Render:

    uv run python -m app            (local: 127.0.0.1:8000, auto-reload)
    uv run --no-sync python -m app  (Render startCommand / Docker CMD)

Env: PORT (default 8000), HOST (default 0.0.0.0 on Render, else 127.0.0.1),
RELOAD (default on locally, off on Render). Standard: ~/.claude/skills/webapp-uv
"""
import os

import uvicorn

ON_SERVER = bool(os.environ.get("RENDER"))  # Render sets RENDER=true in every service


def main() -> None:
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("HOST", "0.0.0.0" if ON_SERVER else "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        reload=os.environ.get("RELOAD", "0" if ON_SERVER else "1") == "1",
        proxy_headers=True,
        forwarded_allow_ips="*",  # behind Render's proxy: trust X-Forwarded-* for scheme/client IP
    )


if __name__ == "__main__":
    main()
