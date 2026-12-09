"""Classification of failed BACnet requests.

bacpypes3 0.1.1 raises the device's Error, Reject or Abort PDU; all three
derive from ErrorRejectAbortNack, a BaseException, so ``except Exception``
does not catch them. An unanswered confirmed request ends with a local Abort
whose reason is noResponse. Callers decide on the kind, never on message
text.
"""

from __future__ import annotations

from enum import StrEnum

from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    ErrorPDU,
    ErrorRejectAbortNack,
    RejectPDU,
    RejectReason,
)
from bacpypes3.basetypes import ErrorClass, ErrorCode


class FailureKind(StrEnum):
    """Why a request to a device failed."""

    MISSING = "missing"
    """The device does not have the object (unknown-object)."""
    CAPACITY = "capacity"
    """The device is out of resources, e.g. a full COV subscription table."""
    UNSUPPORTED = "unsupported"
    """The device does not implement the service or option."""
    REJECTED = "rejected"
    """Any other answer of the device."""
    TOO_LARGE = "too_large"
    """The request or answer does not fit the device's APDU or segmentation."""
    NO_ANSWER = "no_answer"
    """No answer, an aborted transaction or a local failure; says nothing
    about the device's abilities."""


# Reasons bacpypes3 sets on aborts it raises itself for a request that timed
# out. They lie in the proprietary range, so they count only when bacpypes3's
# own client state machine raised the abort (apduSrv False).
_LOCAL_TIMEOUT_ABORT_REASONS = frozenset({AbortReason.noResponse, AbortReason.serverTimeout})
# Aborts that end one transaction for a passing reason, not because the
# device cannot do what was asked.
_TRANSIENT_ABORT_REASONS = frozenset(
    {
        AbortReason.invalidApduInThisState,
        AbortReason.preemptedByHigherPriorityTask,
        AbortReason.applicationExceededReplyTime,
        AbortReason.tsmTimeout,
    }
)
_TOO_LARGE_ABORT_REASONS = frozenset(
    {
        AbortReason.bufferOverflow,
        AbortReason.segmentationNotSupported,
        AbortReason.apduTooLong,
    }
)


def _error_class_and_code(err: ErrorPDU) -> tuple[object, object]:
    # Errors like WritePropertyMultipleError wrap class and code in errorType.
    source = getattr(err, "errorType", None) or err
    return getattr(source, "errorClass", None), getattr(source, "errorCode", None)


def classify(err: BaseException) -> FailureKind:
    """Classify an exception raised by a bacpypes3 request."""
    if isinstance(err, ErrorPDU):
        error_class, error_code = _error_class_and_code(err)
        if error_code == ErrorCode.unknownObject:
            return FailureKind.MISSING
        if error_class == ErrorClass.resources:
            return FailureKind.CAPACITY
        if error_code == ErrorCode.optionalFunctionalityNotSupported:
            return FailureKind.UNSUPPORTED
        return FailureKind.REJECTED
    if isinstance(err, RejectPDU):
        reason = err.apduAbortRejectReason
        if reason == RejectReason.unrecognizedService:
            return FailureKind.UNSUPPORTED
        if reason == RejectReason.bufferOverflow:
            return FailureKind.TOO_LARGE
        return FailureKind.REJECTED
    if isinstance(err, AbortPDU):
        reason = err.apduAbortRejectReason
        if reason in _TOO_LARGE_ABORT_REASONS:
            return FailureKind.TOO_LARGE
        if reason == AbortReason.outOfResources:
            return FailureKind.CAPACITY
        if reason in _TRANSIENT_ABORT_REASONS:
            return FailureKind.NO_ANSWER
        if reason in _LOCAL_TIMEOUT_ABORT_REASONS and not err.apduSrv:
            return FailureKind.NO_ANSWER
        return FailureKind.REJECTED
    if isinstance(err, ErrorRejectAbortNack):
        return FailureKind.REJECTED
    # TimeoutError and local failures (socket, encoding, cancelled futures)
    return FailureKind.NO_ANSWER
