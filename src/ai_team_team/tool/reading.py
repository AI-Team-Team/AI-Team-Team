"""Classify model-facing source read failures consistently."""

from contextlib import contextmanager

from ..core.exceptions import ToolArgumentError, ToolBusinessError
from ..gated_reader import FileReadError, FileReadRangeError


@contextmanager
def classify_read_errors():
    try:
        yield
    except FileReadRangeError as error:
        raise ToolArgumentError(str(error), error_kind=error.error_kind) from error
    except FileReadError as error:
        raise ToolBusinessError(str(error), error_kind=error.error_kind) from error
