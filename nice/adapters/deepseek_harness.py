"""DeepSeek Harness's JSON-encoded model IDs are opaque on the ACP wire."""
import json

from nice.adapters.simple_acp import AcpDialect, SimpleAcpAdapter
from nice.config import Provider
from nice.runtime.process import resolve_dsh_executable


def decode_dsh_model(value: str) -> str:
    try:
        parts = json.loads(value)
    except (ValueError, TypeError):
        return ""
    if isinstance(parts, list) and len(parts) == 2 and all(isinstance(p, str) and p and "/" not in p for p in parts):
        return "/".join(parts)
    return ""


class DeepSeekHarnessAdapter(SimpleAcpAdapter):
    dialect = AcpDialect(Provider.DEEPSEEK_HARNESS, lambda: [*resolve_dsh_executable(), "--profile", "acp"], decode_dsh_model, full_config_snapshots=True)
