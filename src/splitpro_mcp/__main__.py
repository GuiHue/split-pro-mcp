import logging

import uvicorn

from .config import load_settings
from .server import build_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings()
    logging.getLogger("splitpro_mcp").info(
        "starting: splitpro=%s clients=%s port=%s",
        settings.splitpro_url, ",".join(f"{c.name}({'rw' if c.write else 'ro'})" for c in settings.clients),
        settings.port,
    )
    uvicorn.run(build_app(settings), host=settings.host, port=settings.port, proxy_headers=True,
                forwarded_allow_ips="*", log_level="info")


if __name__ == "__main__":
    main()
