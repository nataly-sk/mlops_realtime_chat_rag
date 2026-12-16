import os
from pathlib import Path

from hydra import compose, initialize_config_dir
from omegaconf import OmegaConf

ROOT = Path(__file__).resolve().parents[1]
VERSION = os.getenv("ACTIVE_CONFIG", "baseline")
if VERSION not in {"baseline", "candidate"}:
    raise ValueError("Unknown preset")
with initialize_config_dir(version_base="1.3", config_dir=str(ROOT / "conf")):
    settings = compose(config_name="config", overrides=[f"preset={VERSION}"])
    groups = OmegaConf.to_container(settings, resolve=True)
CONFIG = {key: value for group in groups.values() for key, value in group.items()}
