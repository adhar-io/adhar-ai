from __future__ import annotations


class BackendNotConfigured(RuntimeError):
    """A tool was called but its backend URL/credential is not set.

    Raised (never swallowed into a fake result) so the model sees an honest
    error and can say so instead of hallucinating telemetry.
    """

    def __init__(self, backend: str, hint: str = "") -> None:
        msg = f"{backend} is not configured for this Adhar AI deployment"
        if hint:
            msg = f"{msg} ({hint})"
        super().__init__(msg)
        self.backend = backend


class WriteNotPermitted(PermissionError):
    """A write tool was called where policy forbids it."""


class NoObservabilityTenant(PermissionError):
    """The caller belongs to no organisation, so no telemetry tenant is theirs.

    Loki and Mimir keep one tenant per organisation (adhar design 0030); a query
    with no tenant would either be refused by the backend or, worse, read
    someone else's. Raised so the model says so instead of answering empty.
    """

    def __init__(self, backend: str) -> None:
        super().__init__(
            f"{backend} keeps telemetry per organisation and the caller belongs to none: "
            "ask from an account in an organisation (org-<org> or ws-team-<org>.<team>)"
        )
        self.backend = backend
