# #!/usr/bin/env python
# """Django's command-line utility for administrative tasks."""

# import os
# import sys


# def main():
#     """Run administrative tasks."""
#     settings_argument = any(
#         argument == "--settings" or argument.startswith("--settings=")
#         for argument in sys.argv[1:]
#     )
#     is_test_command = len(sys.argv) > 1 and sys.argv[1] == "test"
#     selected_settings = os.environ.get("DJANGO_SETTINGS_MODULE")
#     is_ci = os.environ.get("CI", "").lower() == "true"

#     if (
#         not settings_argument
#         and not is_test_command
#         and not is_ci
#         and selected_settings == "ci_settings"
#     ):
#         os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.development"
#     else:
#         os.environ.setdefault(
#             "DJANGO_SETTINGS_MODULE",
#             "config.settings.development",
#         )
#     try:
#         from django.core.management import execute_from_command_line
#     except ImportError as exc:
#         raise ImportError(
#             "Couldn't import Django. Are you sure it's installed and "
#             "available on your PYTHONPATH environment variable? Did you "
#             "forget to activate a virtual environment?"
#         ) from exc
#     execute_from_command_line(sys.argv)


# if __name__ == "__main__":
#     main()

#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""

import os
import sys


def main():
    """Run administrative tasks."""
    settings_argument = any(
        argument == "--settings" or argument.startswith("--settings=")
        for argument in sys.argv[1:]
    )
    is_test_command = len(sys.argv) > 1 and sys.argv[1] == "test"
    selected_settings = os.environ.get("DJANGO_SETTINGS_MODULE")
    is_ci = os.environ.get("CI", "").lower() == "true"

    if (
        not settings_argument
        and not is_test_command
        and not is_ci
        and selected_settings == "ci_settings"
    ):
        os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.development"
    else:
        os.environ.setdefault(
            "DJANGO_SETTINGS_MODULE",
            "config.settings.production",
        )

    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
