import uuid
from typing import Annotated

from pydantic import AfterValidator


def _canonical_uuid(value: str) -> str:
    return str(uuid.UUID(value))


# A UUID passed around as its canonical string. A malformed one fails request
# validation with a 422 before the handler runs, rather than raising inside it.
UUIDStr = Annotated[str, AfterValidator(_canonical_uuid)]
