"""Start the dashboard with a loopback-only listener."""

import argparse
from pathlib import Path

import uvicorn

from dashboard.api import WEB, create_app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path, default=Path(".dashboard"))
    parser.add_argument("--codex", default="codex", help="Codex CLI 路径")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port 必须介于 1 和 65535")
    if not (WEB / "index.html").is_file():
        parser.error("请先执行 npm --prefix web ci --ignore-scripts 和 npm --prefix web run build")
    uvicorn.run(create_app(args.data_dir.expanduser().resolve(), args.codex),
                host="127.0.0.1", port=args.port, proxy_headers=False)


if __name__ == "__main__":
    main()
