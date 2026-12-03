"""Sobe a API da esteira em http://localhost:8000 (`uv run esteira-api`)."""

import logging

import uvicorn

from esteira.config import PASTA_VAR, config


def main() -> None:
    PASTA_VAR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("esteira").setLevel(logging.INFO)
    print(f"Esteira de acessos em http://localhost:{config.porta}")
    uvicorn.run("esteira.api:app", host=config.host, port=config.porta)


if __name__ == "__main__":
    main()
