import sys

from gsuid_core.data_store import get_res_path

MAIN_PATH = get_res_path() / "CloudGameUID"
sys.path.append(str(MAIN_PATH))

CONFIG_PATH = MAIN_PATH / "config.json"
TEMP_PATH = MAIN_PATH / "temp"


def init_dir() -> None:
    for path in (MAIN_PATH, TEMP_PATH):
        path.mkdir(parents=True, exist_ok=True)


init_dir()
