"""Failures that native metric clients can report without leaking credentials."""


class NativeAccessDenied(ValueError):
    pass


class NativeTimeout(ValueError):
    pass
