"""JSON Schema validation without implicit network access for schema references."""
from pathlib import Path

from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from referencing import Registry

from ._util import load_file


def load_schema(path: Path) -> Validator:
    schema = load_file(path)
    if not isinstance(schema, (dict, bool)):
        raise ValueError("a JSON Schema must be an object or boolean")
    validator = validator_for(schema)
    validator.check_schema(schema)
    return validator(schema, registry=Registry())
