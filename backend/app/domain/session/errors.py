class SessionError(Exception):
    pass

_SPECS = (
    ("SessionNotFound", "SessionError"),
    ("EntryNotFound", "SessionNotFound"),
    ("RunNotFound", "SessionNotFound"),
    ("SessionConflict", "SessionError"),
    ("InvalidTargetEntry", "SessionConflict"),
    ("SessionMismatch", "SessionConflict"),
    ("OperationConflict", "SessionConflict"),
    ("OperationExpired", "OperationConflict"),
    ("RunBusy", "SessionConflict"),
    ("RunClosed", "SessionConflict"),
    ("SteeringConsumptionConflict", "SessionConflict"),
    ("IncompleteToolChain", "SessionConflict"),
    ("CredentialDetected", "SessionError"),
)
for _name, _base in _SPECS:
    globals()[_name] = type(_name, (globals()[_base],), {})
