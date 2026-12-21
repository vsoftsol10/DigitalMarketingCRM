import logging

from rest_framework.views import exception_handler

from .responses import error_response


logger = logging.getLogger(__name__)


def _validation_message(value):
    """Find a readable message in a list-shaped validation response."""
    if isinstance(value, (list, tuple)):
        for item in value:
            message = _validation_message(item)
            if message:
                return message
        return ""
    if isinstance(value, dict):
        return _validation_message(value.get("detail"))
    return str(value) if value is not None else ""


def custom_exception_handler(exc, context):
    response = exception_handler(
        exc,
        context,
    )

    if response is None:
        logger.exception(
            "Unhandled API exception",
            exc_info=exc,
        )

        return error_response(
            message="Internal Server Error",
            status_code=500,
        )

    data = response.data
    if isinstance(data, dict):
        message = data.get("detail", "Validation Error")
    else:
        message = _validation_message(data) or "Validation Error"

    wrapped_response = error_response(
        message=str(message),
        errors=data,
        status_code=response.status_code,
    )
    if data is not None:
        wrapped_response.data["errors"] = data

    # Preserve headers that carry API behavior while retaining the project
    # envelope. Avoid copying representation headers such as Content-Length,
    # which may no longer describe the wrapped response body.
    for header in (
        "Retry-After",
        "WWW-Authenticate",
        "Proxy-Authenticate",
        "Allow",
        "Vary",
    ):
        if header in response:
            wrapped_response[header] = response[header]

    return wrapped_response
