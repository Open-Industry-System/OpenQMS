"""Exact dedicated runtime routes; additions must explicitly register admission."""
import re


RUNTIME_ROUTES = frozenset({
    ("POST", "/api/agent/runtime/model/infer"),
    ("POST", "/api/agent/runtime/model/tools"),
    ("POST", "/api/agent/runtime/capa/d4/candidates"),
    ("POST", "/api/agent/runtime/capa/d4/checkpoints"),
    ("POST", "/api/agent/runtime/claim"),
    ("POST", "/api/agent/runtime/capa/d5/proposals"),
    ("GET", "/api/agent/runtime/capabilities"),
    ("GET", "/api/agent/runtime/capa/context"),
    ("GET", "/api/agent/runtime/capa/d4/root-cause-text"),
    ("POST", "/api/agent/runtime/messages/claim"),
    ("POST", "/api/agent/runtime/messages/ack"),
    ("POST", "/api/agent/runtime/events"),
    ("POST", "/api/agent/runtime/results"),
    ("POST", "/api/agent/runtime/finish"),
    ("POST", "/api/agent/runtime/checkpoints"),
    ("GET", "/api/agent/runtime/messages/history"),
})
RUNTIME_JWT_ROUTES = RUNTIME_ROUTES - {("POST", "/api/agent/runtime/claim")}

# Include routes requiring an already resolved tenant without granting them
# JWT tenant fallback. Unknown paths retain normal tenant resolution.
RUNTIME_PATHS = frozenset(path for _, path in RUNTIME_ROUTES) | {
    "/api/agent/runtime/capa/d5/checkpoints",
}
_EVIDENCE_PATH = re.compile(r"/api/agent/runtime/evidence/[^/]+(?:/sources)?")


def is_runtime_path(path: str) -> bool:
    path = path.rstrip("/")
    return path in RUNTIME_PATHS or _EVIDENCE_PATH.fullmatch(path) is not None
