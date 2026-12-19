class AppError(Exception):
    """A core app operation refused; the message is shown to the owner. Core raises these instead of web exceptions,
    and the exception handler on api_apps_routes maps each subclass onto an HTTP error."""


class AppConflictError(AppError):
    """The app's current status refuses the operation, e.g. it is being removed or is already building."""


class AppUnavailableError(AppError):
    """Something the operation needs is down (the archive mount, a worker thread); retrying later may work."""
