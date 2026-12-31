"""Local trial ingress is a real-peer check, never a proxy identity assertion."""
from starlette.requests import Request


def is_local_trial_path(path: str) -> bool:
    # Ingress covers whole namespaces, including dynamic evidence paths and
    # future endpoints. JWT admission remains a separate exact allowlist.
    return any(
        path == prefix or path.startswith(prefix + '/')
        for prefix in ('/api/agent/runtime', '/api/agent/tasks', '/api/admin/agent-plugins')
    )


def local_trial_peer_allowed(request: Request) -> bool:
    return (request.client is not None and request.client.host in {'127.0.0.1', '::1'}
        and not any(key.lower() == 'forwarded' or key.lower().startswith('x-forwarded-')
            for key in request.headers))
