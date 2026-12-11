"""OpenCode's ACP model IDs are also the display-independent Nice IDs."""
from nice.adapters.simple_acp import AcpDialect, SimpleAcpAdapter
from nice.config import Provider
from nice.runtime.process import resolve_opencode_executable


class OpenCodeAdapter(SimpleAcpAdapter):
    dialect = AcpDialect(Provider.OPENCODE, lambda: [*resolve_opencode_executable(), "acp"])
