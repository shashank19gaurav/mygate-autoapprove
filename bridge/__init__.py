"""Load repo-root .env before any bridge submodule reads the environment."""
from bridge.env import load_dotenv

load_dotenv()
