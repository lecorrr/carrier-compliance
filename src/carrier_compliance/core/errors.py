class CarrierComplianceError(Exception):
    """Base of every error this package raises on purpose."""


class ConfigError(CarrierComplianceError):
    """A setting is missing or malformed. The message names it."""


class NotFoundError(CarrierComplianceError):
    """The object does not exist, or belongs to another broker."""


class ConflictError(CarrierComplianceError):
    """The request does not fit the object's current state."""


class AuthenticationError(CarrierComplianceError):
    """The caller could not be identified."""


class PermissionDeniedError(CarrierComplianceError):
    """The caller is known and may not do this."""


class TooManyRequestsError(CarrierComplianceError):
    def __init__(self, message: str, *, retry_after_s: int) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class FederalUnavailableError(CarrierComplianceError):
    """The federal data portal did not answer. Trying again later may help."""


class FederalFormatError(CarrierComplianceError):
    """The federal data does not look the way it did. Trying again will not help."""


class ReaderUnavailableError(CarrierComplianceError):
    """The model provider did not answer. Trying again later may help."""


class ReadingFailedError(CarrierComplianceError):
    """The document could not be turned into a certificate."""


class WorkInProgressError(CarrierComplianceError):
    """Another worker holds this piece of work right now."""


class RetryLaterError(CarrierComplianceError):
    """Not a fault: the work is put back and tried again after the delay."""

    def __init__(self, message: str, *, delay_s: int) -> None:
        super().__init__(message)
        self.delay_s = delay_s
