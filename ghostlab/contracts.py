"""JSON Schema validation without implicit network access for schema references."""
import json
from pathlib import Path

import yaml
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from referencing import Registry

from ._util import load_file, read_json


def load_schema(path: Path) -> Validator:
    try:
        schema = read_json(path, strict=True) if path.suffix.lower() == ".json" else load_file(path)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid schema YAML: {exc}") from exc
    if not isinstance(schema, (dict, bool)):
        raise ValueError("a JSON Schema must be an object or boolean")
    try:
        json.dumps(schema, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"schema must contain JSON-compatible values: {exc}") from exc
    validator = validator_for(schema)
    validator.check_schema(schema)
    return validator(schema, registry=Registry())
