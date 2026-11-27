"""Model access: a keyless cassette provider, a deterministic offline provider, and the live one.

The default is NOT the live provider. A judge clones the repository and runs the offline path with
no key at all; replay serves the recorded responses, and the offline provider answers
deterministically when no recording exists. That is what makes the project runnable by a stranger
in the fifteen minutes the brief allows.
"""

from vigil.llm.cassettes import Cassette, CassetteKey, CassetteStore
from vigil.llm.offline import OfflineProvider

__all__ = ["Cassette", "CassetteKey", "CassetteStore", "OfflineProvider"]
