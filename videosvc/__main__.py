import uvicorn

from .api import create_app
from .config import Config

cfg = Config.from_env()
# One process = one worker. Host defaults to loopback; set VS_HOST only deliberately.
uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port)
