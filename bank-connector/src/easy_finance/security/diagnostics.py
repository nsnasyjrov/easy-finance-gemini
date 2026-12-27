"""Diagnostic messages that never echo exception details."""


def safe_error_message(error: Exception) -> str:
    return f"Operation failed ({type(error).__name__}); details omitted for privacy."
