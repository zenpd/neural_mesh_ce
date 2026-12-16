"""Code shared by the API, the gateway, the nodes and the scripts. Importing any part of it first puts the values of
app/.env into the environment (shared/config.py, load_env_file), so every process sees them, whatever it imports first
and whatever folder it was started from."""
from shared import config as _config  # noqa: F401
