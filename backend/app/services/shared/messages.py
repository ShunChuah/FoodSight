import json
import string
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def load_response_templates() -> dict:
    path = Path(__file__).resolve().parents[2] / "knowledge_graph" / "response_templates.json"
    return json.loads(path.read_text(encoding="utf-8"))


# "{count:area|areas}" picks the word for one or many.
class _Wording(string.Formatter):
    def format_field(self, value: object, format_spec: str) -> str:
        if "|" in format_spec:
            one, many = format_spec.split("|", 1)
            return one if str(value).replace(",", "").strip() in ("1", "1.0") else many
        return super().format_field(value, format_spec)


WORDING = _Wording()


def response(key: str, **values: object) -> str:
    section, name = key.split(".", 1)
    return WORDING.format(load_response_templates()[section][name], **values)


# A lookup table of wording (labels keyed by a policy name), not a single message.
def wording(section: str) -> dict:
    return load_response_templates()[section]
