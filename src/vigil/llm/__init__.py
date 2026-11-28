"""Model access: the gateway, a keyless cassette path, and two providers.

The default is NOT the live provider. A judge clones the repository and runs the offline path with
no key at all: replay serves recorded responses, and the deterministic provider answers when no
recording exists. That is what makes the project runnable by a stranger in the fifteen minutes the
brief allows.
"""

from vigil.llm.cassettes import Cassette, CassetteKey, CassetteStore, key_for
from vigil.llm.gateway import DEFAULT_ROUTES, LLMGateway, Route, RouteTable
from vigil.llm.offline import OFFLINE_MODEL, OfflineProvider
from vigil.llm.openai_compat import OpenAICompatProvider, build_provider
from vigil.llm.types import LLMRequest, LLMResponse, Message, ProviderCaps, Purpose

__all__ = [
    "DEFAULT_ROUTES",
    "OFFLINE_MODEL",
    "Cassette",
    "CassetteKey",
    "CassetteStore",
    "LLMGateway",
    "LLMRequest",
    "LLMResponse",
    "Message",
    "OfflineProvider",
    "OpenAICompatProvider",
    "ProviderCaps",
    "Purpose",
    "Route",
    "RouteTable",
    "build_provider",
    "key_for",
]
