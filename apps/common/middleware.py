class PushDeviceRegistrationDedupeMiddleware:
    """Compatibility shim: registration must reach authentication and the DB.

    The former pre-authentication cache returned success before registration
    had succeeded and could hide token rotation, failed retries or revocation.
    The endpoint now provides authenticated throttling and idempotent writes.
    Keep this import while existing deployments still reference the middleware.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def reset(cls):
        """Retained for callers that reset the removed registration cache."""

    def __call__(self, request):
        return self.get_response(request)
