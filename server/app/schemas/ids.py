import uuid
from typing import Annotated

from pydantic import AfterValidator


def _canonical_uuid(value: str) -> str:
    return str(uuid.UUID(value))


def _canonical_uuid_csv(value: str) -> str:
    return ",".join(_canonical_uuid(part) for part in value.split(",")) if value else ""


# A UUID passed around as its canonical string. A malformed one fails request
# validation with a 422 before the handler runs, rather than raising inside it.
UUIDStr = Annotated[str, AfterValidator(_canonical_uuid)]

# The same for a comma-separated list of UUIDs in one parameter. Empty means
# no list.
UUIDCsvStr = Annotated[str, AfterValidator(_canonical_uuid_csv)]
