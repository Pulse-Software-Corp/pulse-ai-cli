import json
from pathlib import Path


def sample(command: str) -> dict:
    return json.loads(Path(__file__).with_name("samples.json").read_text())[command]


def request(command: str) -> list[str]:
    return json.loads(Path(__file__).with_name("requests.json").read_text())[command]
