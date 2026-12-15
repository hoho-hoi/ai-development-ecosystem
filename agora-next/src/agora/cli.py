from __future__ import annotations

import argparse
import logging
from pathlib import Path

import uvicorn

from .config import load_config
from .server import build_app


def main() -> None:
    p = argparse.ArgumentParser(prog="agora", description="Serve agent modules as HTTP MCP servers")
    p.add_argument("config", type=Path, nargs="?", default=Path("agora.yaml"))
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "mcp.server", "mcp.client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = load_config(args.config)
    app = build_app(cfg)
    logging.info("serving %d modules at %s/<module>/mcp and %s/<module>/dev/mcp", len(cfg.modules), cfg.url, cfg.url)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
