"""  
main.py — FastAPI backend for the Ontology Triple Grading Tool. 

Endpoints:
  POST /api/upload              → parse uploaded file → return session data
  POST /api/save                → persist graded session to storage/
  GET  /api/download/{id}/{fmt} → stream file in chosen format
  GET  /api/preview/{id}        → render HTML preview of graded session
  GET  /api/sessions            → list saved sessions
"""

import copy
import functools
import hashlib
import html
import json
import logging
import math
import os
import re
import secrets
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Union

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from auth import (
    validate_and_update_token,
    hash_security_answer,
    is_hashed_security_answer,
    revoke_user_tokens,
    verify_security_answer,
    current_user,
    current_user_from_bearer_or_query,
    ensure_default_users,
    find_user_for_login,
    get_user_by_email,
    get_user_by_id,
    get_user_by_username,
    hash_password,
    issue_token,
    load_tokens,
    load_users,
    revoke_token,
    save_tokens,
    save_users,
    upsert_user_db,
    user_from_token,
    verify_password,
)
from config import APP_TITLE, APP_VERSION, CORS_ORIGINS, FRONTEND_DIST, SESSIONS_ROOT, STORAGE_DIR, TOKENS_FILE, USERS_FILE
from database import (
    delete_sessions_db,
    init_database,
    list_sessions_db,
    load_session_db,
    save_single_session_db,
    use_database_storage,
)
from exporter import to_csv, to_excel, to_json, to_pdf, to_word
from models import (
    ApproveSuggestionRequest,
    AuthRequest,
    EditSuggestionRequest,
    EvaluationRequest,
    RegisterRequest,
    SaveRequest,
    TripleSuggestionRequest,
    VoteRequest,
    TripleCommentRequest,
    CommentReplyRequest,
    SuggestionReplyRequest,
    NotificationReadRequest,
    NotificationReadAllRequest,
    UpdateProfileRequest,
    GetSecurityQuestionRequest,
    ResetPasswordWithQuestionRequest,
    DeleteAccountRequest,
    CreateSessionRequest,
    WorkflowSuggestionRequest,
    WorkflowVoteRequest,
    WorkflowApproveRequest,
)
from parser import parse_file_rich
from services import (
    apply_collaborative_grades,
    build_adjudicated_gold_set,
    include_in_adjudicated_gold,
    calculate_average,
    calculate_session_activity_for_user,
    calculate_session_grading_stats,
    can_approve_session,
    can_edit_session_directly,
    can_suggest_session,
    is_session_owner,
    merge_existing_sentence_comments,
    merge_existing_suggestions,
    normalize_grade_value,
    normalize_sentence_comments,
    normalize_sentence_metric_by_user,
    normalize_sentence_metric_value,
    project_session_for_view,
    root_session_id,
    sentence_groups_to_draft_sentences,
    session_for_user_view,
    with_session_access_flags,
)
from sessions import (
    find_existing_session_path,
    load_existing_session,
    load_session_for_access,
    save_loaded_session,
)
from utils import display_name, is_valid_username, norm_email, norm_username

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

# The interactive API docs and schema are off unless ENABLE_API_DOCS=1 (for local development).
_API_DOCS_ENABLED = os.getenv("ENABLE_API_DOCS", "").strip() == "1"
app = FastAPI(
    title="Ontology Grading Tool",
    version="1.0.0",
    docs_url="/docs" if _API_DOCS_ENABLED else None,
    redoc_url="/redoc" if _API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _API_DOCS_ENABLED else None,
)

_LOCAL_DEV_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
]
# Deployments list their frontend URLs in CORS_ORIGINS (comma-separated), as render.yaml describes.
_CONFIGURED_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    # The local dev origins apply only when no deployment list is configured.
    allow_origins=_CONFIGURED_ORIGINS or _LOCAL_DEV_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_MAX_BODY_BYTES = 10 * 1024 * 1024  # largest accepted request body, uploads included
_security_log = logging.getLogger("triplegrader.security")
if not _security_log.handlers:
    _log_handler = logging.StreamHandler()
    _log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    _security_log.addHandler(_log_handler)
    _security_log.setLevel(logging.INFO)


class _RedactTokenQuery(logging.Filter):
    """Masks ?token= values that uvicorn writes into its access and WebSocket log lines."""

    _pattern = re.compile(r"token=[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                self._pattern.sub("token=<redacted>", a) if isinstance(a, str) else a for a in record.args
            )
        return True


for _uvicorn_logger in ("uvicorn.access", "uvicorn.error"):
    logging.getLogger(_uvicorn_logger).addFilter(_RedactTokenQuery())


@app.middleware("http")
async def _limit_body_and_log_denials(request: Request, call_next):
    """Refuses oversized bodies and logs refused requests (method and path only; query strings can hold tokens)."""
    client = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (
        request.client.host if request.client else "-"
    )
    try:
        too_large = int(request.headers.get("content-length") or 0) > _MAX_BODY_BYTES
    except ValueError:
        too_large = False
    if too_large:
        response = JSONResponse(status_code=413, content={"detail": "Request is too large (limit 10 MB)."})
    else:
        response = await call_next(request)
    if response.status_code in (401, 403, 413, 429):
        _security_log.warning("denied %s %s %s from %s", response.status_code, request.method, request.url.path, client)
    return response


# Resolve the built frontend directory (present after `npm run build`)
_FRONTEND_DIST = Path(__file__).parent.parent / "frontend" / "dist"

STORAGE_DIR = Path(__file__).parent / "storage"
STORAGE_DIR.mkdir(exist_ok=True)
SESSIONS_ROOT = STORAGE_DIR / "users"
SESSIONS_ROOT.mkdir(exist_ok=True)
USERS_FILE = STORAGE_DIR / "users.json"
TOKENS_FILE = STORAGE_DIR / "tokens.json"
_AUTH_SCHEME = HTTPBearer(auto_error=False)

# ---------------------------------------------------------------------------
# WebSocket Real-Time Broadcasting
# ---------------------------------------------------------------------------

class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, list[WebSocket]] = {}

    async def connect(self, session_id: str, websocket: WebSocket):
        await websocket.accept()
        if session_id not in self.active_connections:
            self.active_connections[session_id] = []
        self.active_connections[session_id].append(websocket)

    def disconnect(self, session_id: str, websocket: WebSocket):
        if session_id in self.active_connections:
            if websocket in self.active_connections[session_id]:
                self.active_connections[session_id].remove(websocket)
            if not self.active_connections[session_id]:
                del self.active_connections[session_id]

    async def broadcast(self, session_id: str, message: dict):
        if session_id in self.active_connections:
            for connection in list(self.active_connections[session_id]):
                try:
                    await connection.send_json(message)
                except Exception:
                    self.disconnect(session_id, connection)

manager = ConnectionManager()

@app.websocket("/api/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    # Same rule as the REST routes: a valid token is required and the session must exist.
    token = str(websocket.query_params.get("token") or "").strip()
    if not token or not validate_and_update_token(token):
        await websocket.close(code=1008)
        return
    try:
        _load_session_for_access(session_id)
    except HTTPException:
        await websocket.close(code=1008)
        return
    await manager.connect(session_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(session_id, websocket)
    except Exception:
        manager.disconnect(session_id, websocket)


# -------------------------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _session_path_for_user(user_id: str, session_id: str) -> Path:
    if not session_id.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="Invalid session ID.")
    user_dir = SESSIONS_ROOT / user_id
    user_dir.mkdir(exist_ok=True)
    return user_dir / f"{session_id}.json"


def _find_existing_session_path(session_id: str) -> Optional[Path]:
    if not session_id.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(status_code=400, detail="Invalid session ID.")
    if use_database_storage():
        return None
    for p in SESSIONS_ROOT.glob(f"*/{session_id}.json"):
        return p
    return None


def _get_session_path_for_access(session_id: str, owner_user_id: Optional[str] = None) -> Path:
    existing = _find_existing_session_path(session_id)
    if existing:
        return existing
    if owner_user_id:
        return _session_path_for_user(owner_user_id, session_id)
    raise HTTPException(status_code=404, detail="Session not found.")


_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _require_valid_session_id(session_id: str) -> None:
    """Session IDs are letters, digits, '_' and '-' only, in both storage modes."""
    if not _SESSION_ID_RE.fullmatch(str(session_id or "")):
        raise HTTPException(status_code=400, detail="Invalid session ID.")


def _load_session_for_access(session_id: str) -> tuple[Optional[Path], Dict[str, Any]]:
    _require_valid_session_id(session_id)
    if use_database_storage():
        session = load_session_db(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found.")
        return None, session

    json_path = _get_session_path_for_access(session_id)
    if not json_path.exists():
        raise HTTPException(status_code=404, detail="Session not found.")
    with open(json_path, "r", encoding="utf-8") as fh:
        session = json.load(fh)
    return json_path, session


def _save_loaded_session(session_path: Optional[Path], session: Dict[str, Any], owner_user_id: Optional[str] = None) -> None:
    if use_database_storage():
        if owner_user_id and not session.get("owner_user_id"):
            session["owner_user_id"] = owner_user_id
        save_single_session_db(session)
        return

    target_path = session_path
    if not target_path:
        target_user_id = str(owner_user_id or session.get("owner_user_id") or "").strip()
        session_id = str(session.get("session_id", "")).strip()
        existing = _find_existing_session_path(session_id) if session_id else None
        if existing:
            target_path = existing
        elif target_user_id and session_id:
            target_path = _session_path_for_user(target_user_id, session_id)
        else:
            raise HTTPException(status_code=400, detail="Cannot save session without session ID and owner ID.")
    with open(target_path, "w", encoding="utf-8") as fh:
        json.dump(session, fh, indent=2, ensure_ascii=False)


def _load_existing_session(session_id: str) -> tuple[Optional[Path], Optional[Dict[str, Any]]]:
    _require_valid_session_id(session_id)
    if use_database_storage():
        return None, load_session_db(session_id)

    existing_path = _find_existing_session_path(session_id)
    if not existing_path or not existing_path.exists():
        return None, None
    try:
        with open(existing_path, "r", encoding="utf-8") as fh:
            return existing_path, json.load(fh)
    except Exception:
        return existing_path, None


@functools.lru_cache(maxsize=4096)
def _registered_user_id_cached(user_id: str, time_bucket: int) -> bool:
    return get_user_by_id(user_id) is not None


def _is_registered_user_id(user_id: str) -> bool:
    """Whether an id belongs to a registered account (cached for up to a minute per id)."""
    return _registered_user_id_cached(user_id, int(time.time() // 60))


def _is_session_owner(session: Dict[str, Any], session_path: Optional[Path], user: Dict[str, Any]) -> bool:
    user_id = user.get("id", "")
    user_username = norm_username(user.get("username", ""))
    user_email = norm_email(user.get("email", ""))

    owner_user_id = str(session.get("owner_user_id") or "").strip()
    if owner_user_id and owner_user_id == str(user_id or "").strip():
        return True
    if owner_user_id and _is_registered_user_id(owner_user_id):
        # The owner is a registered account: ownership follows the account id only, so a
        # username, email or display name released by the owner can never confer ownership.
        return owner_user_id == str(user_id or "").strip()
    if owner_user_id and (
        owner_user_id == user_id
        or norm_username(owner_user_id) == user_username
        or norm_email(owner_user_id) == user_email
    ):
        return True

    owner_email = session.get("owner_email")
    if owner_email and norm_email(owner_email) == user_email:
        return True

    owner_username = session.get("owner_username")
    if owner_username and norm_username(owner_username) == user_username:
        return True

    # owner_name stores the owner's display identity. Only the unique username is compared;
    # the free-text profile name is not unique and must never confer ownership.
    owner_name = (session.get("owner_name") or "").strip()
    if owner_name and user_username and norm_username(owner_name) == user_username:
        return True

    # Legacy fallback for sessions saved before owner metadata was persisted,
    # where folders/IDs may have used username or email identifiers.
    parent_owner = str(session_path.parent.name or "").strip() if session_path else ""
    return bool(
        parent_owner
        and (
            parent_owner == user_id
            or norm_username(parent_owner) == user_username
            or norm_email(parent_owner) == user_email
        )
    )


def _root_session_id(session: Dict[str, Any]) -> str:
    return str(session.get("root_session_id") or session.get("session_id") or "").strip()


def _can_approve_session(session: Dict[str, Any], session_path: Optional[Path], user: Dict[str, Any]) -> bool:
    # In v2 collaboration mode, only the owner can approve/unapprove suggestions.
    return _is_session_owner(session, session_path, user)


def _can_suggest_session(session: Dict[str, Any], session_path: Optional[Path], user: Dict[str, Any]) -> bool:
    # In v2 collaboration mode, only collaborators (non-owners) can add triple suggestions.
    return not _is_session_owner(session, session_path, user)


def _can_edit_session_directly(session: Dict[str, Any], session_path: Optional[Path], user: Dict[str, Any]) -> bool:
    # Shared v2 rule: owner can vote/approve, but does not grade.
    return not _is_session_owner(session, session_path, user)


def _normalize_grade_value(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric < 0 or numeric > 10:
        return None
    if numeric.is_integer():
        return float(int(numeric))
    return round(numeric, 2)


def _normalize_grades_by_user(
    raw_grades: Any,
    *,
    fallback_grade: Any = None,
    fallback_author: str = "",
    fallback_user_id: str = "",
    fallback_graded_at: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    normalized: Dict[str, Dict[str, Any]] = {}

    if isinstance(raw_grades, dict):
        for key, payload in raw_grades.items():
            if isinstance(payload, (int, float)):
                grade = _normalize_grade_value(payload)
                if grade is not None:
                    u_id = str(key).strip()
                    if u_id:
                        normalized[u_id] = {
                            "user_id": u_id,
                            "user_name": u_id,
                            "grade": grade,
                            "graded_at": None,
                        }
                continue
            if not isinstance(payload, dict):
                continue
            grade = _normalize_grade_value(payload.get("grade"))
            if grade is None:
                continue
            user_id = str(payload.get("user_id") or key or "").strip()
            if not user_id:
                continue
            user_name = str(payload.get("user_name") or user_id).strip() or user_id
            normalized[user_id] = {
                "user_id": user_id,
                "user_name": user_name,
                "grade": grade,
                "graded_at": payload.get("graded_at"),
            }
            if payload.get("triple_sig") is not None:
                normalized[user_id]["triple_sig"] = payload.get("triple_sig")

    if normalized:
        return normalized

    legacy_grade = _normalize_grade_value(fallback_grade)
    if legacy_grade is None:
        return normalized

    legacy_name = str(fallback_author or "Legacy grader").strip() or "Legacy grader"
    legacy_id = str(fallback_user_id or "").strip()
    if not legacy_id:
        slug = re.sub(r"[^a-z0-9_]+", "_", legacy_name.lower()).strip("_") or "grader"
        legacy_id = f"legacy_{slug}"

    normalized[legacy_id] = {
        "user_id": legacy_id,
        "user_name": legacy_name,
        "grade": legacy_grade,
        "graded_at": fallback_graded_at,
    }
    return normalized


def _normalize_sentence_metric_value(value: Any) -> Optional[float]:
    return _normalize_grade_value(value)


def _normalize_sentence_metric_by_user(
    raw_metrics: Any,
    *,
    fallback_value: Any = None,
    fallback_user_id: str = "",
    fallback_user_name: str = "",
    fallback_updated_at: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    normalized: Dict[str, Dict[str, Any]] = {}

    if isinstance(raw_metrics, dict):
        for key, payload in raw_metrics.items():
            if not isinstance(payload, dict):
                continue

            value = _normalize_sentence_metric_value(payload.get("value"))
            if value is None:
                continue

            user_id = str(payload.get("user_id") or key or "").strip()
            if not user_id:
                continue

            user_name = str(payload.get("user_name") or user_id).strip() or user_id
            normalized[user_id] = {
                "user_id": user_id,
                "user_name": user_name,
                "value": value,
                "updated_at": payload.get("updated_at"),
            }

    if normalized:
        return normalized

    fallback_metric = _normalize_sentence_metric_value(fallback_value)
    if fallback_metric is None:
        return normalized

    metric_user_name = str(fallback_user_name or "Legacy grader").strip() or "Legacy grader"
    metric_user_id = str(fallback_user_id or "").strip()
    if not metric_user_id:
        slug = re.sub(r"[^a-z0-9_]+", "_", metric_user_name.lower()).strip("_") or "grader"
        metric_user_id = f"legacy_{slug}"

    normalized[metric_user_id] = {
        "user_id": metric_user_id,
        "user_name": metric_user_name,
        "value": fallback_metric,
        "updated_at": fallback_updated_at,
    }
    return normalized


def _normalize_sentence_comments(
    raw_comments: Any,
    *,
    fallback_text: str = "",
    fallback_author: str = "",
    fallback_user_id: str = "",
    fallback_created_at: Optional[str] = None,
) -> list[Dict[str, Any]]:
    normalized: list[Dict[str, Any]] = []
    seen_ids: set[str] = set()

    if isinstance(raw_comments, list):
        for idx, payload in enumerate(raw_comments):
            if not isinstance(payload, dict):
                continue

            text = str(payload.get("text") or payload.get("comment") or "").strip()
            if not text:
                continue

            comment_id = str(payload.get("id") or "").strip()
            if not comment_id:
                comment_id = f"comment_{idx}_{uuid.uuid4().hex[:8]}"
            if comment_id in seen_ids:
                continue
            seen_ids.add(comment_id)

            user_id = str(payload.get("user_id") or payload.get("author_user_id") or "").strip()
            author = str(payload.get("author") or payload.get("user_name") or "").strip()
            if not author:
                author = user_id or "User"

            if author == "System Migration" or author == "System" or "Legacy Suggestion Migration" in text:
                continue

            created_at = payload.get("created_at")
            if created_at is None:
                created_at = payload.get("posted_at")
            if created_at is None:
                created_at = fallback_created_at or datetime.utcnow().isoformat()

            read_by_raw = payload.get("read_by") or []
            if not isinstance(read_by_raw, list):
                read_by_raw = [read_by_raw] if read_by_raw else []
            read_by = list(set([str(uid).strip() for uid in read_by_raw if uid]))
            if user_id and user_id not in read_by:
                read_by.append(user_id)

            replies = payload.get("replies") or []
            normalized_replies = []
            if isinstance(replies, list):
                for r_idx, r_payload in enumerate(replies):
                    if not isinstance(r_payload, dict):
                        continue
                    r_text = str(r_payload.get("text") or r_payload.get("comment") or "").strip()
                    if not r_text:
                        continue
                    r_id = str(r_payload.get("id") or "").strip()
                    if not r_id:
                        r_id = f"reply_{r_idx}_{uuid.uuid4().hex[:8]}"
                    r_user_id = str(r_payload.get("user_id") or r_payload.get("author_user_id") or "").strip()
                    r_author = str(r_payload.get("author") or r_payload.get("user_name") or "").strip()
                    if not r_author:
                        r_author = r_user_id or "User"
                    r_created_at = r_payload.get("created_at") or r_payload.get("posted_at") or datetime.utcnow().isoformat()
                    
                    r_read_by_raw = r_payload.get("read_by") or []
                    if not isinstance(r_read_by_raw, list):
                        r_read_by_raw = [r_read_by_raw] if r_read_by_raw else []
                    r_read_by = list(set([str(uid).strip() for uid in r_read_by_raw if uid]))
                    if r_user_id and r_user_id not in r_read_by:
                        r_read_by.append(r_user_id)

                    normalized_replies.append({
                        "id": r_id,
                        "user_id": r_user_id,
                        "author": r_author,
                        "text": r_text,
                        "created_at": r_created_at,
                        "read_by": r_read_by,
                        "parent_reply_id": r_payload.get("parent_reply_id"),
                    })
            normalized_replies.sort(key=lambda row: str(row.get("created_at") or ""))

            normalized.append({
                "id": comment_id,
                "user_id": user_id,
                "author": author,
                "text": text,
                "created_at": created_at,
                "read_by": read_by,
                "replies": normalized_replies,
            })

    if not normalized:
        legacy_text = str(fallback_text or "").strip()
        if legacy_text:
            legacy_author = str(fallback_author or "Legacy comment").strip() or "Legacy comment"
            legacy_user_id = str(fallback_user_id or "").strip()
            legacy_hash = hashlib.sha1(legacy_text.encode("utf-8")).hexdigest()[:10]
            
            legacy_read_by: list[str] = []
            if legacy_user_id:
                legacy_read_by.append(legacy_user_id)

            normalized.append({
                "id": f"legacy_comment_{legacy_hash}",
                "user_id": legacy_user_id,
                "author": legacy_author,
                "text": legacy_text,
                "created_at": fallback_created_at or datetime.utcnow().isoformat(),
                "read_by": legacy_read_by,
            })

    normalized.sort(key=lambda row: str(row.get("created_at") or ""))
    return normalized


def _normalize_suggestions(raw_suggestions: Any) -> list[Dict[str, Any]]:
    normalized = []
    if not isinstance(raw_suggestions, list):
        return normalized
    for idx, payload in enumerate(raw_suggestions):
        if not isinstance(payload, dict):
            continue
        sug_id = str(payload.get("id") or "").strip()
        if not sug_id:
            sug_id = f"suggestion_{idx}_{uuid.uuid4().hex[:8]}"
        
        author = str(payload.get("author") or "").strip()
        user_id = str(payload.get("user_id") or "").strip()
        if not author:
            author = user_id or "User"
        
        read_by_raw = payload.get("read_by") or []
        if not isinstance(read_by_raw, list):
            read_by_raw = [read_by_raw] if read_by_raw else []
        read_by = list(set([str(uid).strip() for uid in read_by_raw if uid]))
        if user_id and user_id not in read_by:
            read_by.append(user_id)
            
        replies = payload.get("replies") or []
        normalized_replies = []
        if isinstance(replies, list):
            for r_idx, r_payload in enumerate(replies):
                if not isinstance(r_payload, dict):
                    continue
                r_text = str(r_payload.get("text") or r_payload.get("comment") or "").strip()
                if not r_text:
                    continue
                r_id = str(r_payload.get("id") or "").strip()
                if not r_id:
                    r_id = f"reply_{r_idx}_{uuid.uuid4().hex[:8]}"
                r_user_id = str(r_payload.get("user_id") or r_payload.get("author_user_id") or "").strip()
                r_author = str(r_payload.get("author") or r_payload.get("user_name") or "").strip()
                if not r_author:
                    r_author = r_user_id or "User"
                r_created_at = r_payload.get("created_at") or r_payload.get("posted_at") or datetime.utcnow().isoformat()
                
                r_read_by_raw = r_payload.get("read_by") or []
                if not isinstance(r_read_by_raw, list):
                    r_read_by_raw = [r_read_by_raw] if r_read_by_raw else []
                r_read_by = list(set([str(uid).strip() for uid in r_read_by_raw if uid]))
                if r_user_id and r_user_id not in r_read_by:
                    r_read_by.append(r_user_id)
                
                normalized_replies.append({
                    "id": r_id,
                    "user_id": r_user_id,
                    "author": r_author,
                    "text": r_text,
                    "created_at": r_created_at,
                    "read_by": r_read_by,
                    "parent_reply_id": r_payload.get("parent_reply_id"),
                })
        normalized_replies.sort(key=lambda row: str(row.get("created_at") or ""))
        
        normalized.append({
            "id": sug_id,
            "author": author,
            "user_id": user_id,
            "subject": str(payload.get("subject") or "").strip(),
            "predicate": str(payload.get("predicate") or "").strip(),
            "object": str(payload.get("object") or "").strip(),
            "reason": str(payload.get("reason") or "").strip(),
            "created_at": payload.get("created_at") or datetime.utcnow().isoformat(),
            "votes": payload.get("votes") or {},
            "status": payload.get("status") or "pending",
            "approved_by": payload.get("approved_by"),
            **({"approved_from": payload["approved_from"]} if isinstance(payload.get("approved_from"), dict) else {}),
            "read_by": read_by,
            "replies": normalized_replies,
        })
    return normalized


def _merge_triple_comments(
    incoming_comments: Any,
    existing_comments: Any,
    user_id: Optional[str] = None,
    is_owner: bool = False,
) -> list[Dict[str, Any]]:
    norm_incoming = _normalize_sentence_comments(incoming_comments)
    norm_existing = _normalize_sentence_comments(existing_comments)

    incoming_ids = {str(c.get("id") or "").strip() for c in norm_incoming if str(c.get("id") or "").strip()}
    norm_user_id = str(user_id or "").strip()

    merged_by_id: Dict[str, Dict[str, Any]] = {}
    for c in norm_existing:
        cid = str(c.get("id") or "").strip()
        if not cid:
            continue
        c_user = str(c.get("user_id") or "").strip()
        # If the author of this comment (or session owner) omitted it from incoming, it was intentionally deleted
        if (is_owner or (norm_user_id and c_user == norm_user_id)) and cid not in incoming_ids:
            continue
        merged_by_id[cid] = c

    for c in norm_incoming:
        cid = str(c.get("id") or "").strip()
        if cid:
            if cid in merged_by_id:
                existing_r = merged_by_id[cid].get("replies") or []
                incoming_r = c.get("replies") or []
                incoming_r_ids = {str(r.get("id") or "").strip() for r in incoming_r if str(r.get("id") or "").strip()}
                merged_replies_dict = {}
                for r in existing_r:
                    rid = str(r.get("id") or "").strip()
                    if not rid:
                        continue
                    r_user = str(r.get("user_id") or "").strip()
                    # Do not resurrect replies deleted by author or owner
                    if (is_owner or (norm_user_id and r_user == norm_user_id)) and rid not in incoming_r_ids:
                        continue
                    merged_replies_dict[rid] = r
                for r in incoming_r:
                    rid = str(r.get("id") or "").strip()
                    if rid:
                        merged_replies_dict[rid] = r
                c["replies"] = sorted(merged_replies_dict.values(), key=lambda row: str(row.get("created_at") or ""))
            merged_by_id[cid] = c

    return sorted(merged_by_id.values(), key=lambda row: str(row.get("created_at") or ""))


def _apply_collaborative_grades(
    incoming_session: Dict[str, Any],
    existing_session: Optional[Dict[str, Any]],
    user: Dict[str, Any],
) -> None:
    user_id = str(user.get("id") or "").strip()
    user_name = display_name(user)
    now_iso = datetime.utcnow().isoformat()
    user_can_grade = not _is_session_owner(existing_session or incoming_session, None, user)

    # Look up sentences from the active version if available in existing_session
    existing_sentences_list = (existing_session or {}).get("sentences", [])
    curr_ver_name = (existing_session or {}).get("current_version_name") or "Initial"
    for v in (existing_session or {}).get("versions", []) or []:
        if v.get("name") == curr_ver_name:
            existing_sentences_list = v.get("sentences") or existing_sentences_list
            break

    existing_sentences = {
        str(s.get("id")): s
        for s in existing_sentences_list
        if s.get("id") is not None
    }
    owner_fallback_user_id = str((existing_session or {}).get("owner_user_id") or "").strip()
    owner_fallback_user_name = str((existing_session or {}).get("owner_name") or "").strip()

    for sentence in incoming_session.get("sentences", []):
        existing_sentence = existing_sentences.get(str(sentence.get("id")))

        existing_completeness = _normalize_sentence_metric_by_user(
            (existing_sentence or {}).get("completeness_by_user"),
            fallback_value=(existing_sentence or {}).get("completeness"),
            fallback_user_id=owner_fallback_user_id,
            fallback_user_name=owner_fallback_user_name,
            fallback_updated_at=(existing_sentence or {}).get("completeness_updated_at"),
        )
        # Only the caller's own entry may change; other users' ratings always come from storage.
        merged_completeness = dict(existing_completeness)

        my_completeness = _normalize_sentence_metric_value(sentence.get("completeness"))
        if not user_can_grade:
            merged_completeness.pop(user_id, None)
            sentence["completeness"] = None
            sentence.pop("completeness_updated_at", None)
        elif my_completeness is None:
            merged_completeness.pop(user_id, None)
            sentence["completeness"] = None
            sentence.pop("completeness_updated_at", None)
        else:
            merged_completeness[user_id] = {
                "user_id": user_id,
                "user_name": user_name,
                "value": my_completeness,
                "updated_at": now_iso,
                "triples_sig": _sentence_sig(sentence),
            }
            sentence["completeness"] = my_completeness
            sentence["completeness_updated_at"] = now_iso
        sentence["completeness_by_user"] = merged_completeness

        existing_external = _normalize_sentence_metric_by_user(
            (existing_sentence or {}).get("external_relation_by_user"),
            fallback_value=(existing_sentence or {}).get("external_relation"),
            fallback_user_id=owner_fallback_user_id,
            fallback_user_name=owner_fallback_user_name,
            fallback_updated_at=(existing_sentence or {}).get("external_relation_updated_at"),
        )
        merged_external = dict(existing_external)

        raw_ext = sentence.get("external_relation")
        raw_rel = sentence.get("relation")
        if raw_rel is not None and (raw_ext is None or raw_rel != (existing_sentence or {}).get("external_relation")):
            my_external = _normalize_sentence_metric_value(raw_rel)
        else:
            my_external = _normalize_sentence_metric_value(raw_ext if raw_ext is not None else raw_rel)

        if not user_can_grade:
            merged_external.pop(user_id, None)
            sentence["external_relation"] = None
            sentence["relation"] = None
            sentence.pop("external_relation_updated_at", None)
        elif my_external is None:
            merged_external.pop(user_id, None)
            sentence["external_relation"] = None
            sentence["relation"] = None
            sentence.pop("external_relation_updated_at", None)
        else:
            merged_external[user_id] = {
                "user_id": user_id,
                "user_name": user_name,
                "value": my_external,
                "updated_at": now_iso,
                "triples_sig": _sentence_sig(sentence),
            }
            sentence["external_relation"] = my_external
            sentence["relation"] = my_external
            sentence["external_relation_updated_at"] = now_iso
        sentence["external_relation_by_user"] = merged_external

        existing_triples = {
            str(t.get("id")): t
            for t in (existing_sentence or {}).get("triples", [])
            if t.get("id") is not None
        }

        is_owner_user = _is_session_owner(existing_session or incoming_session, None, user)

        for triple in sentence.get("triples", []):
            triple_id = str(triple.get("id") or "")
            existing_triple = existing_triples.get(triple_id, {})

            if existing_triple:
                if is_owner_user:
                    triple["subject"] = triple.get("subject") if triple.get("subject") is not None else existing_triple.get("subject", "")
                    triple["predicate"] = triple.get("predicate") if triple.get("predicate") is not None else existing_triple.get("predicate", "")
                    triple["object"] = triple.get("object") if triple.get("object") is not None else existing_triple.get("object", "")
                else:
                    # Allow the grader who suggested a triple to update its fields while it is pending approval
                    is_my_suggestion = (
                        bool(existing_triple.get("is_new_suggestion") or triple.get("is_new_suggestion"))
                        and str(existing_triple.get("suggested_by_id") or triple.get("suggested_by_id") or "").strip() == user_id
                        and existing_triple.get("status") != "approved"
                    )
                    if is_my_suggestion:
                        triple["subject"] = triple.get("subject") if triple.get("subject") is not None else existing_triple.get("subject", "")
                        triple["predicate"] = triple.get("predicate") if triple.get("predicate") is not None else existing_triple.get("predicate", "")
                        triple["object"] = triple.get("object") if triple.get("object") is not None else existing_triple.get("object", "")
                    else:
                        # Canonical triple text is collaborative shared state; preserve the latest server copy
                        triple["subject"] = existing_triple.get("subject", triple.get("subject"))
                        triple["predicate"] = existing_triple.get("predicate", triple.get("predicate"))
                        triple["object"] = existing_triple.get("object", triple.get("object"))
                
                for key in ("is_new_suggestion", "status", "suggested_by", "suggested_by_id", "approved_by", "approved_at"):
                    if is_owner_user:
                        if key not in triple and key in existing_triple:
                            triple[key] = existing_triple[key]
                    else:
                        if key in existing_triple:
                            triple[key] = existing_triple[key]

                _merge_removal_requests(triple, existing_triple, user_id, user_name, is_owner_user)

                triple["suggestions"] = _merge_suggestions_lists(
                    triple.get("suggestions") or [],
                    existing_triple.get("suggestions") or [],
                    user_id=user_id,
                    is_owner=is_owner_user,
                )

                triple["triple_comments"] = _merge_triple_comments(
                    triple.get("triple_comments"),
                    existing_triple.get("triple_comments"),
                    user_id=user_id,
                    is_owner=is_owner_user,
                )
            else:
                triple["triple_comments"] = _normalize_sentence_comments(triple.get("triple_comments"))

            existing_grades = _normalize_grades_by_user(
                existing_triple.get("grades_by_user"),
                fallback_grade=existing_triple.get("grade"),
                fallback_author=str(existing_triple.get("author") or ""),
                fallback_user_id=owner_fallback_user_id,
                fallback_graded_at=existing_triple.get("graded_at"),
            )
            # Grades of other users are never taken from the client payload.
            merged_grades = dict(existing_grades)

            my_grade = _normalize_grade_value(triple.get("grade"))
            if not user_can_grade:
                merged_grades.pop(user_id, None)
                triple["grade"] = None
                triple["author"] = None
                triple.pop("graded_at", None)
            elif my_grade is None:
                merged_grades.pop(user_id, None)
                triple["grade"] = None
                triple["author"] = None
                triple.pop("graded_at", None)
            else:
                stored = existing_grades.get(user_id)
                if stored and stored.get("grade") == my_grade:
                    # An unchanged grade still refers to the wording it was given for.
                    triple["grade"] = my_grade
                    triple["author"] = stored.get("user_name") or user_name
                    triple["graded_at"] = stored.get("graded_at")
                else:
                    merged_grades[user_id] = {
                        "user_id": user_id,
                        "user_name": user_name,
                        "grade": my_grade,
                        "graded_at": now_iso,
                        "triple_sig": _triple_sig(triple),
                    }
                    triple["grade"] = my_grade
                    triple["author"] = user_name
                    triple["graded_at"] = now_iso

            triple["grades_by_user"] = merged_grades


def _sentence_list_stats(sentences: list, owner_fallback_user_id: str) -> Dict[str, Any]:
    total_triples = 0
    graded_triples = 0
    total_grade_entries = 0
    grade_sum = 0.0

    per_grader: Dict[str, Dict[str, Any]] = {}

    for sentence in sentences:
        for triple in sentence.get("triples", []):
            if triple.get("is_new_suggestion") and triple.get("status") != "approved":
                continue
            total_triples += 1
            grades_by_user = _normalize_grades_by_user(
                triple.get("grades_by_user"),
                fallback_grade=triple.get("grade"),
                fallback_author=str(triple.get("author") or ""),
                fallback_user_id=owner_fallback_user_id,
                fallback_graded_at=triple.get("graded_at"),
            )
            triple["grades_by_user"] = grades_by_user

            if grades_by_user:
                graded_triples += 1

            for grader_id, grade_payload in grades_by_user.items():
                grade = _normalize_grade_value(grade_payload.get("grade"))
                if grade is None:
                    continue

                total_grade_entries += 1
                grade_sum += float(grade)

                grader_summary = per_grader.setdefault(
                    grader_id,
                    {
                        "user_id": grader_id,
                        "user_name": str(grade_payload.get("user_name") or grader_id),
                        "graded_triples": 0,
                        "grade_count": 0,
                        "grade_sum": 0.0,
                        "average_grade": None,
                        "latest_graded_at": None,
                    },
                )
                grader_summary["graded_triples"] += 1
                grader_summary["grade_count"] += 1
                grader_summary["grade_sum"] += float(grade)

                graded_at = grade_payload.get("graded_at")
                latest = grader_summary.get("latest_graded_at")
                if graded_at and (not latest or str(graded_at) > str(latest)):
                    grader_summary["latest_graded_at"] = graded_at

    grader_summary_rows: list[Dict[str, Any]] = []
    for item in per_grader.values():
        grade_count = int(item.get("grade_count") or 0)
        grade_sum_local = float(item.get("grade_sum") or 0.0)
        item["average_grade"] = round(grade_sum_local / grade_count, 2) if grade_count > 0 else None
        item.pop("grade_sum", None)
        grader_summary_rows.append(item)

    grader_summary_rows.sort(
        key=lambda row: (
            -(int(row.get("graded_triples") or 0)),
            str(row.get("user_name") or "").lower(),
        )
    )

    overall_avg = round(grade_sum / total_grade_entries, 2) if total_grade_entries > 0 else None
    is_completed = total_triples > 0 and graded_triples == total_triples
    completed_grader_count = sum(
        1
        for row in grader_summary_rows
        if total_triples > 0 and int(row.get("graded_triples") or 0) >= total_triples
    )

    return {
        "total_triples": total_triples,
        "graded_triples": graded_triples,
        "session_average_grade": None,
        "is_completed_grading": is_completed,
        "total_grade_entries": total_grade_entries,
        "total_unique_graders": len(grader_summary_rows),
        "completed_grader_count": completed_grader_count,
        "grader_summary": grader_summary_rows,
    }


def _session_grading_stats(session_data: Dict[str, Any]) -> Dict[str, Any]:
    owner_fallback_user_id = str(session_data.get("owner_user_id") or "").strip()
    return _sentence_list_stats(session_data.get("sentences", []), owner_fallback_user_id)


def _reject_read_only_version(session: Dict[str, Any], version_name: Optional[str]) -> None:
    """Earlier versions are read-only: refuse writes that name one."""
    names = [v.get("name") for v in session.get("versions") or []]
    if version_name and version_name in names and version_name != _resolve_current_version_name(session):
        raise HTTPException(status_code=409, detail="Earlier versions are read-only.")


def _find_target_triple_and_sentence(session: Dict[str, Any], version_name: Optional[str], sentence_id: Any, triple_id: str) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if "versions" not in session:
        session["versions"] = [
            {
                "name": "Initial",
                "created_at": session.get("uploaded_at") or datetime.utcnow().isoformat(),
                "created_by": session.get("owner_user_id") or "",
                "sentences": session.get("sentences") or []
            }
        ]
        session["last_version_name"] = "Initial"
        session["current_version_name"] = "Initial"
    _reject_read_only_version(session, version_name)
        
    versions = session.get("versions") or []
    selected_version = None
    if version_name:
        selected_version = next((v for v in versions if v.get("name") == version_name), None)
    if not selected_version and versions:
        selected_version = versions[-1]
        
    sentences = selected_version.get("sentences", []) if selected_version else session.get("sentences", [])
    
    for s in sentences:
        sid = str(s.get("id") or s.get("sentence_id") or "")
        target_sid = str(sentence_id)
        sid_clean = sid.lstrip("s").lstrip("0") or "0" if sid.startswith("s") else sid
        tgt_clean = target_sid.lstrip("s").lstrip("0") or "0" if target_sid.startswith("s") else target_sid
        if (
            sid == target_sid
            or sid_clean == tgt_clean
            or (target_sid.isdigit() and sid == f"s{int(target_sid):04d}")
            or (sid.isdigit() and target_sid == f"s{int(sid):04d}")
        ):
            for t in s.get("triples", []):
                tid = str(t.get("id") or t.get("triple_id") or "")
                if tid == str(triple_id):
                    return s, t
    return None, None


def _find_target_sentence(session: Dict[str, Any], version_name: Optional[str], sentence_id: Any) -> Optional[Dict[str, Any]]:
    if "versions" not in session:
        session["versions"] = [
            {
                "name": "Initial",
                "created_at": session.get("uploaded_at") or datetime.utcnow().isoformat(),
                "created_by": session.get("owner_user_id") or "",
                "sentences": session.get("sentences") or []
            }
        ]
        session["last_version_name"] = "Initial"
        session["current_version_name"] = "Initial"
    _reject_read_only_version(session, version_name)
        
    versions = session.get("versions") or []
    selected_version = None
    if version_name:
        selected_version = next((v for v in versions if v.get("name") == version_name), None)
    if not selected_version and versions:
        selected_version = versions[-1]
        
    sentences = selected_version.get("sentences", []) if selected_version else session.get("sentences", [])
    
    for s in sentences:
        sid = str(s.get("id") or s.get("sentence_id") or "")
        target_sid = str(sentence_id)
        if sid == target_sid or (target_sid.isdigit() and sid == f"s{int(target_sid):04d}"):
            return s
    return None


def _session_activity_for_user(session_data: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    user_id = str(user.get("id") or "").strip()
    if not user_id:
        return {
            "my_has_activity": False,
            "my_graded_triples": 0,
            "my_sentence_metric_updates": 0,
            "my_sentence_comment_posts": 0,
            "my_total_actions": 0,
        }

    owner_fallback_user_id = str(session_data.get("owner_user_id") or "").strip()
    owner_fallback_user_name = str(session_data.get("owner_name") or "").strip()

    my_graded_triples = 0
    my_sentence_metric_updates = 0
    my_sentence_comment_posts = 0

    for sentence in session_data.get("sentences", []):
        completeness_by_user = _normalize_sentence_metric_by_user(
            sentence.get("completeness_by_user"),
            fallback_value=sentence.get("completeness"),
            fallback_user_id=owner_fallback_user_id,
            fallback_user_name=owner_fallback_user_name,
            fallback_updated_at=sentence.get("completeness_updated_at"),
        )
        my_completeness = completeness_by_user.get(user_id)
        if isinstance(my_completeness, dict) and _normalize_sentence_metric_value(my_completeness.get("value")) is not None:
            my_sentence_metric_updates += 1

        external_relation_by_user = _normalize_sentence_metric_by_user(
            sentence.get("external_relation_by_user"),
            fallback_value=sentence.get("external_relation") if sentence.get("external_relation") is not None else sentence.get("relation"),
            fallback_user_id=owner_fallback_user_id,
            fallback_user_name=owner_fallback_user_name,
            fallback_updated_at=sentence.get("external_relation_updated_at"),
        )
        my_external_relation = external_relation_by_user.get(user_id)
        if isinstance(my_external_relation, dict) and _normalize_sentence_metric_value(my_external_relation.get("value")) is not None:
            my_sentence_metric_updates += 1

        sentence_comments = _normalize_sentence_comments(sentence.get("sentence_comments"))
        my_sentence_comment_posts += sum(
            1
            for comment in sentence_comments
            if str(comment.get("user_id") or "").strip() == user_id
        )

        for triple in sentence.get("triples", []):
            if triple.get("is_new_suggestion") and triple.get("status") != "approved":
                continue
            grades_by_user = _normalize_grades_by_user(
                triple.get("grades_by_user"),
                fallback_grade=triple.get("grade"),
                fallback_author=str(triple.get("author") or ""),
                fallback_user_id=owner_fallback_user_id,
                fallback_graded_at=triple.get("graded_at"),
            )
            my_grade = grades_by_user.get(user_id)
            if isinstance(my_grade, dict) and _normalize_grade_value(my_grade.get("grade")) is not None:
                my_graded_triples += 1

    my_total_actions = my_graded_triples + my_sentence_metric_updates + my_sentence_comment_posts
    return {
        "my_has_activity": my_total_actions > 0,
        "my_graded_triples": my_graded_triples,
        "my_sentence_metric_updates": my_sentence_metric_updates,
        "my_sentence_comment_posts": my_sentence_comment_posts,
        "my_total_actions": my_total_actions,
    }


def _redact_peer_ratings_for_blind_review(data: Dict[str, Any], user_id: str) -> None:
    """Withhold other raters' scores from a non-owner until that user has rated the same item.

    Applies to triple grades and to the sentence-level completeness and external-relation
    ratings. Aggregates (counts, averages) are withheld together with the individual scores.
    Stored data is untouched; this only changes the projection returned to the requester.
    """
    def _redact_sentence_metric(sentence: Dict[str, Any], prefix: str) -> None:
        by_user = sentence.get(f"{prefix}_by_user") or {}
        if user_id in by_user:
            return
        sentence[f"{prefix}_by_user"] = {}
        sentence[f"{prefix}_count"] = None
        sentence[f"{prefix}_average"] = None

    def _redact_sentences(sentences: Any) -> None:
        for sentence in sentences or []:
            _redact_sentence_metric(sentence, "completeness")
            _redact_sentence_metric(sentence, "external_relation")
            for triple in sentence.get("triples", []) or []:
                by_user = triple.get("grades_by_user") or {}
                if user_id in by_user:
                    continue
                triple["grades_by_user"] = {}
                triple["grade_count"] = None
                triple["grade_average"] = None

    for version in data.get("versions", []) or []:
        _redact_sentences(version.get("sentences"))
        version["grader_summary"] = [
            row for row in (version.get("grader_summary") or []) if row.get("user_id") == user_id
        ]
        version["session_average_grade"] = None
    _redact_sentences(data.get("sentences"))
    data["grader_summary"] = [row for row in (data.get("grader_summary") or []) if row.get("user_id") == user_id]
    data["session_average_grade"] = None


def _session_for_user_view(session: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    # Deep copy so caller gets a user-scoped projection without mutating storage payload.
    data = json.loads(json.dumps(session, ensure_ascii=False))

    # Normalize versions structure
    if "versions" not in data:
        data["versions"] = [
            {
                "name": "Initial",
                "created_at": data.get("uploaded_at") or datetime.utcnow().isoformat(),
                "created_by": data.get("owner_user_id") or "",
                "sentences": data.get("sentences") or []
            }
        ]
        data["last_version_name"] = "Initial"
        data["current_version_name"] = "Initial"

    user_id = str(user.get("id") or "").strip()
    # The owner's email address is shown only to the owner.
    if not user_id or str(data.get("owner_user_id") or "").strip() != user_id:
        data.pop("owner_email", None)
    owner_fallback_user_id = str(data.get("owner_user_id") or "").strip()
    owner_fallback_user_name = str(data.get("owner_name") or "").strip()

    # Process each version
    for version in data.get("versions", []):
        sentences = version.get("sentences", [])
        version_stats = _sentence_list_stats(sentences, owner_fallback_user_id)

        for sentence in sentences:
            # Normalize sentence comments
            sentence_comments = _normalize_sentence_comments(
                sentence.get("sentence_comments"),
                fallback_text=str(sentence.get("suggestion") or ""),
                fallback_author=owner_fallback_user_name,
                fallback_user_id=owner_fallback_user_id,
                fallback_created_at=sentence.get("comment_created_at"),
            )
            sentence["sentence_comments"] = sentence_comments
            sentence["comment_count"] = len(sentence_comments)
            sentence["suggestion"] = sentence_comments[-1].get("text", "") if sentence_comments else ""

            # Normalize completeness by user
            completeness_by_user = _normalize_sentence_metric_by_user(
                sentence.get("completeness_by_user"),
                fallback_value=sentence.get("completeness"),
                fallback_user_id=owner_fallback_user_id,
                fallback_user_name=owner_fallback_user_name,
                fallback_updated_at=sentence.get("completeness_updated_at"),
            )
            completeness_values = [
                float(payload.get("value"))
                for payload in completeness_by_user.values()
                if _normalize_sentence_metric_value(payload.get("value")) is not None
            ]
            current_user_completeness = completeness_by_user.get(user_id) if user_id else None
            sentence["completeness"] = (
                current_user_completeness.get("value")
                if isinstance(current_user_completeness, dict)
                else None
            )
            sentence["completeness_by_user"] = completeness_by_user
            sentence["completeness_count"] = len(completeness_values)
            sentence["completeness_average"] = (
                round(sum(completeness_values) / len(completeness_values), 2)
                if completeness_values
                else None
            )

            # Normalize external_relation by user
            external_relation_by_user = _normalize_sentence_metric_by_user(
                sentence.get("external_relation_by_user"),
                fallback_value=sentence.get("external_relation") if sentence.get("external_relation") is not None else sentence.get("relation"),
                fallback_user_id=owner_fallback_user_id,
                fallback_user_name=owner_fallback_user_name,
                fallback_updated_at=sentence.get("external_relation_updated_at"),
            )
            external_relation_values = [
                float(payload.get("value"))
                for payload in external_relation_by_user.values()
                if _normalize_sentence_metric_value(payload.get("value")) is not None
            ]
            current_user_external = external_relation_by_user.get(user_id) if user_id else None
            sentence["external_relation"] = (
                current_user_external.get("value")
                if isinstance(current_user_external, dict)
                else None
            )
            sentence["external_relation_by_user"] = external_relation_by_user
            sentence["external_relation_count"] = len(external_relation_values)
            sentence["external_relation_average"] = (
                round(sum(external_relation_values) / len(external_relation_values), 2)
                if external_relation_values
                else None
            )

            for triple in sentence.get("triples", []):
                triple["triple_comments"] = _normalize_sentence_comments(triple.get("triple_comments"))
                triple["suggestions"] = _normalize_suggestions(triple.get("suggestions"))
                grades_by_user = _normalize_grades_by_user(
                    triple.get("grades_by_user"),
                    fallback_grade=triple.get("grade"),
                    fallback_author=str(triple.get("author") or ""),
                    fallback_user_id=owner_fallback_user_id,
                    fallback_graded_at=triple.get("graded_at"),
                )
                triple["grades_by_user"] = grades_by_user
                grade_values = [
                    float(payload.get("grade"))
                    for payload in grades_by_user.values()
                    if isinstance(payload, dict) and _normalize_grade_value(payload.get("grade")) is not None
                ]
                current_user_grade = grades_by_user.get(user_id) if user_id else None

                triple["grade"] = current_user_grade.get("grade") if isinstance(current_user_grade, dict) else None
                triple["author"] = current_user_grade.get("user_name") if isinstance(current_user_grade, dict) else None
                triple["grade_count"] = len(grade_values)
                triple["grade_average"] = (
                    round(sum(grade_values) / len(grade_values), 2)
                    if grade_values
                    else None
                )

        version["session_average_grade"] = version_stats["session_average_grade"]
        version["is_completed_grading"] = version_stats["is_completed_grading"]
        version["total_grade_entries"] = version_stats["total_grade_entries"]
        version["total_unique_graders"] = version_stats["total_unique_graders"]
        version["completed_grader_count"] = version_stats["completed_grader_count"]
        version["grader_summary"] = version_stats["grader_summary"]

    # By default, we select the active version name if specified in data, or the latest
    active_name = data.get("current_version_name")
    versions_list = data["versions"]
    selected_version = next((v for v in versions_list if v.get("name") == active_name), None)
    if not selected_version and versions_list:
        selected_version = versions_list[-1]
        data["current_version_name"] = selected_version.get("name")

    if selected_version:
        data["sentences"] = selected_version.get("sentences") or []
        data["session_average_grade"] = selected_version.get("session_average_grade")
        data["is_completed_grading"] = selected_version.get("is_completed_grading")
        data["total_grade_entries"] = selected_version.get("total_grade_entries")
        data["total_unique_graders"] = selected_version.get("total_unique_graders")
        data["completed_grader_count"] = selected_version.get("completed_grader_count")
        data["grader_summary"] = selected_version.get("grader_summary")
        if user_id:
            my_summary = next((row for row in selected_version.get("grader_summary", []) if row.get("user_id") == user_id), None)
            data["my_graded_triples"] = int(my_summary.get("graded_triples") or 0) if my_summary else 0

    is_owner = _is_session_owner(data, None, user)
    owner_draft = data.get("owner_draft")
    latest_version_name = versions_list[-1].get("name") if versions_list else "Initial"
    if is_owner and isinstance(owner_draft, dict) and owner_draft.get("sentences"):
        data["has_unpublished_draft"] = True
        if data.get("current_version_name") == latest_version_name:
            if selected_version and selected_version.get("sentences"):
                _sync_collaborative_elements(owner_draft["sentences"], selected_version["sentences"])
            data["sentences"] = copy.deepcopy(owner_draft["sentences"])

    withdrawn = data.pop("withdrawn_grading", None) or {}
    my_record = withdrawn.get(user_id) if user_id else None
    data["can_restore_my_grading"] = bool(
        not is_owner and my_record and my_record.get("version_name") == _resolve_current_version_name(session))

    if not is_owner:
        # Blind review: the unpublished owner draft and peer ratings are never sent to graders.
        data.pop("owner_draft", None)
        _redact_peer_ratings_for_blind_review(data, user_id)

    return data


def _with_session_access_flags(
    session: Dict[str, Any],
    session_path: Optional[Path],
    user: Dict[str, Any],
) -> Dict[str, Any]:
    data = _session_for_user_view(session, user)
    session_id = str(data.get("session_id") or "").strip()
    data["root_session_id"] = session_id
    data["is_copy"] = False
    data["can_edit"] = _can_edit_session_directly(session, session_path, user)
    data["can_suggest"] = _can_suggest_session(session, session_path, user)
    data["can_approve"] = _can_approve_session(session, session_path, user)
    data["is_owner"] = _is_session_owner(session, session_path, user)
    return data


def _delete_sessions(session_ids: list[str]) -> int:
    normalized_ids = sorted({str(session_id).strip() for session_id in session_ids if str(session_id).strip()})
    if not normalized_ids:
        return 0

    if use_database_storage():
        return delete_sessions_db(normalized_ids)

    deleted = 0
    for sid in normalized_ids:
        json_path = _find_existing_session_path(sid)
        if json_path and json_path.exists():
            json_path.unlink()
            deleted += 1
    return deleted


def _sentence_groups_to_draft_sentences(sentence_groups: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Convert parser sentence groups into a saved draft sentence list."""
    sentences: list[Dict[str, Any]] = []
    sentence_id = 1

    for group in sentence_groups:
        versions = group.get("versions") or []
        selected_version_id = str(group.get("selected_version_id") or "").strip()

        selected_version = next(
            (v for v in versions if str(v.get("version_id") or "").strip() == selected_version_id),
            None,
        )
        if not selected_version and versions:
            selected_version = versions[0]

        raw_triples = selected_version.get("triples", []) if isinstance(selected_version, dict) else []
        triples: list[Dict[str, Any]] = []

        for idx, triple in enumerate(raw_triples, start=1):
            subject = str(triple.get("subject") or "").strip()
            predicate = str(triple.get("predicate") or "").strip()
            obj = str(triple.get("object") or "").strip()
            if not (subject and predicate and obj):
                continue

            triple_id = str(triple.get("id") or f"{sentence_id}_{idx}")
            triples.append({
                "id": triple_id,
                "subject": subject,
                "predicate": predicate,
                "object": obj,
                "grade": None,
                "is_placeholder": bool(triple.get("is_placeholder", False)),
                "note": str(triple.get("note") or ""),
            })

        if not triples:
            triples.append({
                "id": f"{sentence_id}_1",
                "subject": "[No Triples]",
                "predicate": "[None]",
                "object": "[None]",
                "grade": None,
                "is_placeholder": True,
                "note": "No triples provided in source file. Please use 'Suggest New Triple' to add annotations.",
            })

        sentence_text = str(group.get("sentence_text") or "").strip()
        if not sentence_text and isinstance(selected_version, dict):
            sentence_text = str(selected_version.get("sentence_candidate") or "").strip()

        sentences.append({
            "id": sentence_id,
            "text": sentence_text or "(no sentence text)",
            "suggestion": "",
            "sentence_comments": [],
            "comment_count": 0,
            "sentence_grade": None,
            "completeness": None,
            "external_relation": None,
            "triples": triples,
        })
        sentence_id += 1

    return sentences


def _merge_suggestions_lists(
    incoming_sugs: list,
    existing_sugs: list,
    user_id: Optional[str] = None,
    is_owner: bool = False,
) -> list:
    incoming_ids = {str(sug.get("id") or "").strip() for sug in incoming_sugs or [] if str(sug.get("id") or "").strip()}
    norm_user_id = str(user_id or "").strip()

    merged_sugs = {}
    
    # Pre-populate with existing suggestions that were not deleted
    for sug in existing_sugs or []:
        sug_id = str(sug.get("id") or "").strip()
        if not sug_id:
            continue
        sug_author_id = str(sug.get("user_id") or sug.get("suggested_by_id") or "").strip()
        # If deleted by author or owner, do not resurrect
        if (is_owner or (norm_user_id and sug_author_id == norm_user_id)) and sug_id not in incoming_ids:
            continue
        merged_sugs[sug_id] = json.loads(json.dumps(sug))
            
    # Merge incoming suggestions
    for sug in incoming_sugs or []:
        sug_id = str(sug.get("id") or "").strip()
        if not sug_id:
            continue
            
        if sug_id in merged_sugs:
            existing_sug = merged_sugs[sug_id]
            existing_sug["subject"] = sug.get("subject", existing_sug.get("subject"))
            existing_sug["predicate"] = sug.get("predicate", existing_sug.get("predicate"))
            existing_sug["object"] = sug.get("object", existing_sug.get("object"))
            existing_sug["reason"] = sug.get("reason", existing_sug.get("reason"))
            existing_sug["status"] = sug.get("status", existing_sug.get("status"))
            
            incoming_votes = sug.get("votes") or {}
            existing_votes = existing_sug.get("votes") or {}
            merged_votes = dict(existing_votes)
            for user_key, vote_val in incoming_votes.items():
                merged_votes[user_key] = vote_val
            existing_sug["votes"] = merged_votes
            
            incoming_replies = sug.get("replies") or []
            existing_replies = existing_sug.get("replies") or []
            incoming_reply_ids = {str(r.get("id")) for r in incoming_replies if r.get("id")}
            merged_replies = {
                str(r.get("id")): r for r in existing_replies if r.get("id")
                and (str(r.get("id")) in incoming_reply_ids
                     or not (is_owner or (norm_user_id and str(r.get("user_id") or "").strip() == norm_user_id)))
            }
            for r in incoming_replies:
                rid = str(r.get("id") or "").strip()
                if rid:
                    merged_replies[rid] = r
            existing_sug["replies"] = sorted(merged_replies.values(), key=lambda x: str(x.get("created_at") or ""))
        else:
            merged_sugs[sug_id] = json.loads(json.dumps(sug))
            
    return sorted(merged_sugs.values(), key=lambda x: str(x.get("created_at") or ""))


def _merge_existing_suggestions(
    incoming_session: Dict[str, Any],
    existing_session: Dict[str, Any],
    user: Optional[Dict[str, Any]] = None,
) -> None:
    """Keep suggestions and triple comments persisted across full-session saves without resurrecting deleted items."""
    if "versions" not in incoming_session:
        incoming_session["versions"] = [
            {
                "name": "Initial",
                "created_at": incoming_session.get("uploaded_at") or datetime.utcnow().isoformat(),
                "created_by": incoming_session.get("owner_user_id") or "",
                "sentences": incoming_session.get("sentences") or []
            }
        ]
        incoming_session["last_version_name"] = "Initial"
        incoming_session["current_version_name"] = "Initial"

    if "versions" not in existing_session:
        existing_session["versions"] = [
            {
                "name": "Initial",
                "created_at": existing_session.get("uploaded_at") or datetime.utcnow().isoformat(),
                "created_by": existing_session.get("owner_user_id") or "",
                "sentences": existing_session.get("sentences") or []
            }
        ]
        existing_session["last_version_name"] = "Initial"
        existing_session["current_version_name"] = "Initial"

    user_id = str((user or {}).get("id") or "").strip()
    is_owner = _is_session_owner(incoming_session, None, user) if user else False

    existing_versions = {
        v.get("name"): v
        for v in existing_session.get("versions", [])
        if v.get("name")
    }

    for version in incoming_session.get("versions", []):
        version_name = version.get("name")
        existing_version = existing_versions.get(version_name)
        if not existing_version:
            continue

        existing_sentences = {
            str(s.get("id")): s
            for s in existing_version.get("sentences", [])
            if s.get("id") is not None
        }

        for sentence in version.get("sentences", []):
            sentence_id = str(sentence.get("id") or "")
            existing_sentence = existing_sentences.get(sentence_id)
            if not existing_sentence:
                continue

            existing_triples = {
                str(t.get("id")): t
                for t in existing_sentence.get("triples", [])
                if t.get("id") is not None
            }

            for triple in sentence.get("triples", []):
                triple_id = str(triple.get("id") or "")
                existing_triple = existing_triples.get(triple_id)
                if not existing_triple:
                    continue

                triple["suggestions"] = _merge_suggestions_lists(
                    triple.get("suggestions") or [],
                    existing_triple.get("suggestions") or [],
                    user_id=user_id,
                    is_owner=is_owner,
                )
                triple["triple_comments"] = _merge_triple_comments(
                    triple.get("triple_comments"),
                    existing_triple.get("triple_comments"),
                    user_id=user_id,
                    is_owner=is_owner,
                )


def _merge_existing_sentence_comments(
    incoming_session: Dict[str, Any],
    existing_session: Dict[str, Any],
    user: Optional[Dict[str, Any]] = None,
) -> None:
    """Preserve and merge sentence comment threads across full-session saves without resurrecting deleted items."""
    if "versions" not in incoming_session:
        incoming_session["versions"] = [
            {
                "name": "Initial",
                "created_at": incoming_session.get("uploaded_at") or datetime.utcnow().isoformat(),
                "created_by": incoming_session.get("owner_user_id") or "",
                "sentences": incoming_session.get("sentences") or []
            }
        ]
        incoming_session["last_version_name"] = "Initial"
        incoming_session["current_version_name"] = "Initial"

    if "versions" not in existing_session:
        existing_session["versions"] = [
            {
                "name": "Initial",
                "created_at": existing_session.get("uploaded_at") or datetime.utcnow().isoformat(),
                "created_by": existing_session.get("owner_user_id") or "",
                "sentences": existing_session.get("sentences") or []
            }
        ]
        existing_session["last_version_name"] = "Initial"
        existing_session["current_version_name"] = "Initial"

    owner_fallback_user_id = str(existing_session.get("owner_user_id") or "").strip()
    owner_fallback_user_name = str(existing_session.get("owner_name") or "").strip()
    user_id = str((user or {}).get("id") or "").strip()
    is_owner = _is_session_owner(incoming_session, None, user) if user else False

    existing_versions = {
        v.get("name"): v
        for v in existing_session.get("versions", [])
        if v.get("name")
    }

    for version in incoming_session.get("versions", []):
        version_name = version.get("name")
        existing_version = existing_versions.get(version_name)

        existing_sentences = {
            str(s.get("id")): s
            for s in (existing_version or {}).get("sentences", [])
            if s.get("id") is not None
        }

        for sentence in version.get("sentences", []):
            sentence_id = str(sentence.get("id") or "")
            existing_sentence = existing_sentences.get(sentence_id)

            incoming_comments = _normalize_sentence_comments(
                sentence.get("sentence_comments"),
                fallback_text=str(sentence.get("suggestion") or ""),
                fallback_author=owner_fallback_user_name,
                fallback_user_id=owner_fallback_user_id,
                fallback_created_at=sentence.get("comment_created_at"),
            )

            if not existing_sentence:
                sentence["sentence_comments"] = incoming_comments
                sentence["comment_count"] = len(incoming_comments)
                if incoming_comments:
                    sentence["suggestion"] = incoming_comments[-1].get("text", "")
                continue

            existing_comments = _normalize_sentence_comments(
                existing_sentence.get("sentence_comments"),
                fallback_text=str(existing_sentence.get("suggestion") or ""),
                fallback_author=owner_fallback_user_name,
                fallback_user_id=owner_fallback_user_id,
                fallback_created_at=existing_sentence.get("comment_created_at"),
            )

            incoming_ids = {str(comment.get("id") or "").strip() for comment in incoming_comments if str(comment.get("id") or "").strip()}
            merged_by_id: Dict[str, Dict[str, Any]] = {}
            for comment in existing_comments:
                cid = str(comment.get("id") or "").strip()
                if not cid:
                    continue
                c_user = str(comment.get("user_id") or "").strip()
                if (is_owner or (user_id and c_user == user_id)) and cid not in incoming_ids:
                    continue
                merged_by_id[cid] = comment

            for comment in incoming_comments:
                comment_id = str(comment.get("id") or "").strip()
                if not comment_id:
                    continue
                if comment_id in merged_by_id:
                    existing_r = merged_by_id[comment_id].get("replies") or []
                    incoming_r = comment.get("replies") or []
                    incoming_r_ids = {str(r.get("id")) for r in incoming_r}
                    merged_replies_dict = {
                        str(r.get("id")): r for r in existing_r
                        if str(r.get("id")) in incoming_r_ids
                        or not (is_owner or (user_id and str(r.get("user_id") or "").strip() == user_id))
                    }
                    for r in incoming_r:
                        merged_replies_dict[str(r.get("id"))] = r
                    comment["replies"] = sorted(merged_replies_dict.values(), key=lambda row: str(row.get("created_at") or ""))
                merged_by_id[comment_id] = comment

            merged_comments = sorted(
                merged_by_id.values(),
                key=lambda row: str(row.get("created_at") or ""),
            )
            sentence["sentence_comments"] = merged_comments
            sentence["comment_count"] = len(merged_comments)
            if merged_comments:
                sentence["suggestion"] = merged_comments[-1].get("text", "")




# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

init_database(users_json_path=USERS_FILE, tokens_json_path=TOKENS_FILE, sessions_root=SESSIONS_ROOT)
# Demo accounts have published passwords, so they are created only when explicitly requested.
if os.getenv("SEED_DEFAULT_USERS", "").strip() == "1":
    ensure_default_users()

# Failed security-answer attempts per login (process-local), used to slow down guessing.
_RESET_FAILURES: Dict[str, list] = {}
_RESET_MAX_FAILURES = 5
_RESET_WINDOW_SECONDS = 15 * 60

# Failed login attempts per account (process-local), used the same way to slow down password guessing.
_LOGIN_FAILURES: Dict[str, list] = {}
_LOGIN_MAX_FAILURES = 10
_LOGIN_WINDOW_SECONDS = 15 * 60


def _invite_code_is_valid(code: str) -> bool:
    """Registration is by invitation: the code must match REGISTRATION_INVITE_CODE, and with no code set nobody can register."""
    expected = os.getenv("REGISTRATION_INVITE_CODE", "").strip()
    return bool(expected) and secrets.compare_digest(str(code or "").strip().encode(), expected.encode())


@app.post("/api/auth/register")
async def register(body: RegisterRequest):
    if not _invite_code_is_valid(body.invite_code):
        raise HTTPException(status_code=403, detail="Registration is by invitation only. Please enter a valid invite code.")

    email = norm_email(str(body.email))
    username = norm_username(body.username)

    if not is_valid_username(username):
        raise HTTPException(
            status_code=422,
            detail="Username must be 3-24 chars, start with a letter, and use only lowercase letters, numbers, or underscore.",
        )

    if get_user_by_email(email):
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    if get_user_by_username(username):
        raise HTTPException(status_code=409, detail="This username is already taken.")

    hashed = await run_in_threadpool(hash_password, body.password)
    users_data = load_users()

    user = {
        "id": str(uuid.uuid4()),
        "username": username,
        "name": body.name.strip(),
        "email": email,
        "password_salt": hashed["salt"],
        "password_hash": hashed["hash"],
        "created_at": datetime.utcnow().isoformat(),
        "security_question": body.security_question.strip(),
        "security_answer": hash_security_answer(body.security_answer),
    }

    users_data["users"].append(user)
    if use_database_storage():
        upsert_user_db(user)
    else:
        save_users(users_data)

    return {
        "ok": True,
        "message": "Account created successfully. Please log in.",
        "user": {
            "id": user["id"],
            "username": user["username"],
            "name": display_name(user),
            "email": user["email"],
            "security_question": user["security_question"]
        },
    }


@app.post("/api/auth/login")
async def login(body: AuthRequest):
    user = find_user_for_login(body.login)
    # Failures are counted per account, so a username and an email address share one limit.
    attempt_key = f"user:{user['id']}" if user else "login:" + str(body.login or "").strip().lower()
    now_ts = datetime.utcnow().timestamp()
    recent = [t for t in _LOGIN_FAILURES.get(attempt_key, []) if now_ts - t < _LOGIN_WINDOW_SECONDS]
    _LOGIN_FAILURES[attempt_key] = recent
    if len(recent) >= _LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=429, detail="Too many failed sign-in attempts. Try again in 15 minutes.")

    if not user or not await run_in_threadpool(
        verify_password, body.password, user["password_salt"], user["password_hash"]
    ):
        _LOGIN_FAILURES[attempt_key].append(now_ts)
        raise HTTPException(status_code=401, detail="Invalid username/email or password.")
    _LOGIN_FAILURES.pop(attempt_key, None)

    token = issue_token(user["id"])
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user["id"],
            "username": user.get("username") or "",
            "name": display_name(user),
            "email": user["email"],
            "security_question": user.get("security_question") or "",
        },
    }


@app.get("/api/auth/me")
async def me(user: Dict[str, Any] = Depends(current_user)):
    return {
        "id": user["id"],
        "username": user.get("username") or "",
        "name": display_name(user),
        "email": user["email"],
        "security_question": user.get("security_question") or "",
    }


@app.post("/api/auth/logout")
async def logout(creds: Optional[HTTPAuthorizationCredentials] = Depends(_AUTH_SCHEME)):
    if creds and creds.scheme.lower() == "bearer":
        revoke_token(creds.credentials)
    return {"ok": True}


@app.put("/api/auth/profile")
async def update_profile(
    body: UpdateProfileRequest,
    user: Dict[str, Any] = Depends(current_user),
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_AUTH_SCHEME),
):
    password_changed = False
    users_data = load_users()
    users = users_data.get("users", [])
    
    target = None
    for u in users:
        if u.get("id") == user["id"]:
            target = u
            break
            
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
        
    if body.name is not None:
        name_val = body.name.strip()
        if len(name_val) < 2 or len(name_val) > 80:
            raise HTTPException(status_code=422, detail="Name must be between 2 and 80 characters.")
        target["name"] = name_val
        
    if body.username is not None:
        username_val = norm_username(body.username)
        if username_val != norm_username(target.get("username", "")):
            if not is_valid_username(username_val):
                raise HTTPException(
                    status_code=422,
                    detail="Username must be 3-24 chars, start with a letter, and use lowercase letters, numbers, or underscore.",
                )
            if get_user_by_username(username_val):
                raise HTTPException(status_code=409, detail="This username is already taken.")
            target["username"] = username_val
            
    if body.email is not None:
        email_val = norm_email(body.email)
        if email_val != norm_email(target.get("email", "")):
            if not re.match(r"^[^@]+@[^@]+\.[^@]+$", email_val):
                raise HTTPException(status_code=422, detail="Invalid email format.")
            if get_user_by_email(email_val):
                raise HTTPException(status_code=409, detail="An account with this email already exists.")
            target["email"] = email_val
            
    if body.password is not None:
        pass_val = body.password
        if len(pass_val) < 8 or len(pass_val) > 128:
            raise HTTPException(status_code=422, detail="Password must be between 8 and 128 characters.")
        
        # Enforce security question validation to change password
        if not body.security_answer:
            raise HTTPException(status_code=400, detail="Security answer is required to change password.")
            
        if not verify_security_answer(body.security_answer, target.get("security_answer")):
            raise HTTPException(status_code=400, detail="Incorrect answer to security question.")

        hashed = hash_password(pass_val)
        target["password_salt"] = hashed["salt"]
        target["password_hash"] = hashed["hash"]
        password_changed = True

    answer_changes = (
        body.security_answer is not None and body.password is None
        and bool(body.security_answer.strip())
        and not verify_security_answer(body.security_answer, target.get("security_answer"))
    )
    question_changes = (
        body.security_question is not None and body.security_question.strip()
        and body.security_question.strip() != str(target.get("security_question") or "").strip()
    )
    if answer_changes or question_changes:
        if not body.current_password or not verify_password(
                body.current_password, target.get("password_salt", ""), target.get("password_hash", "")):
            raise HTTPException(status_code=400, detail="Enter your current password to change the security question.")

    if body.security_question is not None:
        q_val = body.security_question.strip()
        if q_val:
            if len(q_val) < 5 or len(q_val) > 255:
                raise HTTPException(status_code=422, detail="Security question must be between 5 and 255 characters.")
            target["security_question"] = q_val
            
    if body.security_answer is not None:
        a_val = body.security_answer.strip().lower()
        if a_val and not verify_security_answer(a_val, target.get("security_answer")):
            target["security_answer"] = hash_security_answer(a_val)
        elif a_val and not is_hashed_security_answer(target.get("security_answer")):
            target["security_answer"] = hash_security_answer(a_val)

    # Save updated user record
    if use_database_storage():
        upsert_user_db(target)
    else:
        save_users(users_data)

    if password_changed:
        # Other sessions opened with the old password end; the current one stays signed in.
        revoke_user_tokens(target["id"], keep_token=creds.credentials if creds else None)

    return {
        "ok": True,
        "message": "Profile updated successfully.",
        "user": {
            "id": target["id"],
            "username": target.get("username") or "",
            "name": display_name(target),
            "email": target["email"],
            "security_question": target.get("security_question") or "",
        }
    }


@app.post("/api/auth/forgot-password/question")
async def forgot_password_question(body: GetSecurityQuestionRequest):
    user = find_user_for_login(body.login)
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")
        
    question = user.get("security_question")
    if not question:
        raise HTTPException(
            status_code=400,
            detail="This account does not have a security question set. Please contact an administrator."
        )
        
    return {
        "ok": True,
        "login": body.login,
        "security_question": question
    }


@app.post("/api/auth/forgot-password/reset")
async def forgot_password_reset(body: ResetPasswordWithQuestionRequest):
    user = find_user_for_login(body.login)
    # Failures are counted per account, so a username and an email address share one limit.
    attempt_key = f"user:{user['id']}" if user else "login:" + str(body.login or "").strip().lower()
    now_ts = datetime.utcnow().timestamp()
    recent = [t for t in _RESET_FAILURES.get(attempt_key, []) if now_ts - t < _RESET_WINDOW_SECONDS]
    _RESET_FAILURES[attempt_key] = recent
    if len(recent) >= _RESET_MAX_FAILURES:
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in 15 minutes.")

    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")

    if not str(user.get("security_answer") or "").strip():
        raise HTTPException(
            status_code=400,
            detail="This account does not have a security question set."
        )

    if not await run_in_threadpool(verify_security_answer, body.answer, user.get("security_answer")):
        _RESET_FAILURES[attempt_key].append(now_ts)
        raise HTTPException(status_code=400, detail="Incorrect answer to security question.")
    _RESET_FAILURES.pop(attempt_key, None)

    new_password = body.password
    if len(new_password) < 8 or len(new_password) > 128:
        raise HTTPException(status_code=422, detail="Password must be between 8 and 128 characters.")

    hashed = await run_in_threadpool(hash_password, new_password)
    
    # Update user password in user data list
    users_data = load_users()
    users = users_data.get("users", [])
    
    target = None
    for u in users:
        if u.get("id") == user["id"]:
            target = u
            break
            
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
        
    target["password_salt"] = hashed["salt"]
    target["password_hash"] = hashed["hash"]
    if not is_hashed_security_answer(target.get("security_answer")):
        target["security_answer"] = hash_security_answer(body.answer)

    if use_database_storage():
        upsert_user_db(target)
    else:
        save_users(users_data)

    # Sessions opened with the old password end with the reset.
    revoke_user_tokens(user["id"])

    return {
        "ok": True,
        "message": "Password reset successfully. You can now log in."
    }


@app.post("/api/auth/delete-account")
async def delete_account(body: DeleteAccountRequest, user: Dict[str, Any] = Depends(current_user)):
    user_id = user["id"]
    users_data = load_users()
    users = users_data.get("users", [])
    
    target = None
    for u in users:
        if u.get("id") == user_id:
            target = u
            break
            
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
        
    # Verify password
    if not verify_password(body.password, target["password_salt"], target["password_hash"]):
        raise HTTPException(status_code=400, detail="Incorrect password.")
        
    # Verify security answer
    if not verify_security_answer(body.security_answer, target.get("security_answer")):
        raise HTTPException(status_code=400, detail="Incorrect answer to security question.")
        
    # Delete all user sessions, tokens, and records
    if use_database_storage():
        from database import SessionRecord, TokenRecord, UserRecord, SessionLocal
        with SessionLocal() as db:
            # Delete sessions owned by user
            db.query(SessionRecord).filter(SessionRecord.owner_user_id == user_id).delete(synchronize_session=False)
            # Delete tokens belonging to user
            db.query(TokenRecord).filter(TokenRecord.user_id == user_id).delete(synchronize_session=False)
            # Delete user record
            db.query(UserRecord).filter(UserRecord.id == user_id).delete(synchronize_session=False)
            db.commit()
    else:
        # Delete session files
        import shutil
        user_sessions_dir = SESSIONS_ROOT / user_id
        if user_sessions_dir.exists():
            shutil.rmtree(user_sessions_dir, ignore_errors=True)
            
        # Revoke user tokens
        tokens_data = load_tokens()
        tokens = tokens_data.get("tokens", {})
        tokens_to_keep = {
            t: data for t, data in tokens.items() if data.get("user_id") != user_id
        }
        tokens_data["tokens"] = tokens_to_keep
        save_tokens(tokens_data)
        
        # Delete user record from users list
        users_data["users"] = [u for u in users if u.get("id") != user_id]
        save_users(users_data)
        
    return {
        "ok": True,
        "message": "Account and all associated grading sessions have been deleted successfully."
    }

def _json_to_sentence_groups(payload: Dict[str, Any]) -> list[Dict[str, Any]]:
    """Convert a downloaded session JSON into sentence_groups for review."""
    if isinstance(payload.get("sentence_groups"), list):
        sentence_groups = payload["sentence_groups"]
        if not sentence_groups:
            raise ValueError("Uploaded JSON contains an empty 'sentence_groups' list.")
        return _validate_sentence_groups(sentence_groups)

    sentences = payload.get("sentences")
    if not isinstance(sentences, list):
        raise ValueError("JSON upload must contain either 'sentence_groups' or exported 'sentences'.")

    if not sentences:
        raise ValueError("Uploaded JSON contains no sentences.")

    groups: list[Dict[str, Any]] = []
    for idx, sentence in enumerate(sentences, start=1):
        if not isinstance(sentence, dict):
            raise ValueError(f"Sentence #{idx} must be an object.")

        sentence_text = str(
            sentence.get("text")
            or sentence.get("sentence_text")
            or sentence.get("sentence")
            or sentence.get("sentence_candidate")
            or ""
        ).strip()
        if not sentence_text:
            raise ValueError(f"Sentence #{idx} is missing required sentence text.")

        triples = sentence.get("triples")
        if not isinstance(triples, list):
            triples = []

        version_triples = []
        if not triples:
            version_triples.append({
                "id": f"{idx}_1_1",
                "subject": "[No Triples]",
                "predicate": "[None]",
                "object": "[None]",
                "is_placeholder": True,
                "note": "No triples provided in source file. Please use 'Suggest New Triple' to add annotations.",
            })
        else:
            for ti, triple in enumerate(triples, start=1):
                if not isinstance(triple, dict):
                    raise ValueError(f"Sentence #{idx}, triple #{ti} must be an object.")

                subject = str(triple.get("subject") or "").strip()
                predicate = str(triple.get("predicate") or "").strip()
                obj = str(triple.get("object") or "").strip()
                if not subject or not predicate or not obj:
                    raise ValueError(
                        f"Sentence #{idx}, triple #{ti} must include non-empty subject, predicate, and object."
                    )

                version_triples.append({
                    "id": str(triple.get("id") or f"{idx}_1_{ti}"),
                    "subject": subject,
                    "predicate": predicate,
                    "object": obj,
                    "is_placeholder": bool(triple.get("is_placeholder", False)),
                    "note": str(triple.get("note") or ""),
                })

        groups.append({
            "group_id": idx,
            "sentence_text": sentence_text,
            "selected_version_id": f"{idx}_1",
            "versions": [
                {
                    "version_id": f"{idx}_1",
                    "version_label": "Imported",
                    "sentence_candidate": sentence_text,
                    "triples": version_triples,
                }
            ],
        })

    return groups


def _validate_sentence_groups(sentence_groups: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    if not isinstance(sentence_groups, list):
        raise ValueError("'sentence_groups' must be a list.")

    for gi, group in enumerate(sentence_groups, start=1):
        if not isinstance(group, dict):
            raise ValueError(f"Sentence group #{gi} must be an object.")

        sentence_text = str(
            group.get("sentence_text")
            or group.get("text")
            or group.get("sentence")
            or ""
        ).strip()
        if not sentence_text:
            raise ValueError(f"Sentence group #{gi} is missing required sentence text.")

        versions = group.get("versions")
        if not isinstance(versions, list) or not versions:
            raise ValueError(f"Sentence group #{gi} must contain at least one version.")

        for vi, version in enumerate(versions, start=1):
            if not isinstance(version, dict):
                raise ValueError(f"Sentence group #{gi}, version #{vi} must be an object.")

            triples = version.get("triples")
            if not isinstance(triples, list):
                triples = []

            if not triples:
                version["triples"] = [{
                    "id": f"{gi}_{vi}_1",
                    "subject": "[No Triples]",
                    "predicate": "[None]",
                    "object": "[None]",
                    "is_placeholder": True,
                    "note": "No triples provided in source file. Please use 'Suggest New Triple' to add annotations.",
                }]
            else:
                for ti, triple in enumerate(triples, start=1):
                    if not isinstance(triple, dict):
                        raise ValueError(
                            f"Sentence group #{gi}, version #{vi}, triple #{ti} must be an object."
                        )
                    subject = str(triple.get("subject") or "").strip()
                    predicate = str(triple.get("predicate") or "").strip()
                    obj = str(triple.get("object") or "").strip()
                    if not subject or not predicate or not obj:
                        raise ValueError(
                            f"Sentence group #{gi}, version #{vi}, triple #{ti} must include non-empty subject, predicate, and object."
                        )

    return sentence_groups


def _parse_uploaded_json(file_bytes: bytes) -> list[Dict[str, Any]]:
    try:
        payload = json.loads(file_bytes.decode("utf-8-sig"))
    except Exception:
        try:
            payload = json.loads(file_bytes.decode("latin-1"))
        except Exception as exc:
            raise ValueError(f"Invalid JSON upload: {str(exc)}")

    if isinstance(payload, list) and len(payload) > 0:
        first_item = payload[0]
        is_flat_triples = isinstance(first_item, dict) and "subject" in first_item and "predicate" in first_item and "object" in first_item
        
        if is_flat_triples:
            grouped_sentences = []
            sentence_index = {}
            for idx, item in enumerate(payload):
                if not isinstance(item, dict):
                    continue
                s_text = str(
                    item.get("sentence")
                    or item.get("text")
                    or item.get("sentence_text")
                    or item.get("sentence_candidate")
                    or ""
                ).strip()
                if not s_text:
                    s_text = f"Untitled Sentence {idx+1}"
                
                triple_obj = {
                    "id": str(item.get("id") or f"tpl-{idx}"),
                    "subject": str(item.get("subject") or "").strip(),
                    "predicate": str(item.get("predicate") or "").strip(),
                    "object": str(item.get("object") or "").strip(),
                }
                
                if s_text in sentence_index:
                    target_idx = sentence_index[s_text]
                    grouped_sentences[target_idx]["triples"].append(triple_obj)
                else:
                    new_sent = {
                        "text": s_text,
                        "triples": [triple_obj]
                    }
                    sentence_index[s_text] = len(grouped_sentences)
                    grouped_sentences.append(new_sent)
            payload = {"sentences": grouped_sentences}
        else:
            is_group = isinstance(first_item, dict) and "versions" in first_item
            if is_group:
                payload = {"sentence_groups": payload}
            else:
                payload = {"sentences": payload}

    if not isinstance(payload, dict):
        raise ValueError("Uploaded JSON must be an object at the top level.")

    return _json_to_sentence_groups(payload)


@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...), user: Dict[str, Any] = Depends(current_user)):
    """Parse an uploaded file, save an owner draft, and return sentence-group data for review."""
    allowed_extensions = {".csv", ".xlsx", ".xls", ".json"}
    suffix = Path(file.filename).suffix.lower()
    if suffix not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{suffix}'. Allowed: {', '.join(sorted(allowed_extensions))}",
        )

    file_bytes = await file.read(_MAX_BODY_BYTES + 1)
    if len(file_bytes) > _MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="File is too large (limit 10 MB).")

    try:
        if suffix == ".json":
            sentence_groups = _parse_uploaded_json(file_bytes)
        else:
            sentence_groups = parse_file_rich(file_bytes, file.filename)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=422, detail="Failed to parse file. Check that it is a valid CSV, Excel, or JSON file.")

    if not sentence_groups:
        raise HTTPException(
            status_code=422,
            detail="No sentence-triple groups found in the file. "
                   "Ensure sentences appear in column 8 (index 7) and "
                   "triples in columns 1–3 (index 0–2).",
        )

    session_id = str(uuid.uuid4())
    uploaded_at = datetime.utcnow().isoformat()

    draft_session = {
        "session_id": session_id,
        "source_filename": file.filename,
        "uploaded_at": uploaded_at,
        "sentences": _sentence_groups_to_draft_sentences(sentence_groups),
        "manual_mode": False,
        "owner_user_id": user.get("id", ""),
        "owner_name": display_name(user),
        "owner_email": norm_email(user.get("email", "")),
        "owner_username": norm_username(user.get("username", "")),
        "root_session_id": session_id,
        "is_copy": False,
    }
    _save_loaded_session(None, draft_session, owner_user_id=user.get("id", ""))

    return {
        "session_id":       session_id,
        "source_filename":  file.filename,
        "uploaded_at":      uploaded_at,
        "total_groups":     len(sentence_groups),
        "sentence_groups":  sentence_groups,
        "draft_saved":      True,
    }


def _publish_new_version(
    session: Dict[str, Any],
    new_version_name: str,
    incoming_sentences: list,
    user: Dict[str, Any]
) -> Dict[str, Any]:
    user_id = str(user.get("id") or "").strip()
    user_display = display_name(user)
    now_iso = datetime.utcnow().isoformat()

    # Get the previous published version to compare against for diffs and grade resets
    versions = session.get("versions") or []
    prev_version = versions[-1] if versions else None
    prev_sentences = prev_version.get("sentences", []) if prev_version else []


    # Map previous sentences by ID and triples by (sentence ID, triple ID); triple IDs need not be unique across sentences.
    prev_sentence_map: Dict[str, Dict[str, Any]] = {
        str(s.get("id")): s for s in prev_sentences if s.get("id") is not None
    }
    prev_triple_map: Dict[tuple, Dict[str, Any]] = {}
    for s in prev_sentences:
        for t in s.get("triples", []):
            tid = str(t.get("id") or "").strip()
            if tid:
                prev_triple_map[(str(s.get("id")), tid)] = t

    _restore_unsent_fields(incoming_sentences, prev_sentences)

    published_sentences = []
    for s in incoming_sentences:
        sentence_copy = dict(s)
        prev_s = prev_sentence_map.get(str(s.get("id")))
        # Sentence-level ratings come from the previous version, never from the request.
        for key in _SENTENCE_RATING_KEYS:
            if prev_s is not None and key in prev_s:
                sentence_copy[key] = copy.deepcopy(prev_s[key])
            else:
                sentence_copy.pop(key, None)
        sentence_changed = prev_s is None
        sentence_copy["sentence_comments"] = []
        sentence_copy["comment_count"] = 0
        sentence_copy["suggestion"] = ""
        new_triples = []
        for t in s.get("triples", []):
            # Proposed new triples the owner has not approved do not carry into the new version
            if (t.get("is_new_suggestion") or t.get("is_suggested")) and str(t.get("status", "")).lower() != "approved":
                continue
            t_copy = dict(t)
            # Clear previous version's comments and suggestions in new version
            t_copy["triple_comments"] = []
            t_copy["suggestions"] = []

            tid = str(t.get("id") or "").strip()
            prev_t = prev_triple_map.get((str(s.get("id")), tid))
            # Removal requests the owner has not decided stay open, taken from the stored copy
            t_copy["marked_for_removal"] = bool((prev_t or {}).get("marked_for_removal"))
            t_copy["removal_reason"] = (prev_t or {}).get("removal_reason") or ""
            t_copy["removal_requests"] = copy.deepcopy((prev_t or {}).get("removal_requests") or {})
            t_copy["marked_for_removal_by"] = (prev_t or {}).get("marked_for_removal_by")
            t_copy["marked_for_removal_by_name"] = (prev_t or {}).get("marked_for_removal_by_name")
            current_sig = _triple_sig(t)

            def _grades_for_current_wording(wording_changed: bool) -> Dict[str, Any]:
                """Grades from the stored working copy that were given for the triple's current wording."""
                # A grade without a recorded wording predates wording signatures; it cannot refer to the
                # current wording if an approved revision changed the triple in place this round.
                revised_in_place = any(
                    isinstance(sug, dict) and sug.get("status") == "approved"
                    and isinstance(sug.get("approved_from"), dict)
                    and _triple_sig(sug["approved_from"]) != current_sig
                    for sug in ((prev_t or {}).get("suggestions") or [])
                )
                kept = {}
                for uid, entry in ((prev_t or {}).get("grades_by_user") or {}).items():
                    sig = entry.get("triple_sig") if isinstance(entry, dict) else None
                    if sig == current_sig or (sig is None and not wording_changed and not revised_in_place):
                        kept[uid] = entry
                return kept

            if not prev_t:
                sentence_changed = True
                # NEW TRIPLE in this published version: reset grades & mark new
                t_copy["is_new_in_version"] = True
                t_copy["is_modified_in_version"] = False
                t_copy["diff_hint"] = ["Newly added in this version"]
                t_copy["grade"] = None
                t_copy["author"] = None
                t_copy["grades_by_user"] = {}
                t_copy["graded_at"] = None
            else:
                prev_sub = str(prev_t.get("subject") or "").strip()
                prev_pred = str(prev_t.get("predicate") or "").strip()
                prev_obj = str(prev_t.get("object") or "").strip()

                curr_sub = str(t.get("subject") or "").strip()
                curr_pred = str(t.get("predicate") or "").strip()
                curr_obj = str(t.get("object") or "").strip()

                sub_changed = (curr_sub != prev_sub)
                pred_changed = (curr_pred != prev_pred)
                obj_changed = (curr_obj != prev_obj)

                if sub_changed or pred_changed or obj_changed:
                    sentence_changed = True
                    hints = []
                    if sub_changed:
                        hints.append(f"Subject changed from '{prev_sub}' to '{curr_sub}'")
                    if pred_changed:
                        hints.append(f"Predicate changed from '{prev_pred}' to '{curr_pred}'")
                    if obj_changed:
                        hints.append(f"Object changed from '{prev_obj}' to '{curr_obj}'")

                    t_copy["is_modified_in_version"] = True
                    t_copy["is_new_in_version"] = False
                    t_copy["diff_hint"] = hints
                    # MODIFIED TRIPLE: only grades given for the new wording carry over
                    t_copy["grade"] = None
                    t_copy["author"] = None
                    t_copy["grades_by_user"] = _grades_for_current_wording(True)
                    t_copy["graded_at"] = None
                else:
                    # SAME WORDING AS THE STORED COPY: keep grades given for this wording; grades given
                    # for an earlier wording (a revision applied before publication) are dropped.
                    kept = _grades_for_current_wording(False)
                    stale = len((prev_t.get("grades_by_user") or {})) - len(kept)
                    t_copy["grades_by_user"] = kept
                    if stale:
                        sentence_changed = True
                        t_copy["is_modified_in_version"] = True
                        t_copy["is_new_in_version"] = False
                        t_copy["diff_hint"] = ["Wording changed after it was graded"]
                        t_copy["grade"] = None
                        t_copy["author"] = None
                        t_copy["graded_at"] = None
                    else:
                        t_copy["is_modified_in_version"] = False
                        t_copy["is_new_in_version"] = False
                        t_copy.pop("diff_hint", None)
                        t_copy["grade"] = prev_t.get("grade")
                        t_copy["author"] = prev_t.get("author")
                        t_copy["graded_at"] = prev_t.get("graded_at")

            new_triples.append(t_copy)
        sentence_copy["triples"] = new_triples
        if prev_s is not None:
            kept_ids = {str(t.get("id") or "").strip() for t in new_triples}
            if any(str(t.get("id") or "").strip() not in kept_ids
                   for t in prev_s.get("triples", []) if _counts_for_sentence_sig(t)):
                sentence_changed = True
        # Sentence ratings carry over only if they were given for the sentence's current triple set
        # (or, for older ratings without a record of that set, if the triples did not change).
        current_sentence_sig = _sentence_sig(sentence_copy)
        for key in ("completeness_by_user", "external_relation_by_user"):
            kept = {}
            for uid, entry in (sentence_copy.get(key) or {}).items():
                sig = entry.get("triples_sig") if isinstance(entry, dict) else None
                if sig == current_sentence_sig or (sig is None and not sentence_changed):
                    kept[uid] = entry
            sentence_copy[key] = kept
        if sentence_changed:
            sentence_copy["completeness"] = None
            sentence_copy["external_relation"] = None
            sentence_copy["relation"] = None
        published_sentences.append(sentence_copy)

    new_version_obj = {
        "name": new_version_name,
        "created_at": now_iso,
        "created_by": user_display,
        "sentences": copy.deepcopy(published_sentences),
        "is_published": True,
    }

    if "versions" not in session or not isinstance(session["versions"], list):
        session["versions"] = []

    existing_idx = next((i for i, v in enumerate(session["versions"]) if v.get("name") == new_version_name), None)
    if existing_idx is not None:
        session["versions"][existing_idx] = new_version_obj
    else:
        session["versions"].append(new_version_obj)

    session["current_version_name"] = new_version_name
    session["last_version_name"] = new_version_name
    session["sentences"] = published_sentences
    session["owner_draft"] = None  # Clear owner draft after successful publish

    # Push notification for all users
    if "notifications" not in session or not isinstance(session["notifications"], list):
        session["notifications"] = []

    session["notifications"].append({
        "id": f"notif-pub-{uuid.uuid4()}",
        "type": "version_published",
        "version_name": new_version_name,
        "published_by": user_display,
        "created_at": now_iso,
        "message": f"Owner {user_display} published a new version: '{new_version_name}'",
        "read_by": [user_id],
    })

    return session


def _sync_collaborative_elements(target_sentences: list, source_sentences: list) -> None:
    source_sentence_map = {s.get("id"): s for s in source_sentences if s.get("id") is not None}
    
    for target_sent in target_sentences:
        sid = target_sent.get("id")
        source_sent = source_sentence_map.get(sid)
        if not source_sent:
            continue
            
        for key in (
            "sentence_comments",
            "completeness_by_user",
            "external_relation_by_user",
            "completeness",
            "external_relation",
            "completeness_updated_at",
            "external_relation_updated_at",
            "comment_count",
            "completeness_count",
            "completeness_average",
            "external_relation_count",
            "external_relation_average",
        ):
            if key in source_sent:
                target_sent[key] = json.loads(json.dumps(source_sent[key]))
                
        source_triple_map = {str(t.get("id") or t.get("triple_id") or "").strip(): t for t in source_sent.get("triples", []) if t.get("id") is not None or t.get("triple_id") is not None}
        
        for target_triple in target_sent.get("triples", []):
            tid = str(target_triple.get("id") or target_triple.get("triple_id") or "").strip()
            source_triple = source_triple_map.get(tid)
            if not source_triple:
                continue
                
            for key in (
                "triple_comments",
                "grades_by_user",
                "grade",
                "author",
                "graded_at",
                "is_new_suggestion",
                "status",
                "suggested_by",
                "suggested_by_id",
                "suggested_by_name",
                "approved_by",
                "approved_at",
                "marked_for_removal",
                "marked_for_removal_by",
                "marked_for_removal_by_name",
                "removal_reason",
                "removal_requests",
                "suggestions",
            ):
                if key in source_triple:
                    target_triple[key] = json.loads(json.dumps(source_triple[key]))
            # A pending grader-proposed triple is still being written by its grader, so take its text too.
            if source_triple.get("is_new_suggestion") and source_triple.get("status") != "approved":
                for key in ("subject", "predicate", "object"):
                    if key in source_triple:
                        target_triple[key] = source_triple[key]

        # Also preserve any collaborative suggested triples from source_sent not yet in target_sent
        target_triple_ids = {str(t.get("id") or t.get("triple_id") or "").strip() for t in target_sent.get("triples", [])}
        for source_triple in source_sent.get("triples", []):
            stid = str(source_triple.get("id") or source_triple.get("triple_id") or "").strip()
            # Only grader-proposed triples: the owner's own triples may have been renumbered or deleted.
            if stid and stid not in target_triple_ids and source_triple.get("is_new_suggestion"):
                target_sent.setdefault("triples", []).append(copy.deepcopy(source_triple))


def _has_owner_manual_modifications(incoming_sentences: list, existing_sentences: list) -> bool:
    existing_triples = {}
    for s in existing_sentences:
        for t in s.get("triples", []):
            tid = str(t.get("id") or "").strip()
            if tid:
                existing_triples[(str(s.get("id")), tid)] = t

    incoming_triples = {}
    for s in incoming_sentences:
        for t in s.get("triples", []):
            tid = str(t.get("id") or "").strip()
            if tid:
                incoming_triples[(str(s.get("id")), tid)] = t

    for tid, incoming_t in incoming_triples.items():
        existing_t = existing_triples.get(tid)
        if not existing_t:
            # Manual addition by owner
            if not incoming_t.get("is_new_suggestion", False):
                return True
        else:
            # Existing triple text change manually by owner
            text_changed = (
                incoming_t.get("subject") != existing_t.get("subject")
                or incoming_t.get("predicate") != existing_t.get("predicate")
                or incoming_t.get("object") != existing_t.get("object")
            )
            if text_changed:
                has_approved_sug = False
                for sug in existing_t.get("suggestions", []):
                    if (
                        sug.get("subject") == incoming_t.get("subject")
                        and sug.get("predicate") == incoming_t.get("predicate")
                        and sug.get("object") == incoming_t.get("object")
                    ):
                        has_approved_sug = True
                        break
                if not has_approved_sug:
                    return True

    for tid, existing_t in existing_triples.items():
        if tid not in incoming_triples:
            # Manual deletion by owner (ignore marked for removal, corrected triples, or suggestions)
            if not existing_t.get("marked_for_removal", False) and not existing_t.get("is_corrected", False) and not existing_t.get("is_new_suggestion", False):
                return True

    return False


# ---------------------------------------------------------------------------
# Save integrity: what each role may change through a full-session save
# ---------------------------------------------------------------------------

_SPO_KEYS = ("subject", "predicate", "object")
_TRIPLE_RATING_KEYS = ("grades_by_user", "grade", "author", "graded_at")
_SENTENCE_RATING_KEYS = (
    "completeness_by_user", "external_relation_by_user", "completeness", "external_relation", "relation",
    "completeness_updated_at", "external_relation_updated_at",
)


def _spo_tuple(triple: Dict[str, Any]) -> tuple:
    return tuple(str(triple.get(k) or "").strip() for k in _SPO_KEYS)


def _identity_keys(user: Dict[str, Any]) -> set:
    """Names under which the frontend records this user's votes (the unique username / display name)."""
    keys = {display_name(user), norm_username(user.get("username") or "")}
    return {k for k in keys if k}


def _removal_requests(triple: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Deletion requests on a triple, one per grader; data with only the single flag counts as one request."""
    raw = triple.get("removal_requests")
    if isinstance(raw, dict):
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict) and str(k).strip()}
    if triple.get("marked_for_removal"):
        uid = str(triple.get("marked_for_removal_by") or "").strip() or "legacy"
        return {uid: {"user_id": uid, "user_name": triple.get("marked_for_removal_by_name") or "Grader",
                      "reason": triple.get("removal_reason") or "Requested removal", "requested_at": None}}
    return {}


def _set_removal_requests(triple: Dict[str, Any], requests: Dict[str, Dict[str, Any]]) -> None:
    """Stores the requests and keeps the single-request fields (first request) in sync for older readers."""
    triple["removal_requests"] = requests
    first = min(requests.values(), key=lambda r: str(r.get("requested_at") or ""), default=None)
    triple["marked_for_removal"] = first is not None
    triple["marked_for_removal_by"] = first.get("user_id") if first else None
    triple["marked_for_removal_by_name"] = first.get("user_name") if first else None
    triple["removal_reason"] = (first.get("reason") or "Requested removal") if first else ""


def _merge_removal_requests(triple: Dict[str, Any], existing_triple: Dict[str, Any], user_id: str,
                            user_name: str, is_owner: bool) -> None:
    """A grader adds or withdraws only their own deletion request; the owner can also withdraw others'."""
    existing = _removal_requests(existing_triple or {})
    if isinstance(triple.get("removal_requests"), dict):
        incoming = _removal_requests(triple)
    else:
        incoming = dict(existing)
        if triple.get("marked_for_removal") and not existing:
            incoming[user_id] = {"reason": triple.get("removal_reason")}
        elif not triple.get("marked_for_removal"):
            incoming = {} if is_owner else {k: v for k, v in existing.items() if k != user_id}
    if is_owner:
        merged = {k: v for k, v in existing.items() if k in incoming}
    else:
        merged = {k: v for k, v in existing.items() if k != user_id}
    if user_id in incoming:
        merged[user_id] = {
            "user_id": user_id,
            "user_name": user_name,
            "reason": str(incoming[user_id].get("reason") or "Requested removal"),
            "requested_at": (existing.get(user_id) or {}).get("requested_at") or datetime.utcnow().isoformat(),
        }
    _set_removal_requests(triple, merged)


def _is_own_item(item: Any, user_id: str, names: set) -> bool:
    return isinstance(item, dict) and (
        str(item.get("user_id") or "").strip() == user_id or str(item.get("author") or "").strip() in names)


def _strip_thread(items: list, user_id: str, names: set, path: list, sink: list, base: Dict[str, Any]) -> list:
    """Removes the user's comments or replies (with everything nested under them) and records them."""
    kept = []
    for index, item in enumerate(items or []):
        if _is_own_item(item, user_id, names):
            sink.append({**base, "path": path, "index": index, "item": copy.deepcopy(item)})
            continue
        if isinstance(item, dict) and isinstance(item.get("replies"), list):
            item["replies"] = _strip_thread(item["replies"], user_id, names, path + [str(item.get("id"))], sink, base)
        kept.append(item)
    return kept


def _strip_user_work(sentences: list, user: Dict[str, Any]) -> list:
    """Removes a grader's own work from a list of sentences and returns what was removed.

    Removed: grades, sentence ratings, votes, deletion requests, comments and replies, and suggestions
    and proposed triples that the owner has not approved. Approved items stay in the benchmark.
    """
    user_id = str(user.get("id") or "").strip()
    names = _identity_keys(user)
    removed: list = []
    for s in sentences or []:
        sid = str(s.get("id"))
        for key in ("completeness_by_user", "external_relation_by_user"):
            ratings = s.get(key)
            if isinstance(ratings, dict) and user_id in ratings:
                removed.append({"kind": "sentence_rating", "sid": sid, "key": key, "entry": ratings.pop(user_id)})
        if isinstance(s.get("sentence_comments"), list):
            s["sentence_comments"] = _strip_thread(
                s["sentence_comments"], user_id, names, [], removed, {"kind": "thread", "sid": sid, "tid": None, "sug_id": None})
        kept_triples = []
        for t_index, t in enumerate(s.get("triples") or []):
            tid = str(t.get("id"))
            if (t.get("is_new_suggestion") and t.get("status") != "approved"
                    and str(t.get("suggested_by_id") or "").strip() == user_id):
                removed.append({"kind": "triple", "sid": sid, "index": t_index, "item": copy.deepcopy(t)})
                continue
            grades = t.get("grades_by_user")
            if isinstance(grades, dict) and user_id in grades:
                legacy = None
                if str(t.get("author") or "").strip() in names:
                    legacy = {k: t.get(k) for k in ("grade", "author", "graded_at")}
                    t["grade"], t["author"] = None, None
                    t.pop("graded_at", None)
                removed.append({"kind": "grade", "sid": sid, "tid": tid, "entry": grades.pop(user_id), "legacy": legacy})
            requests = _removal_requests(t)
            if user_id in requests:
                removed.append({"kind": "removal_request", "sid": sid, "tid": tid, "entry": requests.pop(user_id)})
                _set_removal_requests(t, requests)
            if isinstance(t.get("triple_comments"), list):
                t["triple_comments"] = _strip_thread(
                    t["triple_comments"], user_id, names, [], removed, {"kind": "thread", "sid": sid, "tid": tid, "sug_id": None})
            if isinstance(t.get("suggestions"), list):
                kept_suggestions = []
                for s_index, sug in enumerate(t["suggestions"]):
                    if _is_own_item(sug, user_id, names) and sug.get("status") != "approved":
                        removed.append({"kind": "suggestion", "sid": sid, "tid": tid, "index": s_index, "item": copy.deepcopy(sug)})
                        continue
                    if isinstance(sug, dict):
                        votes = sug.get("votes")
                        if isinstance(votes, dict):
                            for key in [k for k in votes if k in names or k == user_id]:
                                removed.append({"kind": "vote", "sid": sid, "tid": tid, "sug_id": str(sug.get("id")),
                                                "key": key, "value": votes.pop(key)})
                        if isinstance(sug.get("replies"), list):
                            sug["replies"] = _strip_thread(sug["replies"], user_id, names, [], removed,
                                                           {"kind": "thread", "sid": sid, "tid": tid, "sug_id": str(sug.get("id"))})
                    kept_suggestions.append(sug)
                t["suggestions"] = kept_suggestions
            kept_triples.append(t)
        if "triples" in s:
            s["triples"] = kept_triples
    return removed


def _restore_user_work(sentences: list, user_id: str, removed: list) -> int:
    """Puts removed work back where its place still exists; never overwrites anything newer."""
    by_sid = {str(s.get("id")): s for s in sentences or []}

    def find(items, item_id):
        return next((x for x in items or [] if isinstance(x, dict) and str(x.get("id")) == str(item_id)), None)

    restored = 0
    for r in removed:
        s = by_sid.get(r["sid"])
        if s is None:
            continue
        kind = r["kind"]
        if kind == "triple":
            triples = s.setdefault("triples", [])
            if find(triples, r["item"].get("id")) is None:
                triples.insert(min(r["index"], len(triples)), copy.deepcopy(r["item"]))
                restored += 1
            continue
        if kind == "sentence_rating":
            ratings = s.get(r["key"]) if isinstance(s.get(r["key"]), dict) else {}
            if user_id not in ratings:
                ratings[user_id] = r["entry"]
                s[r["key"]] = ratings
                restored += 1
            continue
        t = find(s.get("triples"), r["tid"]) if r.get("tid") is not None else None
        if kind == "thread":
            if r["tid"] is None:
                container = s.setdefault("sentence_comments", [])
            elif t is None:
                continue
            elif r["sug_id"] is not None:
                sug = find(t.get("suggestions"), r["sug_id"])
                if sug is None:
                    continue
                container = sug.setdefault("replies", [])
            else:
                container = t.setdefault("triple_comments", [])
            for parent_id in r["path"]:
                parent = find(container, parent_id)
                if parent is None:
                    container = None
                    break
                container = parent.setdefault("replies", [])
            if container is not None and find(container, r["item"].get("id")) is None:
                container.insert(min(r["index"], len(container)), copy.deepcopy(r["item"]))
                restored += 1
            continue
        if t is None:
            continue
        if kind == "grade":
            grades = t.get("grades_by_user") if isinstance(t.get("grades_by_user"), dict) else {}
            if user_id not in grades:
                grades[user_id] = r["entry"]
                t["grades_by_user"] = grades
                if r.get("legacy") and t.get("author") is None:
                    t.update(r["legacy"])
                restored += 1
        elif kind == "removal_request":
            requests = _removal_requests(t)
            if user_id not in requests:
                requests[user_id] = r["entry"]
                _set_removal_requests(t, requests)
                restored += 1
        elif kind == "suggestion":
            suggestions = t.setdefault("suggestions", [])
            if find(suggestions, r["item"].get("id")) is None:
                suggestions.insert(min(r["index"], len(suggestions)), copy.deepcopy(r["item"]))
                restored += 1
        elif kind == "vote":
            sug = find(t.get("suggestions"), r["sug_id"])
            if sug is not None:
                votes = sug.get("votes") if isinstance(sug.get("votes"), dict) else {}
                if r["key"] not in votes:
                    votes[r["key"]] = r["value"]
                    sug["votes"] = votes
                    restored += 1
    return restored


def _triple_sig(triple: Dict[str, Any]) -> str:
    """The wording a grade refers to."""
    return "|".join(_spo_tuple(triple))


def _counts_for_sentence_sig(triple: Dict[str, Any]) -> bool:
    return not (triple.get("is_new_suggestion") and triple.get("status") != "approved")


def _sentence_sig(sentence: Dict[str, Any]) -> str:
    """The set of triples a completeness or external-relation rating refers to."""
    return "\n".join(sorted(_triple_sig(t) for t in sentence.get("triples", []) or [] if _counts_for_sentence_sig(t)))


def _resolve_current_version_name(session: Dict[str, Any]) -> str:
    """The active version: the stored name if it still exists, otherwise the latest version."""
    names = [v.get("name") for v in session.get("versions", []) or [] if v.get("name")]
    stored = session.get("current_version_name") or "Initial"
    if stored in names or not names:
        return stored
    return names[-1]


def _by_id(items: Any) -> Dict[str, Dict[str, Any]]:
    return {str(i.get("id")): i for i in (items or []) if isinstance(i, dict) and i.get("id") is not None}


def _restore_unsent_fields(incoming_sentences: list, reference_sentences: list) -> None:
    """Copies back fields that the client does not send (e.g. raw_bel, polarity, modality, sentence_id)."""
    ref_sentences = _by_id(reference_sentences)
    for sentence in incoming_sentences or []:
        ref_s = ref_sentences.get(str(sentence.get("id")))
        if not ref_s:
            continue
        for key, value in ref_s.items():
            if key not in sentence and key != "triples":
                sentence[key] = copy.deepcopy(value)
        ref_triples = _by_id(ref_s.get("triples"))
        for triple in sentence.get("triples", []) or []:
            ref_t = ref_triples.get(str(triple.get("id")))
            if not ref_t:
                continue
            for key, value in ref_t.items():
                if key not in triple:
                    triple[key] = copy.deepcopy(value)


def _keep_pending_suggestion_text(incoming_sentences: list, reference_sentences: list) -> None:
    """A grader's pending proposed triple keeps the text stored on the server.

    The owner's page can be older than the grader's latest edit, so approving from it must not send
    the grader's triple back with outdated text. Triples the owner edits stop being suggestions
    (is_new_suggestion is cleared), so the owner's own edits are not affected.
    """
    ref_sentences = _by_id(reference_sentences)
    for sentence in incoming_sentences or []:
        ref_triples = _by_id((ref_sentences.get(str(sentence.get("id"))) or {}).get("triples"))
        for triple in sentence.get("triples", []) or []:
            ref_t = ref_triples.get(str(triple.get("id")))
            if (ref_t and triple.get("is_new_suggestion") and ref_t.get("is_new_suggestion")
                    and ref_t.get("status") != "approved"):
                for key in ("subject", "predicate", "object"):
                    if key in ref_t:
                        triple[key] = ref_t[key]


def _keep_server_ratings(incoming_sentences: list, reference_sentences: list) -> None:
    """Owner saves never change ratings: graders' scores are copied from the stored session.

    Each grade records the wording it was given for; when a version is published, grades whose
    wording no longer matches the triple are dropped (see _publish_new_version).
    """
    ref_sentences = _by_id(reference_sentences)
    for sentence in incoming_sentences or []:
        ref_s = ref_sentences.get(str(sentence.get("id")))
        if ref_s:
            for key in _SENTENCE_RATING_KEYS:
                if key in ref_s:
                    sentence[key] = copy.deepcopy(ref_s[key])
                else:
                    sentence.pop(key, None)
        ref_triples = _by_id((ref_s or {}).get("triples"))
        for triple in sentence.get("triples", []) or []:
            ref_t = ref_triples.get(str(triple.get("id")))
            if not ref_t:
                triple["grades_by_user"] = {}
                triple["grade"] = None
                continue
            for key in _TRIPLE_RATING_KEYS:
                triple[key] = copy.deepcopy(ref_t.get(key))


def _sanitize_thread(incoming: Any, existing: Any, user_id: str, user_name: str) -> list:
    """Comments or replies: a grader may add, edit or omit (delete) only their own items."""
    existing_by_id = _by_id(existing)
    result = []
    for item in incoming or []:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            continue
        stored = existing_by_id.get(item_id)
        if stored is not None:
            own = str(stored.get("user_id") or "").strip() == user_id
            clean = copy.deepcopy(item) if own else copy.deepcopy(stored)
            clean["user_id"] = stored.get("user_id")
            clean["author"] = stored.get("author")
            read_by = list(stored.get("read_by") or [])
            if user_id in (item.get("read_by") or []) and user_id not in read_by:
                read_by.append(user_id)
            if "read_by" in stored or read_by:
                clean["read_by"] = read_by
        else:
            if str(item.get("user_id") or "").strip() != user_id:
                continue
            clean = copy.deepcopy(item)
            clean["author"] = user_name
        if "replies" in item or (stored and "replies" in stored):
            clean["replies"] = _sanitize_thread(item.get("replies"), (stored or {}).get("replies"), user_id, user_name)
        result.append(clean)
    # Omitting another user's item never deletes it, at any nesting level; only the caller's own
    # items can be removed by leaving them out.
    returned_ids = {str(i.get("id") or "").strip() for i in result}
    for item_id, stored in existing_by_id.items():
        if item_id not in returned_ids and str(stored.get("user_id") or "").strip() != user_id:
            result.append(copy.deepcopy(stored))
    return result


def _sanitize_suggestions(incoming: Any, existing: Any, user: Dict[str, Any]) -> list:
    """Suggestions: a grader may add or edit their own pending ones and cast or change only their own vote."""
    user_id = str(user.get("id") or "").strip()
    user_name = display_name(user)
    names = _identity_keys(user)
    existing_by_id = _by_id(existing)
    result = []
    for sug in incoming or []:
        if not isinstance(sug, dict):
            continue
        sug_id = str(sug.get("id") or "").strip()
        if not sug_id:
            continue
        stored = existing_by_id.get(sug_id)
        if stored is not None:
            clean = copy.deepcopy(stored)
            own = str(stored.get("user_id") or stored.get("suggested_by_id") or "").strip() == user_id
            if own and stored.get("status") != "approved":
                for key in _SPO_KEYS + ("reason",):
                    if key in sug:
                        clean[key] = sug[key]
            votes = dict(stored.get("votes") or {})
            if not own:
                incoming_votes = sug.get("votes") or {}
                for key in names:
                    if key in incoming_votes:
                        votes[key] = incoming_votes[key]
                    else:
                        votes.pop(key, None)
            clean["votes"] = votes
            read_by = list(stored.get("read_by") or [])
            if user_id in (sug.get("read_by") or []) and user_id not in read_by:
                read_by.append(user_id)
            if "read_by" in stored or read_by:
                clean["read_by"] = read_by
        else:
            if str(sug.get("user_id") or "").strip() != user_id:
                continue
            clean = copy.deepcopy(sug)
            clean.update({"author": user_name, "user_id": user_id, "status": "pending", "votes": {}})
            for key in ("approved_by", "approved_at", "approved_from"):
                clean.pop(key, None)
        clean["replies"] = _sanitize_thread(sug.get("replies"), (stored or {}).get("replies"), user_id, user_name)
        result.append(clean)
    return result


def _is_own_pending_triple(triple: Dict[str, Any], user: Dict[str, Any]) -> bool:
    if not triple.get("is_new_suggestion") or triple.get("status") == "approved":
        return False
    by_id = str(triple.get("suggested_by_id") or "").strip()
    if by_id:
        return by_id == str(user.get("id") or "").strip()
    return str(triple.get("suggested_by") or "").strip() in _identity_keys(user)


def _sanitize_grader_sentences(incoming_sentences: list, existing_sentences: list, user: Dict[str, Any]) -> list:
    """Rebuilds a grader's save from the stored active version, keeping only changes the grader may make.

    Allowed: own grades and sentence ratings, own comments/replies, own suggestions and vote, own
    pending new triples, own removal requests. Sentence text, other users' items, triple wording,
    statuses and the set of existing triples always come from storage.
    """
    user_id = str(user.get("id") or "").strip()
    user_name = display_name(user)
    incoming_by_id = _by_id(incoming_sentences)
    result = []
    for stored_s in existing_sentences or []:
        sentence = copy.deepcopy(stored_s)
        incoming_s = incoming_by_id.get(str(stored_s.get("id")))
        if incoming_s is None:
            result.append(sentence)
            continue
        for key in _SENTENCE_RATING_KEYS:
            if key in incoming_s:
                sentence[key] = incoming_s[key]
        if "sentence_comments" in incoming_s:
            sentence["sentence_comments"] = _sanitize_thread(
                incoming_s.get("sentence_comments"), stored_s.get("sentence_comments"), user_id, user_name)

        stored_triples = stored_s.get("triples", []) or []
        stored_by_id = _by_id(stored_triples)
        incoming_triples = [t for t in (incoming_s.get("triples") or []) if isinstance(t, dict)]
        incoming_ids = {str(t.get("id")) for t in incoming_triples}
        triples = []
        emitted = set()
        for incoming_t in incoming_triples:
            triple_id = str(incoming_t.get("id"))
            if triple_id in emitted:
                continue
            emitted.add(triple_id)
            stored_t = stored_by_id.get(triple_id)
            if stored_t is not None:
                triple = copy.deepcopy(stored_t)
                if _is_own_pending_triple(stored_t, user):
                    for key in _SPO_KEYS:
                        if key in incoming_t:
                            triple[key] = incoming_t[key]
                for key in ("grade", "grades_by_user"):
                    if key in incoming_t:
                        triple[key] = incoming_t[key]
                if isinstance(incoming_t.get("removal_requests"), dict):
                    triple["removal_requests"] = incoming_t["removal_requests"]
                elif "marked_for_removal" in incoming_t:
                    # Client without per-grader requests: the merge step reads the single flag.
                    triple.pop("removal_requests", None)
                    triple["marked_for_removal"] = bool(incoming_t.get("marked_for_removal"))
                    triple["removal_reason"] = incoming_t.get("removal_reason")
                triple["triple_comments"] = _sanitize_thread(
                    incoming_t.get("triple_comments"), stored_t.get("triple_comments"), user_id, user_name)
                triple["suggestions"] = _sanitize_suggestions(incoming_t.get("suggestions"), stored_t.get("suggestions"), user)
                triples.append(triple)
            elif incoming_t.get("is_new_suggestion") and _is_own_pending_triple(
                    {**incoming_t, "suggested_by_id": incoming_t.get("suggested_by_id") or user_id}, user):
                triple = copy.deepcopy(incoming_t)
                triple.update({
                    "is_new_suggestion": True, "status": "pending",
                    "suggested_by": user_name, "suggested_by_id": user_id,
                })
                triple.pop("approved_by", None)
                triple.pop("approved_at", None)
                triple["triple_comments"] = _sanitize_thread(incoming_t.get("triple_comments"), [], user_id, user_name)
                triple["suggestions"] = []
                triples.append(triple)
        # Stored triples the grader omitted are kept, unless they are the grader's own pending additions.
        for index, stored_t in enumerate(stored_triples):
            triple_id = str(stored_t.get("id"))
            if triple_id in incoming_ids or _is_own_pending_triple(stored_t, user):
                continue
            position = 0
            for previous in reversed(stored_triples[:index]):
                previous_id = str(previous.get("id"))
                match = next((i for i, t in enumerate(triples) if str(t.get("id")) == previous_id), None)
                if match is not None:
                    position = match + 1
                    break
            triples.insert(position, copy.deepcopy(stored_t))
        sentence["triples"] = triples
        result.append(sentence)
    return result


@app.post("/api/save")
async def save_session(body: SaveRequest, user: Dict[str, Any] = Depends(current_user)):
    """Persist a graded session or publish a new version to storage."""
    session_data = body.model_dump()

    existing_path, existing_session = _load_existing_session(body.session_id)
    target_session = existing_session or session_data

    # Ensure versions list exists
    if "versions" not in target_session or not target_session["versions"]:
        target_session["versions"] = [{
            "name": "Initial",
            "created_at": target_session.get("uploaded_at") or datetime.utcnow().isoformat(),
            "created_by": target_session.get("owner_name") or display_name(user),
            "sentences": target_session.get("sentences") or [],
        }]
        target_session["current_version_name"] = "Initial"
        target_session["last_version_name"] = "Initial"

    # Ensure owner metadata exists on new or target session
    if not target_session.get("owner_user_id"):
        target_session["owner_user_id"] = str(user.get("id") or "").strip()
        target_session["owner_name"] = display_name(user)
        target_session["owner_email"] = user.get("email")
        target_session["owner_username"] = user.get("username")

    is_owner = _is_session_owner(target_session, existing_path, user)
    is_publish = bool(body.is_publish)
    if is_owner and existing_session and body.sentences:
        _keep_pending_suggestion_text(body.sentences, existing_session.get("sentences") or [])

    active_version_name = _resolve_current_version_name(target_session)
    if existing_session and not is_publish and body.current_version_name and body.current_version_name != active_version_name:
        raise HTTPException(
            status_code=409,
            detail=f"This page shows an older version. The active version is '{active_version_name}'; reload it before making changes.",
        )

    if is_publish and is_owner:
        existing_names = {v.get("name") for v in target_session.get("versions", []) or []}
        pub_version_name = getattr(body, "version_name", None)
        if pub_version_name and pub_version_name in existing_names:
            raise HTTPException(status_code=409, detail=f"A version named '{pub_version_name}' already exists.")
        if not pub_version_name:
            n = len(existing_names) + 1
            while f"Version {n}" in existing_names:
                n += 1
            pub_version_name = f"Version {n}"
        target_session = _publish_new_version(
            session=target_session,
            new_version_name=pub_version_name,
            incoming_sentences=body.sentences or target_session.get("sentences") or [],
            user=user
        )
    elif is_owner:
        # Check if the owner has manual CRUD/modifications
        existing_sentences = existing_session.get("sentences", []) if existing_session else []
        if _has_owner_manual_modifications(body.sentences or [], existing_sentences):
            # Save to owner_draft as a working draft (requires publish)
            if body.sentences:
                # Sync latest collaborative elements from active version into the incoming draft
                _sync_collaborative_elements(body.sentences, existing_sentences)
                _keep_server_ratings(body.sentences, existing_sentences)
                _restore_unsent_fields(body.sentences, existing_sentences)
                target_session["owner_draft"] = {
                    "updated_at": datetime.utcnow().isoformat(),
                    "sentences": body.sentences,
                }
                target_session["sentences"] = body.sentences
                for v in target_session.get("versions") or []:
                    if v.get("name") == active_version_name and not v.get("is_published"):
                        v["sentences"] = copy.deepcopy(body.sentences)
                        break
            target_session["current_version_name"] = active_version_name
        else:
            # No manual modifications (only suggestion/deletion approvals, comments, or grades).
            # Save directly to the active version's sentences
            if body.sentences:
                active_version = next(
                    (v for v in target_session.get("versions") or [] if v.get("name") == active_version_name), None)
                reference_sentences = (active_version or {}).get("sentences") or (
                    existing_session.get("sentences", []) if existing_session else [])
                _keep_server_ratings(body.sentences, reference_sentences)
                _restore_unsent_fields(body.sentences, reference_sentences)
                target_session["sentences"] = body.sentences
                # The active version is the working copy graders save into, so the owner's decisions
                # (approvals, replies, removal decisions) are written there as well.
                if active_version is not None:
                    active_version["sentences"] = copy.deepcopy(body.sentences)

            # Clear owner draft since the decisions are now direct changes on the active version
            target_session["owner_draft"] = None
            target_session["current_version_name"] = active_version_name
    else:
        # Non-owner grader save: merge grades into active version
        if existing_session:
            curr_ver_name = _resolve_current_version_name(existing_session)
            active_sentences = existing_session.get("sentences") or []
            for v in existing_session.get("versions") or []:
                if v.get("name") == curr_ver_name:
                    active_sentences = v.get("sentences") or active_sentences
                    break
            session_data["sentences"] = _sanitize_grader_sentences(session_data.get("sentences") or [], active_sentences, user)

            # Sync existing versions list to incoming session so they are preserved
            session_data["versions"] = json.loads(json.dumps(existing_session.get("versions") or []))
            session_data["current_version_name"] = curr_ver_name

            # Place incoming client sentences into the active version of the versions list
            for v in session_data.get("versions") or []:
                if v.get("name") == curr_ver_name:
                    v["sentences"] = session_data.get("sentences") or []
                    break

            try:
                _merge_existing_suggestions(session_data, existing_session, user=user)
            except Exception:
                pass
            try:
                _merge_existing_sentence_comments(session_data, existing_session, user=user)
            except Exception:
                pass

        _apply_collaborative_grades(session_data, existing_session, user)

        # Sync the fully merged sentences into the active version in session_data["versions"]
        curr_ver_name = session_data.get("current_version_name") or "Initial"
        for v in session_data.get("versions") or []:
            if v.get("name") == curr_ver_name:
                v["sentences"] = session_data.get("sentences") or []
                break

        # Save fully merged version back to the target_session
        target_session["sentences"] = session_data.get("sentences") or []
        target_session["versions"] = session_data.get("versions") or []

        # Sync collaborative updates into owner_draft sentences to keep it aligned
        if target_session.get("owner_draft") and isinstance(target_session["owner_draft"], dict) and target_session["owner_draft"].get("sentences"):
            _sync_collaborative_elements(target_session["owner_draft"]["sentences"], target_session["sentences"])

    # Recalculate stats & normalize metadata for all versions
    owner_user_id = str(target_session.get("owner_user_id") or user.get("id", "")).strip()
    target_session["root_session_id"] = body.session_id
    target_session["is_copy"] = False

    _save_loaded_session(existing_path, target_session, owner_user_id=owner_user_id)

    # Broadcast real-time update
    await manager.broadcast(body.session_id, {
        "type": "version_published" if is_publish else "session_updated",
        "version_name": target_session.get("current_version_name"),
        "updated_by": str(user.get("id") or "").strip(),
        "published_by": display_name(user) if is_publish else None,
    })

    stats = _session_grading_stats(target_session)
    caller_id = str(user.get("id") or "").strip()
    return {
        "session_id": body.session_id,
        "saved_at": datetime.utcnow().isoformat(),
        "total_unique_graders": stats["total_unique_graders"],
        "grader_summary": stats["grader_summary"] if is_owner else [
            row for row in stats["grader_summary"] if row.get("user_id") == caller_id],
        "is_publish": is_publish,
    }


def _avg_or_none(values: list[float]) -> Optional[float]:
    return round(sum(values) / len(values), 2) if values else None


def _preview_grader_options(session_data: Dict[str, Any]) -> list[Dict[str, Any]]:
    stats = _session_grading_stats(session_data)
    options: list[Dict[str, Any]] = []
    for row in stats.get("grader_summary", []):
        user_id = str(row.get("user_id") or "").strip()
        if not user_id:
            continue
        options.append({
            "user_id": user_id,
            "user_name": str(row.get("user_name") or user_id),
            "graded_triples": int(row.get("graded_triples") or 0),
        })
    return options


def _resolve_preview_selection(
    requested_mode: str,
    requested_user_id: Optional[str],
    current_user_id: str,
    grader_options: list[Dict[str, Any]],
) -> tuple[str, str, str]:
    mode = str(requested_mode or "combined").strip().lower()
    requested_mine = mode == "mine"
    if requested_mine:
        mode = "user"
        requested_user_id = current_user_id
    if mode not in {"combined", "user"}:
        mode = "combined"

    valid_ids = [str(item.get("user_id") or "").strip() for item in grader_options if str(item.get("user_id") or "").strip()]
    selected_user_id = str(requested_user_id or "").strip()

    if requested_mine and current_user_id not in valid_ids:
        # A user without grades of their own gets the combined view, never another rater's scores.
        mode = "combined"

    if mode == "user":
        if selected_user_id not in valid_ids:
            if current_user_id in valid_ids:
                selected_user_id = current_user_id
            elif valid_ids:
                selected_user_id = valid_ids[0]
            else:
                mode = "combined"
                selected_user_id = ""

    if mode == "combined":
        return "combined", "", "Combined grading"

    selected_name = next(
        (str(item.get("user_name") or selected_user_id) for item in grader_options if str(item.get("user_id") or "").strip() == selected_user_id),
        selected_user_id,
    )
    return "user", selected_user_id, selected_name


def _project_session_for_view(
    session_data: Dict[str, Any],
    view_mode: str,
    view_user_id: str = "",
) -> Dict[str, Any]:
    data = json.loads(json.dumps(session_data, ensure_ascii=False))

    owner_fallback_user_id = str(data.get("owner_user_id") or "").strip()
    owner_fallback_user_name = str(data.get("owner_name") or "").strip()

    overall_triple_grades: list[float] = []
    total_triples = 0
    graded_triples = 0

    for sentence in data.get("sentences", []):
        sentence_user_grades: Dict[str, list[float]] = {}

        completeness_by_user = _normalize_sentence_metric_by_user(
            sentence.get("completeness_by_user"),
            fallback_value=sentence.get("completeness"),
            fallback_user_id=owner_fallback_user_id,
            fallback_user_name=owner_fallback_user_name,
            fallback_updated_at=sentence.get("completeness_updated_at"),
        )
        external_relation_by_user = _normalize_sentence_metric_by_user(
            sentence.get("external_relation_by_user"),
            fallback_value=sentence.get("external_relation") if sentence.get("external_relation") is not None else sentence.get("relation"),
            fallback_user_id=owner_fallback_user_id,
            fallback_user_name=owner_fallback_user_name,
            fallback_updated_at=sentence.get("external_relation_updated_at"),
        )

        sentence["completeness_by_user"] = completeness_by_user
        sentence["external_relation_by_user"] = external_relation_by_user

        filtered_triples = []
        for triple in sentence.get("triples", []):
            if triple.get("is_new_suggestion") and triple.get("status") != "approved":
                continue
            filtered_triples.append(triple)
            total_triples += 1

            grades_by_user = _normalize_grades_by_user(
                triple.get("grades_by_user"),
                fallback_grade=triple.get("grade"),
                fallback_author=str(triple.get("author") or ""),
                fallback_user_id=owner_fallback_user_id,
                fallback_graded_at=triple.get("graded_at"),
            )
            triple["grades_by_user"] = grades_by_user

            for grader_id, payload in grades_by_user.items():
                grade_value = _normalize_grade_value(payload.get("grade"))
                if grade_value is None:
                    continue
                sentence_user_grades.setdefault(grader_id, []).append(float(grade_value))

            if view_mode == "user" and view_user_id:
                selected_payload = grades_by_user.get(view_user_id)
                selected_grade = (
                    _normalize_grade_value(selected_payload.get("grade"))
                    if isinstance(selected_payload, dict)
                    else None
                )
                triple["grade"] = selected_grade
                triple["author"] = (
                    str(selected_payload.get("user_name") or view_user_id)
                    if isinstance(selected_payload, dict) and selected_grade is not None
                    else None
                )
                triple["grade_count"] = 1 if selected_grade is not None else 0
                triple["grade_average"] = selected_grade
            else:
                grade_values = [
                    float(grade_value)
                    for payload in grades_by_user.values()
                    for grade_value in [_normalize_grade_value(payload.get("grade"))]
                    if grade_value is not None
                ]
                combined_grade = _avg_or_none(grade_values)
                triple["grade"] = combined_grade
                triple["author"] = "Combined" if combined_grade is not None else None
                triple["grade_count"] = len(grade_values)
                triple["grade_average"] = combined_grade

            if triple.get("grade") is not None:
                graded_triples += 1
                overall_triple_grades.append(float(triple["grade"]))

        sentence["triples"] = filtered_triples

        if view_mode == "user" and view_user_id:
            selected_comp = completeness_by_user.get(view_user_id)
            selected_ext = external_relation_by_user.get(view_user_id)

            comp_value = (
                _normalize_sentence_metric_value(selected_comp.get("value"))
                if isinstance(selected_comp, dict)
                else None
            )
            ext_value = (
                _normalize_sentence_metric_value(selected_ext.get("value"))
                if isinstance(selected_ext, dict)
                else None
            )

            sentence["completeness"] = comp_value
            sentence["completeness_count"] = 1 if comp_value is not None else 0
            sentence["completeness_average"] = comp_value

            sentence["external_relation"] = ext_value
            sentence["external_relation_count"] = 1 if ext_value is not None else 0
            sentence["external_relation_average"] = ext_value

            sentence_grade_values = [float(v) for v in sentence_user_grades.get(view_user_id, [])]
            sentence["sentence_grade"] = _avg_or_none(sentence_grade_values)
        else:
            comp_values = [
                float(metric_value)
                for payload in completeness_by_user.values()
                for metric_value in [_normalize_sentence_metric_value(payload.get("value"))]
                if metric_value is not None
            ]
            ext_values = [
                float(metric_value)
                for payload in external_relation_by_user.values()
                for metric_value in [_normalize_sentence_metric_value(payload.get("value"))]
                if metric_value is not None
            ]

            sentence["completeness"] = _avg_or_none(comp_values)
            sentence["completeness_count"] = len(comp_values)
            sentence["completeness_average"] = _avg_or_none(comp_values)

            sentence["external_relation"] = _avg_or_none(ext_values)
            sentence["external_relation_count"] = len(ext_values)
            sentence["external_relation_average"] = _avg_or_none(ext_values)

            per_user_sentence_grades = [
                _avg_or_none(values)
                for values in sentence_user_grades.values()
                if values
            ]
            sentence["sentence_grade"] = _avg_or_none([
                float(v)
                for v in per_user_sentence_grades
                if v is not None
            ])

    data["session_average_grade"] = None
    data["is_completed_grading"] = total_triples > 0 and graded_triples == total_triples
    data["graded_triples"] = graded_triples
    data["total_triples"] = total_triples
    data["preview_view_mode"] = view_mode
    data["preview_view_user_id"] = view_user_id if view_mode == "user" and view_user_id else None
    return data


@app.get("/api/download/{session_id}/{fmt}")
async def download_session(
    session_id: str,
    fmt: str,
    request: Request,
    token: Optional[str] = Query(default=None),
    view_mode: str = Query(default="mine"),
    view_user_id: Optional[str] = Query(default=None),
    version_name: Optional[str] = Query(default=None),
):
    """Download a saved session in the requested format."""
    user = current_user_from_bearer_or_query(request, token)
    _, raw_session = _load_session_for_access(session_id)
    if version_name:
        raw_session["current_version_name"] = version_name
    base_session = _session_for_user_view(raw_session, user)

    grader_options = _preview_grader_options(base_session)
    selected_mode, selected_user_id, selected_label = _resolve_preview_selection(
        requested_mode=view_mode,
        requested_user_id=view_user_id,
        current_user_id=str(user.get("id") or "").strip(),
        grader_options=grader_options,
    )
    session = _project_session_for_view(base_session, selected_mode, selected_user_id)

    fmt = fmt.lower()
    filename_base = session.get("source_filename", "graded").rsplit(".", 1)[0]
    filename_suffix = "combined"
    if selected_mode == "user":
        safe_label = re.sub(r"[^a-z0-9_]+", "_", str(selected_label).lower()).strip("_") or "user"
        filename_suffix = safe_label

    if fmt == "json":
        data         = to_json(session)
        media_type   = "application/json"
        disposition  = f'attachment; filename="{filename_base}_{filename_suffix}_graded.json"'
    elif fmt == "csv":
        data         = to_csv(session)
        media_type   = "text/csv"
        disposition  = f'attachment; filename="{filename_base}_{filename_suffix}_graded.csv"'
    elif fmt in ("excel", "xlsx"):
        data         = to_excel(session)
        media_type   = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        disposition  = f'attachment; filename="{filename_base}_{filename_suffix}_graded.xlsx"'
    elif fmt in ("pdf",):
        data         = to_pdf(session)
        media_type   = "application/pdf"
        disposition  = f'attachment; filename="{filename_base}_{filename_suffix}_graded.pdf"'
    elif fmt in ("word", "docx"):
        data         = to_word(session)
        media_type   = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        disposition  = f'attachment; filename="{filename_base}_{filename_suffix}_graded.docx"'
    else:
        raise HTTPException(status_code=400, detail=f"Unknown format '{fmt}'. Use: json, csv, excel, pdf, word.")

    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": disposition},
    )


@app.get("/api/session/{session_id}")
async def get_session(
    session_id: str,
    version_name: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(current_user)
):
    """Return the full saved session JSON (used by the frontend to resume a session)."""
    session_path, session = _load_session_for_access(session_id)
    if version_name:
        session["current_version_name"] = version_name
    return _with_session_access_flags(session, session_path, user)


@app.delete("/api/session/{session_id}")
async def delete_session(session_id: str, user: Dict[str, Any] = Depends(current_user)):
    """Delete a saved session (owner only)."""
    session_path, session = _load_session_for_access(session_id)

    if not _is_session_owner(session, session_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can delete this file.")

    resolved_session_id = str(session.get("session_id") or session_id).strip()
    deleted_session_ids = [resolved_session_id]
    deleted_count = _delete_sessions(deleted_session_ids)

    return {
        "ok": True,
        "deleted_session_id": resolved_session_id,
        "deleted_session_ids": deleted_session_ids,
        "deleted_count": deleted_count,
        "cascade_deleted": False,
    }


@app.delete("/api/session/{session_id}/version/{version_name}")
async def delete_session_version(
    session_id: str,
    version_name: str,
    user: Dict[str, Any] = Depends(current_user)
):
    """Delete a version from a session's history (owner only)."""
    json_path, session = _load_session_for_access(session_id)

    if not _is_session_owner(session, json_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can delete versions.")

    versions = session.get("versions") or []
    if len(versions) <= 1:
        raise HTTPException(status_code=400, detail="Cannot delete the only remaining version of a file.")

    target_idx = next((i for i, v in enumerate(versions) if v.get("name") == version_name), None)
    if target_idx is None:
        raise HTTPException(status_code=404, detail=f"Version '{version_name}' not found.")

    deleted_ver = versions.pop(target_idx)

    # If the active version was deleted, fallback to the latest remaining version
    if session.get("current_version_name") == version_name:
        session["current_version_name"] = versions[-1]["name"]
        session["last_version_name"] = versions[-1]["name"]
        # The working copy and the owner's draft belonged to the deleted version.
        session["sentences"] = copy.deepcopy(versions[-1].get("sentences") or [])
        session["owner_draft"] = None

    _save_loaded_session(json_path, session)

    await manager.broadcast(session_id, {"type": "version_deleted", "version_name": version_name})

    return {
        "ok": True,
        "deleted_version": version_name,
        "remaining_versions": [v.get("name") for v in versions],
        "current_version_name": session["current_version_name"],
    }


@app.post("/api/session/{session_id}/copy")
async def get_or_create_session_copy(
    session_id: str,
    user: Dict[str, Any] = Depends(current_user),
):
    """Backward-compatible endpoint: return the same shared session (no per-user copies in v2)."""
    session_path, session = _load_session_for_access(session_id)
    result = _with_session_access_flags(session, session_path, user)
    result["copy_created"] = False
    result["copy_mode"] = "disabled"
    return result


@app.get("/api/preview/{session_id}", response_class=HTMLResponse)
async def preview_session(
    session_id: str,
    request: Request,
    token: Optional[str] = Query(default=None),
    view_mode: str = Query(default="combined"),
    view_user_id: Optional[str] = Query(default=None),
    version_name: Optional[str] = Query(default=None),
):
    """Render an HTML preview of a saved graded session (opens in browser tab)."""
    user = current_user_from_bearer_or_query(request, token)
    if True:
        _, raw_session = _load_session_for_access(session_id)
        if version_name:
            raw_session["current_version_name"] = version_name
        base_session = _session_for_user_view(raw_session, user)

        grader_options = _preview_grader_options(base_session)
        selected_mode, selected_user_id, selected_label = _resolve_preview_selection(
                requested_mode=view_mode,
                requested_user_id=view_user_id,
                current_user_id=str(user.get("id") or "").strip(),
                grader_options=grader_options,
        )
        session = _project_session_for_view(base_session, selected_mode, selected_user_id)

        sentences = session.get("sentences", [])
        filename = str(session.get("source_filename", ""))
        uploaded_at = str(session.get("uploaded_at", ""))[:16].replace("T", " ")

        def grade_color(grade: Optional[float]) -> str:
                if grade is None:
                        return "#94a3b8"
                if grade >= 7:
                        return "#16a34a"
                if grade >= 4:
                        return "#d97706"
                return "#dc2626"

        def grade_label(grade: Optional[float]) -> str:
                if grade is None:
                        return "—"
                return f"{float(grade):.2f}"

        rows_html: list[str] = []
        for sentence in sentences:
                sentence_grade = _normalize_grade_value(sentence.get("sentence_grade"))

                triple_rows = "".join(
                        f"""<tr style="background:{'#f8fafc' if idx % 2 == 0 else '#fff'}">
                            <td style="padding:5px 10px;color:#64748b;font-size:12px;">{idx + 1}</td>
                            <td style="padding:5px 10px;font-size:12px;">{html.escape(str(triple.get('subject', '')))}</td>
                            <td style="padding:5px 10px;font-size:12px;">{html.escape(str(triple.get('predicate', '')))}</td>
                            <td style="padding:5px 10px;font-size:12px;">{html.escape(str(triple.get('object', '')))}</td>
                            <td style="padding:5px 10px;text-align:center;font-weight:600;font-size:13px;color:{grade_color(_normalize_grade_value(triple.get('grade')))}">{grade_label(_normalize_grade_value(triple.get('grade')))}</td>
                        </tr>"""
                        for idx, triple in enumerate(sentence.get("triples", []))
                )

                suggestion = str(sentence.get("suggestion", "")).strip()
                suggestion_html = (
                        f'<p style="margin:8px 0 0;font-size:12px;color:#64748b;"><em>💬 {html.escape(suggestion)}</em></p>' if suggestion else ""
                )

                completeness = _normalize_sentence_metric_value(sentence.get("completeness"))
                external_relation = _normalize_sentence_metric_value(sentence.get("external_relation"))
                metrics_html = ""
                if completeness is not None or external_relation is not None:
                        comp_label = "—" if completeness is None else f"{float(completeness):.2f}"
                        rel_label = "—" if external_relation is None else f"{float(external_relation):.2f}"
                        metrics_html = (
                                '<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap;">'
                                f'<span style="font-size:11px;padding:3px 8px;background:#ecfdf5;border:1px solid #bbf7d0;border-radius:999px;color:#166534;">Completeness: {comp_label}/10</span>'
                                f'<span style="font-size:11px;padding:3px 8px;background:#eef2ff;border:1px solid #c7d2fe;border-radius:999px;color:#3730a3;">External Relation: {rel_label}/10</span>'
                                '</div>'
                        )

                rows_html.append(
                        f"""
                    <div style="background:#fff;border:1px solid #e2e8f0;border-radius:14px;margin-bottom:18px;overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,.06);">
                        <div style="background:#1e3a5f;color:#fff;padding:10px 16px;display:flex;justify-content:space-between;align-items:center;gap:8px;">
                            <span style="font-size:13px;font-weight:600;">Sentence {html.escape(str(sentence.get('id', '')))}</span>
                            <span style="font-size:18px;font-weight:700;color:{grade_color(sentence_grade)};background:rgba(255,255,255,.15);border-radius:8px;padding:2px 10px;">{grade_label(sentence_grade)}<span style="font-size:11px;font-weight:400;"> / 10</span></span>
                        </div>
                        <div style="padding:12px 16px 4px;">
                            <p style="margin:0 0 10px;font-size:14px;color:#1e293b;line-height:1.6;border-left:3px solid #93c5fd;padding-left:10px;">{html.escape(str(sentence.get('text', '')))}</p>
                            {metrics_html}
                            {suggestion_html}
                        </div>
                        <div style="overflow-x:auto;">
                            <table style="width:100%;border-collapse:collapse;">
                                <thead><tr style="background:#dbeafe;">
                                    <th style="padding:6px 10px;font-size:11px;text-align:left;color:#1e3a5f;">#</th>
                                    <th style="padding:6px 10px;font-size:11px;text-align:left;color:#1e3a5f;">Subject</th>
                                    <th style="padding:6px 10px;font-size:11px;text-align:left;color:#1e3a5f;">Predicate</th>
                                    <th style="padding:6px 10px;font-size:11px;text-align:left;color:#1e3a5f;">Object</th>
                                    <th style="padding:6px 10px;font-size:11px;text-align:center;color:#1e3a5f;">Grade</th>
                                </tr></thead>
                                <tbody>{triple_rows}</tbody>
                            </table>
                        </div>
                    </div>
                """
                )

        body = "\n".join(rows_html)
        total_sentences = len(sentences)
        total_triples = int(session.get("total_triples") or sum(len(s.get("triples", [])) for s in sentences))
        graded_triples = int(
                session.get("graded_triples")
                if session.get("graded_triples") is not None
                else sum(sum(1 for t in s.get("triples", []) if t.get("grade") is not None) for s in sentences)
        )
        overall_average = _normalize_grade_value(session.get("session_average_grade"))
        overall_label = grade_label(overall_average)

        selected_option_value = "combined" if selected_mode == "combined" else f"user:{selected_user_id}"
        mode_options = [
                {
                        "value": "combined",
                        "label": f"Combined grading ({len(grader_options)} user{'s' if len(grader_options) != 1 else ''})",
                }
        ] + [
                {
                        "value": f"user:{str(option.get('user_id') or '')}",
                        "label": f"{str(option.get('user_name') or 'User')} ({int(option.get('graded_triples') or 0)} triples)",
                }
                for option in grader_options
        ]
        mode_options_html = "".join(
                f'<option value="{html.escape(option["value"])}"{" selected" if option["value"] == selected_option_value else ""}>{html.escape(option["label"])}</option>'
                for option in mode_options
        )

        preview_token_js = json.dumps(token or "")
        selected_mode_js = json.dumps(selected_mode)
        selected_user_id_js = json.dumps(selected_user_id)

        html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Preview — {html.escape(filename)}</title>
  <style>
        *, *::before, *::after {{ box-sizing: border-box; }}
        body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #f1f5f9; color: #1e293b; }}
        .topbar {{ background: #1e3a5f; color: #fff; padding: 14px 24px; position: sticky; top: 0; z-index: 10; box-shadow: 0 2px 8px rgba(0,0,0,.2); display: grid; grid-template-columns: minmax(220px, 1fr) auto auto; gap: 16px; align-items: center; }}
        .topbar h1 {{ margin: 0; font-size: 16px; font-weight: 700; }}
        .topbar p {{ margin: 0; font-size: 11px; opacity: .8; }}
        .controls {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
        .controls label {{ font-size: 11px; opacity: .9; font-weight: 600; }}
        .controls select {{ border: 1px solid #93c5fd; background: #fff; color: #1e293b; border-radius: 8px; padding: 5px 8px; font-size: 12px; min-width: 170px; }}
        .controls button {{ border: 1px solid #86efac; background: #22c55e; color: #052e16; border-radius: 8px; padding: 6px 10px; font-size: 12px; font-weight: 700; cursor: pointer; }}
        .controls button:hover {{ background: #16a34a; color: #ecfdf5; }}
        .stats {{ display: flex; gap: 18px; text-align: right; }}
        .stat-val {{ font-size: 20px; font-weight: 700; line-height: 1; }}
        .stat-lbl {{ font-size: 10px; opacity: .75; }}
        .container {{ max-width: 900px; margin: 24px auto; padding: 0 16px 40px; }}
        @media (max-width: 960px) {{ .topbar {{ grid-template-columns: 1fr; }} .stats {{ text-align: left; }} }}
        @media print {{ .topbar {{ position: static; }} }}
  </style>
</head>
<body>
  <div class="topbar">
    <div>
      <h1>📊 Ontology Triple Grading — Preview</h1>
            <p>{html.escape(filename)} &nbsp;&bull;&nbsp; Saved {html.escape(uploaded_at)} &nbsp;&bull;&nbsp; View: {html.escape(selected_label)}</p>
        </div>
        <div class="controls">
            <label for="preview-view-mode">View</label>
            <select id="preview-view-mode" onchange="onPreviewModeChange()">
                {mode_options_html}
            </select>
            <label for="preview-download-format">Download</label>
            <select id="preview-download-format">
                <option value="pdf">PDF</option>
                <option value="word">Word</option>
                <option value="excel">Excel</option>
                <option value="csv">CSV</option>
                <option value="json">JSON</option>
            </select>
            <button type="button" onclick="downloadPreview()">Download</button>
    </div>
    <div class="stats">
            <div><div class="stat-val">{total_sentences}</div><div class="stat-lbl">Sentences</div></div>
      <div><div class="stat-val">{graded_triples}/{total_triples}</div><div class="stat-lbl">Triples graded</div></div>
            <div><div class="stat-val">{len(grader_options)}</div><div class="stat-lbl">Users graded</div></div>
            <div><div class="stat-val" style="color:#86efac;">{overall_label}</div><div class="stat-lbl">Overall avg</div></div>
    </div>
  </div>
  <div class="container">
    {body}
  </div>
    <script>
        const PREVIEW_TOKEN = {preview_token_js};
        const PREVIEW_MODE = {selected_mode_js};
        const PREVIEW_USER_ID = {selected_user_id_js};

        function onPreviewModeChange() {{
            const selector = document.getElementById("preview-view-mode");
            const rawValue = selector ? selector.value : "combined";
            const chunks = rawValue.split(":");
            const mode = chunks[0] || "combined";
            const userId = chunks.length > 1 ? chunks.slice(1).join(":") : "";

            const url = new URL(window.location.href);
            url.searchParams.set("view_mode", mode);
            if (userId) {{
                url.searchParams.set("view_user_id", userId);
            }} else {{
                url.searchParams.delete("view_user_id");
            }}
            if (PREVIEW_TOKEN) {{
                url.searchParams.set("token", PREVIEW_TOKEN);
            }}
            window.location.href = url.toString();
        }}

        function downloadPreview() {{
            const formatSelector = document.getElementById("preview-download-format");
            const format = formatSelector ? formatSelector.value : "pdf";
            const url = new URL(window.location.origin + "/api/download/" + encodeURIComponent({json.dumps(session_id)}) + "/" + encodeURIComponent(format));
            if (PREVIEW_TOKEN) {{
                url.searchParams.set("token", PREVIEW_TOKEN);
            }}
            url.searchParams.set("view_mode", PREVIEW_MODE || "combined");
            if (PREVIEW_MODE === "user" && PREVIEW_USER_ID) {{
                url.searchParams.set("view_user_id", PREVIEW_USER_ID);
            }}
            window.open(url.toString(), "_blank", "noopener");
        }}
    </script>
</body>
</html>"""
        return HTMLResponse(content=html_doc)


@app.get("/api/sessions")
async def list_sessions(user: Dict[str, Any] = Depends(current_user)):
    """List all saved session files across all users for collaboration."""
    sessions = []
    if use_database_storage():
        source_sessions = list_sessions_db()
        for data in source_sessions:
            session_id = str(data.get("session_id") or "").strip()
            if not session_id:
                continue

            # Hide legacy copy sessions in v2 shared-file mode.
            root_session_id = _root_session_id(data) or session_id
            if bool(data.get("is_copy")) or root_session_id != session_id:
                continue

            owner_user_id = str(data.get("owner_user_id") or "").strip()
            grading_stats = _session_grading_stats(data)
            user_activity = _session_activity_for_user(data, user)

            owner_user = get_user_by_id(owner_user_id)
            is_owner = _is_session_owner(data, None, user)
            owner_name = data.get("owner_name") or (display_name(owner_user) if owner_user else owner_user_id)

            sessions.append({
                "session_id":      session_id,
                "source_filename": data.get("source_filename", "unknown"),
                "uploaded_at":     data.get("uploaded_at", ""),
                "total_sentences": len(data.get("sentences", [])),
                "total_versions":  len(data.get("versions", [])),
                "current_version_name": data.get("current_version_name") or "Initial",
                "owner_user_id": owner_user_id,
                "owner_name": owner_name,
                "is_owner": is_owner,
                "can_edit": _can_edit_session_directly(data, None, user),
                "can_suggest": _can_suggest_session(data, None, user),
                "can_approve": _can_approve_session(data, None, user),
                "root_session_id": session_id,
                "is_copy": False,
                "source_owner_user_id": owner_user_id,
                "source_owner_name": owner_name,
                "copied_from_session_id": None,
                "session_average_grade": grading_stats["session_average_grade"] if is_owner else None,
                "is_completed_grading": grading_stats["is_completed_grading"],
                "root_average_grade": None,
                "completed_copy_count": 0,
                "total_unique_graders": grading_stats["total_unique_graders"],
                "completed_grader_count": grading_stats["completed_grader_count"],
                "total_grade_entries": grading_stats["total_grade_entries"],
                "grader_summary": grading_stats["grader_summary"] if is_owner else [
                    row for row in grading_stats["grader_summary"] if row.get("user_id") == str(user.get("id") or "")],
                "my_has_activity": user_activity["my_has_activity"],
                "my_graded_triples": user_activity["my_graded_triples"],
                "my_sentence_metric_updates": user_activity["my_sentence_metric_updates"],
                "my_sentence_comment_posts": user_activity["my_sentence_comment_posts"],
                "my_total_actions": user_activity["my_total_actions"],
            })
        return sessions

    for p in sorted(SESSIONS_ROOT.glob("*/*.json")):
        try:
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)

            session_id = str(data.get("session_id") or p.stem).strip() or p.stem
            root_session_id = _root_session_id(data) or session_id

            # Hide legacy copy sessions in v2 shared-file mode.
            if bool(data.get("is_copy")) or root_session_id != session_id:
                continue

            owner_user_id = str(data.get("owner_user_id") or p.parent.name).strip()
            grading_stats = _session_grading_stats(data)
            user_activity = _session_activity_for_user(data, user)

            owner_user = get_user_by_id(owner_user_id)
            is_owner = _is_session_owner(data, p, user)
            owner_name = data.get("owner_name") or (display_name(owner_user) if owner_user else owner_user_id)

            sessions.append({
                "session_id":      session_id,
                "source_filename": data.get("source_filename", "unknown"),
                "uploaded_at":     data.get("uploaded_at", ""),
                "total_sentences": len(data.get("sentences", [])),
                "total_versions":  len(data.get("versions", [])),
                "current_version_name": data.get("current_version_name") or "Initial",
                "owner_user_id": owner_user_id,
                "owner_name": owner_name,
                "is_owner": is_owner,
                "can_edit": _can_edit_session_directly(data, p, user),
                "can_suggest": _can_suggest_session(data, p, user),
                "can_approve": _can_approve_session(data, p, user),
                "root_session_id": session_id,
                "is_copy": False,
                "source_owner_user_id": owner_user_id,
                "source_owner_name": owner_name,
                "copied_from_session_id": None,
                "session_average_grade": grading_stats["session_average_grade"] if is_owner else None,
                "is_completed_grading": grading_stats["is_completed_grading"],
                "root_average_grade": None,
                "completed_copy_count": 0,
                "total_unique_graders": grading_stats["total_unique_graders"],
                "completed_grader_count": grading_stats["completed_grader_count"],
                "total_grade_entries": grading_stats["total_grade_entries"],
                "grader_summary": grading_stats["grader_summary"] if is_owner else [
                    row for row in grading_stats["grader_summary"] if row.get("user_id") == str(user.get("id") or "")],
                "my_has_activity": user_activity["my_has_activity"],
                "my_graded_triples": user_activity["my_graded_triples"],
                "my_sentence_metric_updates": user_activity["my_sentence_metric_updates"],
                "my_sentence_comment_posts": user_activity["my_sentence_comment_posts"],
                "my_total_actions": user_activity["my_total_actions"],
            })
        except Exception:
            pass
    return sessions


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/storage/info")
async def storage_info(user: Dict[str, Any] = Depends(current_user)):
    return {
        "backend": "database" if use_database_storage() else "json",
        "notes": "Set STORAGE_BACKEND=database and DATABASE_URL for production DB-backed users/tokens/sessions.",
    }


# ---------------------------------------------------------------------------
# Suggestion and voting endpoints
# ---------------------------------------------------------------------------

class TripleSuggestionRequest(BaseModel):
    session_id: str
    sentence_id: int
    triple_id: str
    subject: str
    predicate: str
    object: str
    reason: Optional[str] = None
    version_name: Optional[str] = None


class VoteRequest(BaseModel):
    session_id: str
    sentence_id: int
    triple_id: str
    suggestion_id: str
    vote: Optional[str] = None  # "yes", "no", numeric grade, or null to clear
    version_name: Optional[str] = None


class EditSuggestionRequest(BaseModel):
    session_id: str
    sentence_id: int
    triple_id: str
    suggestion_id: str
    subject: str
    predicate: str
    object: str
    reason: Optional[str] = None
    version_name: Optional[str] = None


class ApproveSuggestionRequest(BaseModel):
    session_id: str
    sentence_id: int
    triple_id: str
    suggestion_id: str
    version_name: Optional[str] = None


@app.post("/api/suggestions/add")
async def add_suggestion(body: TripleSuggestionRequest, user: Dict[str, Any] = Depends(current_user)):
    """Add a suggested triple edit."""
    user_name = display_name(user)
    json_path, session = _load_session_for_access(body.session_id)

    if not _can_suggest_session(session, json_path, user):
        raise HTTPException(status_code=403, detail="Session owner cannot add triple suggestions.")
    
    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not sentence or not triple:
        raise HTTPException(status_code=404, detail="Sentence or triple not found.")
    
    # Create suggestion
    suggestion_id = str(uuid.uuid4())
    user_id = str(user.get("id") or "").strip()
    suggestion = {
        "id": suggestion_id,
        "author": user_name,
        "user_id": user_id,
        "subject": body.subject,
        "predicate": body.predicate,
        "object": body.object,
        "reason": body.reason or "",
        "created_at": datetime.utcnow().isoformat(),
        "votes": {},
        "status": "pending",
        "read_by": [user_id] if user_id else [],
        "replies": [],
    }
    
    if "suggestions" not in triple:
        triple["suggestions"] = []
    triple["suggestions"].append(suggestion)

    _save_loaded_session(json_path, session)

    return {"suggestion_id": suggestion_id, "ok": True}


@app.post("/api/suggestions/vote")
async def vote_on_suggestion(body: VoteRequest, user: Dict[str, Any] = Depends(current_user)):
    """Vote on a suggested triple edit."""
    user_name = display_name(user)
    json_path, session = _load_session_for_access(body.session_id)
    
    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not triple:
        raise HTTPException(status_code=404, detail="Triple not found.")
        
    suggestion = None
    for sug in triple.get("suggestions", []):
        if sug.get("id") == body.suggestion_id:
            suggestion = sug
            break
    
    if not suggestion:
        raise HTTPException(status_code=404, detail="Suggestion not found.")
    
    # Prevent voting on own suggestions; match by user ID, by name only for old suggestions without one
    user_id = str(user.get("id") or "").strip()
    author_id = str(suggestion.get("user_id") or suggestion.get("author_id") or "").strip()
    if (author_id and author_id == user_id) or (not author_id and suggestion.get("author") == user_name):
        raise HTTPException(status_code=403, detail="You cannot vote on your own suggestions.")
    
    # Record or clear vote (toggle support)
    if "votes" not in suggestion:
        suggestion["votes"] = {}
    existing_vote = suggestion["votes"].get(user_name)
    if body.vote is None or body.vote == "" or existing_vote == body.vote:
        suggestion["votes"].pop(user_name, None)
    else:
        suggestion["votes"][user_name] = body.vote

    _save_loaded_session(json_path, session)

    return {"ok": True}


@app.post("/api/suggestions/edit")
async def edit_suggestion(body: EditSuggestionRequest, user: Dict[str, Any] = Depends(current_user)):
    """Edit a suggestion (only the author can edit)."""
    user_name = display_name(user)
    json_path, session = _load_session_for_access(body.session_id)

    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not triple:
        raise HTTPException(status_code=404, detail="Triple not found.")

    for sug in triple.get("suggestions", []):
        if sug.get("id") == body.suggestion_id:
            if sug.get("author") != user_name:
                raise HTTPException(status_code=403, detail="Only the author can edit this suggestion.")
            sug["subject"] = body.subject
            sug["predicate"] = body.predicate
            sug["object"] = body.object
            sug["reason"] = body.reason or ""
            sug["updated_at"] = datetime.utcnow().isoformat()
            _save_loaded_session(json_path, session)
            return {"ok": True}

    raise HTTPException(status_code=404, detail="Suggestion not found.")


@app.delete("/api/suggestions/{session_id}/{sentence_id}/{triple_id}/{suggestion_id}")
async def delete_suggestion(
    session_id: str,
    sentence_id: str,
    triple_id: str,
    suggestion_id: str,
    version_name: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(current_user)
):
    """Delete a suggestion (only the author can delete)."""
    user_name = display_name(user)
    user_id = str(user.get("id") or "").strip()
    json_path, session = _load_session_for_access(session_id)
    
    sentence, triple = _find_target_triple_and_sentence(session, version_name, sentence_id, triple_id)
    if not triple:
        raise HTTPException(status_code=404, detail="Triple not found.")

    suggestions = triple.get("suggestions", [])
    for i, sug in enumerate(suggestions):
        if str(sug.get("id") or sug.get("suggestion_id")) == str(suggestion_id):
            sug_author = str(sug.get("author") or sug.get("user") or sug.get("author_id") or "").strip()
            if sug_author and sug_author != user_name and sug_author != user_id and sug_author != user.get("username"):
                raise HTTPException(status_code=403, detail="Only the author can delete this suggestion.")
            suggestions.pop(i)
            _save_loaded_session(json_path, session)
            return {"ok": True}
    
    raise HTTPException(status_code=404, detail="Suggestion not found.")


@app.post("/api/suggestions/approve")
async def approve_suggestion(body: ApproveSuggestionRequest, user: Dict[str, Any] = Depends(current_user)):
    """Approve a suggestion and apply it to a triple (owner only)."""
    json_path, session = _load_session_for_access(body.session_id)

    if not _can_approve_session(session, json_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can approve suggestions.")

    owner_name = display_name(user)

    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not triple:
        raise HTTPException(status_code=404, detail="Triple not found.")

    for sug in triple.get("suggestions", []):
        if sug.get("id") == body.suggestion_id:
            # Save the prior triple so undo approve can restore it exactly.
            sug["approved_from"] = {
                "subject": triple.get("subject"),
                "predicate": triple.get("predicate"),
                "object": triple.get("object"),
                "author": triple.get("author"),
            }
            triple["subject"] = sug.get("subject", triple.get("subject"))
            triple["predicate"] = sug.get("predicate", triple.get("predicate"))
            triple["object"] = sug.get("object", triple.get("object"))
            triple["author"] = owner_name
            sug["status"] = "approved"
            sug["approved_by"] = owner_name
            sug["approved_at"] = datetime.utcnow().isoformat()

            _save_loaded_session(json_path, session)

            return {
                "ok": True,
                "triple": {
                    "id": triple.get("id"),
                    "subject": triple.get("subject"),
                    "predicate": triple.get("predicate"),
                    "object": triple.get("object"),
                    "author": triple.get("author"),
                },
            }

    raise HTTPException(status_code=404, detail="Suggestion not found.")


@app.post("/api/suggestions/unapprove")
async def unapprove_suggestion(body: ApproveSuggestionRequest, user: Dict[str, Any] = Depends(current_user)):
    """Undo approval status for a suggestion (owner only)."""
    json_path, session = _load_session_for_access(body.session_id)

    if not _can_approve_session(session, json_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can unapprove suggestions.")

    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not triple:
        raise HTTPException(status_code=404, detail="Triple not found.")

    for sug in triple.get("suggestions", []):
        if sug.get("id") == body.suggestion_id:
            previous_triple = sug.get("approved_from") if isinstance(sug.get("approved_from"), dict) else {}
            if previous_triple:
                triple["subject"] = previous_triple.get("subject", triple.get("subject"))
                triple["predicate"] = previous_triple.get("predicate", triple.get("predicate"))
                triple["object"] = previous_triple.get("object", triple.get("object"))
                triple["author"] = previous_triple.get("author")

            sug["status"] = "pending"
            sug.pop("approved_by", None)
            sug.pop("approved_at", None)
            sug.pop("approved_from", None)
            _save_loaded_session(json_path, session)
            return {
                "ok": True,
                "triple": {
                    "id": triple.get("id"),
                    "subject": triple.get("subject"),
                    "predicate": triple.get("predicate"),
                    "object": triple.get("object"),
                    "author": triple.get("author"),
                },
            }

    raise HTTPException(status_code=404, detail="Suggestion not found.")


# ---------------------------------------------------------------------------
# RESTful Benchmark Session & Curation Workflow Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/sessions")
async def create_session_workflow(
    body: Optional[CreateSessionRequest] = None,
    user: Dict[str, Any] = Depends(current_user),
):
    """
    RESTful session creation endpoint.
    Creates a benchmark session owned by the authenticated caller. Existing sessions are
    never overwritten; owner identity is taken from the token, not from the request body.
    """
    session_id = (body.id or body.session_id) if body else None
    if not session_id:
        session_id = str(uuid.uuid4())
    existing_path, existing_session = _load_existing_session(session_id)
    if existing_path is not None or existing_session is not None:
        raise HTTPException(status_code=409, detail="A session with this id already exists.")

    owner_user = display_name(user)
    owner_user_id = str(user.get("id") or "").strip()
    filename = (body.filename or "benchmark_session.json") if body else "benchmark_session.json"
    sentences = (body.sentences or []) if body else []

    session_payload = {
        "id": session_id,
        "session_id": session_id,
        "source_filename": filename,
        "filename": filename,
        "uploaded_at": datetime.utcnow().isoformat(),
        "owner_user_id": owner_user_id,
        "owner_name": owner_user,
        "owner_username": user.get("username"),
        "owner_email": user.get("email"),
        "sentences": sentences,
        "versions": [{
            "name": "Initial",
            "created_at": datetime.utcnow().isoformat(),
            "created_by": owner_user,
            "sentences": sentences,
        }],
        "current_version_name": "Initial",
    }

    _save_loaded_session(None, session_payload, owner_user_id=owner_user_id)
    return {
        "id": session_id,
        "session_id": session_id,
        "ok": True,
        "owner": owner_user,
        "filename": filename,
    }


@app.get("/api/sessions/{session_id}")
async def get_session_workflow(session_id: str, user: Dict[str, Any] = Depends(current_user)):
    """
    RESTful session retrieval endpoint. The owner receives the stored session; other users
    receive the same blind-review projection as the UI.
    """
    json_path, session = _load_session_for_access(session_id)
    if not _is_session_owner(session, json_path, user):
        session = _with_session_access_flags(session, json_path, user)
    if "id" not in session:
        session["id"] = session.get("session_id", session_id)
    return session


@app.post("/api/sessions/{session_id}/suggestions")
async def add_session_suggestion_workflow(
    session_id: str,
    body: WorkflowSuggestionRequest,
    user: Dict[str, Any] = Depends(current_user),
):
    """
    RESTful suggestion submission endpoint for a session (collaborators only).
    """
    json_path, session = _load_session_for_access(session_id)
    if not _can_suggest_session(session, json_path, user):
        raise HTTPException(status_code=403, detail="Session owners cannot submit suggestions.")

    target_triple = None
    target_sentence = None
    sentences = session.get("sentences", [])
    for sent in sentences:
        for t in sent.get("triples", []):
            if str(t.get("id") or t.get("triple_id")) == str(body.triple_id):
                target_triple = t
                target_sentence = sent
                break
        if target_triple:
            break

    if not target_triple:
        raise HTTPException(status_code=404, detail=f"Triple {body.triple_id} not found in session.")

    suggestion_id = body.suggestion_id or f"s{uuid.uuid4().hex[:6]}"
    user_name = display_name(user)

    new_suggestion = {
        "id": suggestion_id,
        "suggestion_id": suggestion_id,
        "triple_id": body.triple_id,
        "author": user_name,
        "author_id": str(user.get("id") or "").strip(),
        "user": user_name,
        "subject": body.subject,
        "predicate": body.predicate,
        "object": body.object,
        "comment": body.comment or body.reason or "",
        "status": "pending",
        "created_at": datetime.utcnow().isoformat(),
        "votes": {},
    }

    if "suggestions" not in target_triple:
        target_triple["suggestions"] = []
    target_triple["suggestions"].append(new_suggestion)

    _save_loaded_session(json_path, session)

    return {
        "ok": True,
        "id": suggestion_id,
        "suggestion_id": suggestion_id,
        "triple_id": body.triple_id,
        "status": "pending",
    }


@app.post("/api/sessions/{session_id}/vote")
async def vote_session_suggestion_workflow(
    session_id: str,
    body: WorkflowVoteRequest,
    user: Dict[str, Any] = Depends(current_user),
):
    """
    RESTful voting endpoint for a suggestion.
    Enforces self-voting restriction using the authenticated identity.
    """
    json_path, session = _load_session_for_access(session_id)

    target_suggestion = None
    sentences = session.get("sentences", [])
    for sent in sentences:
        for t in sent.get("triples", []):
            for sug in t.get("suggestions", []):
                if str(sug.get("id") or sug.get("suggestion_id")) == str(body.suggestion_id):
                    target_suggestion = sug
                    break
            if target_suggestion:
                break
        if target_suggestion:
            break

    if not target_suggestion:
        raise HTTPException(status_code=404, detail=f"Suggestion {body.suggestion_id} not found.")

    voter = display_name(user)
    voter_id = str(user.get("id") or "").strip()
    author = str(target_suggestion.get("author") or target_suggestion.get("user") or "").strip()
    author_id = str(target_suggestion.get("author_id") or "").strip()
    if (author_id and author_id == voter_id) or (author and voter.lower() == author.lower()):
        raise HTTPException(status_code=403, detail="Reviewers cannot vote on their own suggestions.")

    if "votes" not in target_suggestion:
        target_suggestion["votes"] = {}
    target_suggestion["votes"][voter] = body.vote

    _save_loaded_session(json_path, session)

    return {
        "ok": True,
        "suggestion_id": body.suggestion_id,
        "user": voter,
        "vote": body.vote,
        "votes": target_suggestion["votes"],
    }


@app.post("/api/sessions/{session_id}/approve")
async def approve_session_suggestion_workflow(
    session_id: str,
    body: WorkflowApproveRequest,
    user: Dict[str, Any] = Depends(current_user),
):
    """
    RESTful approval endpoint for suggestion (session owner only).
    Updates suggestion.status = approved, approved_by = owner,
    original triple = superseded, corrected triple active.
    """
    json_path, session = _load_session_for_access(session_id)
    if not _can_approve_session(session, json_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can approve suggestions.")

    target_suggestion = None
    target_triple = None
    target_sentence = None

    sentences = session.get("sentences", [])
    for sent in sentences:
        for t in sent.get("triples", []):
            for sug in t.get("suggestions", []):
                if str(sug.get("id") or sug.get("suggestion_id")) == str(body.suggestion_id):
                    target_suggestion = sug
                    target_triple = t
                    target_sentence = sent
                    break
            if target_suggestion:
                break
        if target_suggestion:
            break

    if not target_suggestion or not target_triple:
        raise HTTPException(status_code=404, detail=f"Suggestion {body.suggestion_id} not found.")

    approver = display_name(user)

    target_suggestion["status"] = "approved"
    target_suggestion["approved_by"] = approver
    target_suggestion["approved_at"] = datetime.utcnow().isoformat()

    # Original triple superseded
    target_triple["status"] = "superseded"
    target_triple["superseded"] = True

    # Corrected triple active in sentence
    corrected_triple_id = f"{target_triple.get('id') or 't001'}_corrected"
    corrected_triple = {
        "id": corrected_triple_id,
        "triple_id": corrected_triple_id,
        "subject": target_suggestion.get("subject"),
        "predicate": target_suggestion.get("predicate"),
        "object": target_suggestion.get("object"),
        "status": "approved",
        "is_new_suggestion": True,
        "is_corrected": True,
        "source_triple_id": target_triple.get("id"),
        "parent_suggestion_id": target_suggestion.get("id"),
        "author": target_suggestion.get("author") or target_suggestion.get("user"),
        "approved_by": approver,
        "suggestions": [],
    }
    # Annotation attributes describe the statement, not its wording; keep them on the revision.
    for attr in ("polarity", "modality", "scope", "note"):
        if attr in target_triple and attr not in corrected_triple:
            corrected_triple[attr] = target_triple[attr]

    if target_sentence is not None:
        target_sentence["triples"].append(corrected_triple)
    target_triple["superseded_by"] = corrected_triple_id

    _save_loaded_session(json_path, session)

    return {
        "ok": True,
        "suggestion_id": target_suggestion.get("id"),
        "status": "approved",
        "approved_by": approver,
        "original_triple": {
            "id": target_triple.get("id"),
            "status": "superseded",
        },
        "corrected_triple": {
            "id": corrected_triple_id,
            "subject": corrected_triple["subject"],
            "predicate": corrected_triple["predicate"],
            "object": corrected_triple["object"],
            "status": "approved",
        },
    }


@app.post("/api/sessions/{session_id}/unapprove")
async def unapprove_session_suggestion_workflow(
    session_id: str,
    body: WorkflowApproveRequest,
    user: Dict[str, Any] = Depends(current_user),
):
    """
    RESTful unapproval endpoint for suggestion (session owner only).
    Reverts suggestion.status = pending, original triple status = active,
    and removes the generated corrected triple.
    """
    json_path, session = _load_session_for_access(session_id)
    if not _can_approve_session(session, json_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can unapprove suggestions.")

    target_suggestion = None
    target_triple = None
    target_sentence = None

    sentences = session.get("sentences", [])
    for sent in sentences:
        for t in sent.get("triples", []):
            for sug in t.get("suggestions", []):
                if str(sug.get("id") or sug.get("suggestion_id")) == str(body.suggestion_id):
                    target_suggestion = sug
                    target_triple = t
                    target_sentence = sent
                    break
            if target_suggestion:
                break
        if target_suggestion:
            break

    if not target_suggestion or not target_triple:
        raise HTTPException(status_code=404, detail=f"Suggestion {body.suggestion_id} not found.")

    target_suggestion["status"] = "pending"
    target_suggestion.pop("approved_by", None)
    target_suggestion.pop("approved_at", None)

    # Revert original triple to active
    target_triple["status"] = "active"
    target_triple.pop("superseded", None)
    target_triple.pop("superseded_by", None)

    # Remove corrected triple from sentence
    if target_sentence is not None:
        target_sentence["triples"] = [
            t for t in target_sentence.get("triples", [])
            if not (t.get("is_corrected") and (
                t.get("source_triple_id") == target_triple.get("id")
                or t.get("parent_suggestion_id") == target_suggestion.get("id")
                or t.get("id") == f"{target_triple.get('id')}_corrected"
            ))
        ]

    _save_loaded_session(json_path, session)

    return {
        "ok": True,
        "suggestion_id": target_suggestion.get("id"),
        "status": "pending",
        "original_triple": {
            "id": target_triple.get("id"),
            "status": "active",
        },
    }


@app.get("/api/sessions/{session_id}/export/json")
async def export_session_workflow_json(session_id: str, user: Dict[str, Any] = Depends(current_user)):
    """Export adjudicated gold set as JSON (session owner only)."""
    json_path, session = _load_session_for_access(session_id)
    if not _is_session_owner(session, json_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can export the gold set.")
    gold = build_adjudicated_gold_set(session)
    return {
        "session_id": session_id,
        "count": len(gold),
        "triples": gold,
    }


@app.get("/api/sessions/{session_id}/export/csv")
async def export_session_workflow_csv(session_id: str, user: Dict[str, Any] = Depends(current_user)):
    """Export adjudicated gold set as CSV (session owner only)."""
    import csv
    import io
    from fastapi.responses import Response

    json_path, session = _load_session_for_access(session_id)
    if not _is_session_owner(session, json_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can export the gold set.")
    gold = build_adjudicated_gold_set(session)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["sentence_id", "source_sentence", "triple_id", "subject", "predicate", "object", "status"])
    for t in gold:
        writer.writerow([
            t.get("sentence_id", ""),
            t.get("source_sentence", ""),
            t.get("id") or t.get("triple_id", ""),
            t.get("subject", ""),
            t.get("predicate", ""),
            t.get("object", ""),
            t.get("status", "approved"),
        ])
    return Response(content=output.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f"attachment; filename={session_id}_adjudicated_gold.csv"
    })


# ---------------------------------------------------------------------------
# Triple comments & removal endpoints
# ---------------------------------------------------------------------------


class MarkTripleRemovalRequest(BaseModel):
    session_id: str
    sentence_id: Union[int, str]
    triple_id: str
    marked: bool
    version_name: Optional[str] = None


@app.post("/api/triples/comments/add")
async def add_triple_comment(body: TripleCommentRequest, user: Dict[str, Any] = Depends(current_user)):
    user_name = display_name(user)
    user_id = str(user.get("id") or "").strip()
    json_path, session = _load_session_for_access(body.session_id)

    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not sentence or not triple:
        raise HTTPException(status_code=404, detail="Sentence or triple not found.")

    comment_id = f"comment_{uuid.uuid4().hex[:8]}"
    comment = {
        "id": comment_id,
        "user_id": user_id,
        "author": user_name,
        "text": body.text,
        "created_at": datetime.utcnow().isoformat(),
    }

    if "triple_comments" not in triple:
        triple["triple_comments"] = []
    triple["triple_comments"].append(comment)

    _save_loaded_session(json_path, session)

    return {"ok": True, "comment": comment}


@app.delete("/api/triples/comments/{session_id}/{sentence_id}/{triple_id}/{comment_id}")
async def delete_triple_comment_endpoint(
    session_id: str,
    sentence_id: int,
    triple_id: str,
    comment_id: str,
    version_name: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(current_user)
):
    user_id = str(user.get("id") or "").strip()
    json_path, session = _load_session_for_access(session_id)

    sentence, triple = _find_target_triple_and_sentence(session, version_name, sentence_id, triple_id)
    if not sentence or not triple:
        raise HTTPException(status_code=404, detail="Sentence or triple not found.")

    comments = triple.get("triple_comments", [])
    found_idx = -1
    for idx, c in enumerate(comments):
        if c.get("id") == comment_id:
            if c.get("user_id") != user_id:
                raise HTTPException(status_code=403, detail="You cannot delete someone else's comment.")
            found_idx = idx
            break

    if found_idx == -1:
        raise HTTPException(status_code=404, detail="Comment not found.")

    comments.pop(found_idx)
    _save_loaded_session(json_path, session)

    return {"ok": True}


@app.post("/api/comments/reply")
async def add_comment_reply(body: CommentReplyRequest, user: Dict[str, Any] = Depends(current_user)):
    user_name = display_name(user)
    user_id = str(user.get("id") or "").strip()
    json_path, session = _load_session_for_access(body.session_id)

    if body.triple_id:
        sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
        if not sentence or not triple:
            raise HTTPException(status_code=404, detail="Sentence or triple not found.")
        comments = triple.get("triple_comments", [])
    else:
        sentence = _find_target_sentence(session, body.version_name, body.sentence_id)
        if not sentence:
            raise HTTPException(status_code=404, detail="Sentence not found.")
        comments = sentence.get("sentence_comments", [])

    comment = None
    for c in comments:
        if c.get("id") == body.comment_id:
            comment = c
            break

    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found.")

    reply_id = f"reply_{uuid.uuid4().hex[:8]}"
    reply = {
        "id": reply_id,
        "user_id": user_id,
        "author": user_name,
        "text": body.text,
        "created_at": datetime.utcnow().isoformat(),
        "read_by": [user_id] if user_id else [],
        "parent_reply_id": body.parent_reply_id if body.parent_reply_id else None,
    }

    if "replies" not in comment:
        comment["replies"] = []
    comment["replies"].append(reply)

    # Save the session
    _save_loaded_session(json_path, session)

    return {"ok": True, "reply": reply}


def _delete_reply_recursive(replies: list[Dict[str, Any]], reply_id_to_delete: str, current_user_id: str) -> None:
    # Find the target reply to verify authorization
    target = None
    for r in replies:
        if r.get("id") == reply_id_to_delete:
            target = r
            break
    if not target:
        raise HTTPException(status_code=404, detail="Reply not found.")
    if target.get("user_id") != current_user_id:
        raise HTTPException(status_code=403, detail="You cannot delete someone else's reply.")

    # Find all descendants to delete
    ids_to_remove = {reply_id_to_delete}
    added = True
    while added:
        added = False
        for r in replies:
            rid = r.get("id")
            parent_id = r.get("parent_reply_id")
            if parent_id in ids_to_remove and rid not in ids_to_remove:
                ids_to_remove.add(rid)
                added = True

    # Filter replies in place
    replies[:] = [r for r in replies if r.get("id") not in ids_to_remove]


@app.delete("/api/comments/reply/{session_id}/{sentence_id}/{comment_id}/{reply_id}")
async def delete_comment_reply(
    session_id: str,
    sentence_id: int,
    comment_id: str,
    reply_id: str,
    triple_id: Optional[str] = None,
    version_name: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(current_user)
):
    user_id = str(user.get("id") or "").strip()
    json_path, session = _load_session_for_access(session_id)

    if triple_id:
        sentence, triple = _find_target_triple_and_sentence(session, version_name, sentence_id, triple_id)
        if not sentence or not triple:
            raise HTTPException(status_code=404, detail="Sentence or triple not found.")
        comments = triple.get("triple_comments", [])
    else:
        sentence = _find_target_sentence(session, version_name, sentence_id)
        if not sentence:
            raise HTTPException(status_code=404, detail="Sentence not found.")
        comments = sentence.get("sentence_comments", [])

    comment = None
    for c in comments:
        if c.get("id") == comment_id:
            comment = c
            break

    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found.")

    replies = comment.get("replies", [])
    _delete_reply_recursive(replies, reply_id, user_id)
    _save_loaded_session(json_path, session)

    return {"ok": True}


@app.post("/api/suggestions/reply")
async def add_suggestion_reply(body: SuggestionReplyRequest, user: Dict[str, Any] = Depends(current_user)):
    user_name = display_name(user)
    user_id = str(user.get("id") or "").strip()
    json_path, session = _load_session_for_access(body.session_id)

    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not sentence or not triple:
        raise HTTPException(status_code=404, detail="Sentence or triple not found.")

    suggestion = None
    for sug in triple.get("suggestions", []):
        if sug.get("id") == body.suggestion_id:
            suggestion = sug
            break

    if not suggestion:
        raise HTTPException(status_code=404, detail="Suggestion not found.")

    reply_id = f"reply_{uuid.uuid4().hex[:8]}"
    reply = {
        "id": reply_id,
        "user_id": user_id,
        "author": user_name,
        "text": body.text,
        "created_at": datetime.utcnow().isoformat(),
        "read_by": [user_id] if user_id else [],
        "parent_reply_id": body.parent_reply_id if body.parent_reply_id else None,
    }

    if "replies" not in suggestion:
        suggestion["replies"] = []
    suggestion["replies"].append(reply)

    _save_loaded_session(json_path, session)

    return {"ok": True, "reply": reply}


@app.delete("/api/suggestions/reply/{session_id}/{sentence_id}/{triple_id}/{suggestion_id}/{reply_id}")
async def delete_suggestion_reply(
    session_id: str,
    sentence_id: int,
    triple_id: str,
    suggestion_id: str,
    reply_id: str,
    version_name: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(current_user)
):
    user_id = str(user.get("id") or "").strip()
    json_path, session = _load_session_for_access(session_id)

    sentence, triple = _find_target_triple_and_sentence(session, version_name, sentence_id, triple_id)
    if not sentence or not triple:
        raise HTTPException(status_code=404, detail="Sentence or triple not found.")

    suggestion = None
    for sug in triple.get("suggestions", []):
        if sug.get("id") == suggestion_id:
            suggestion = sug
            break

    if not suggestion:
        raise HTTPException(status_code=404, detail="Suggestion not found.")

    replies = suggestion.get("replies", [])
    _delete_reply_recursive(replies, reply_id, user_id)
    _save_loaded_session(json_path, session)

    return {"ok": True}


@app.post("/api/notifications/read")
async def mark_notification_read(body: NotificationReadRequest, user: Dict[str, Any] = Depends(current_user)):
    user_id = str(user.get("id") or "").strip()
    if not user_id:
        return {"ok": False, "detail": "User not authenticated"}
        
    json_path, session = _load_session_for_access(body.session_id)
    modified = False

    for sentence in session.get("sentences", []):
        # 1. Check sentence comments
        for comment in sentence.get("sentence_comments", []):
            if comment.get("id") == body.item_id:
                if "read_by" not in comment:
                    comment["read_by"] = []
                if user_id not in comment["read_by"]:
                    comment["read_by"].append(user_id)
                    modified = True
            for r in comment.get("replies", []):
                if r.get("id") == body.item_id:
                    if "read_by" not in r:
                        r["read_by"] = []
                    if user_id not in r["read_by"]:
                        r["read_by"].append(user_id)
                        modified = True

        # 2. Check triples (comments, suggestions, suggestion replies)
        for triple in sentence.get("triples", []):
            for comment in triple.get("triple_comments", []):
                if comment.get("id") == body.item_id:
                    if "read_by" not in comment:
                        comment["read_by"] = []
                    if user_id not in comment["read_by"]:
                        comment["read_by"].append(user_id)
                        modified = True
                for r in comment.get("replies", []):
                    if r.get("id") == body.item_id:
                        if "read_by" not in r:
                            r["read_by"] = []
                        if user_id not in r["read_by"]:
                            r["read_by"].append(user_id)
                            modified = True

            for sug in triple.get("suggestions", []):
                if sug.get("id") == body.item_id:
                    if "read_by" not in sug:
                        sug["read_by"] = []
                    if user_id not in sug["read_by"]:
                        sug["read_by"].append(user_id)
                        modified = True
                for r in sug.get("replies", []):
                    if r.get("id") == body.item_id:
                        if "read_by" not in r:
                            r["read_by"] = []
                        if user_id not in r["read_by"]:
                            r["read_by"].append(user_id)
                            modified = True

    if modified:
        _save_loaded_session(json_path, session)

    return {"ok": True}


@app.post("/api/notifications/read-all")
async def mark_all_notifications_read(body: NotificationReadAllRequest, user: Dict[str, Any] = Depends(current_user)):
    user_id = str(user.get("id") or "").strip()
    if not user_id:
        return {"ok": False, "detail": "User not authenticated"}
        
    json_path, session = _load_session_for_access(body.session_id)
    modified = False

    for sentence in session.get("sentences", []):
        # 1. Sentence comments
        for comment in sentence.get("sentence_comments", []):
            if "read_by" not in comment:
                comment["read_by"] = []
            if user_id not in comment["read_by"]:
                comment["read_by"].append(user_id)
                modified = True
            for r in comment.get("replies", []):
                if "read_by" not in r:
                    r["read_by"] = []
                if user_id not in r["read_by"]:
                    r["read_by"].append(user_id)
                    modified = True

        # 2. Triples
        for triple in sentence.get("triples", []):
            for comment in triple.get("triple_comments", []):
                if "read_by" not in comment:
                    comment["read_by"] = []
                if user_id not in comment["read_by"]:
                    comment["read_by"].append(user_id)
                    modified = True
                for r in comment.get("replies", []):
                    if "read_by" not in r:
                        r["read_by"] = []
                    if user_id not in r["read_by"]:
                        r["read_by"].append(user_id)
                        modified = True

            for sug in triple.get("suggestions", []):
                if "read_by" not in sug:
                    sug["read_by"] = []
                if user_id not in sug["read_by"]:
                    sug["read_by"].append(user_id)
                    modified = True
                for r in sug.get("replies", []):
                    if "read_by" not in r:
                        r["read_by"] = []
                    if user_id not in r["read_by"]:
                        r["read_by"].append(user_id)
                        modified = True

    if modified:
        _save_loaded_session(json_path, session)

    return {"ok": True}



@app.post("/api/session/{session_id}/withdraw-grading")
async def withdraw_my_grading(session_id: str, user: Dict[str, Any] = Depends(current_user)):
    """Removes the caller's own grading work from the active version; it can be restored later."""
    json_path, session = _load_session_for_access(session_id)
    if _is_session_owner(session, json_path, user):
        raise HTTPException(status_code=403, detail="The session owner does not grade, so there is no grading to remove.")
    user_id = str(user.get("id") or "").strip()
    active = _resolve_current_version_name(session)
    version = next((v for v in session.get("versions") or [] if v.get("name") == active), None)
    if version is None:
        raise HTTPException(status_code=404, detail="Active version not found.")
    removed = _strip_user_work(version.get("sentences") or [], user)
    if not removed:
        raise HTTPException(status_code=400, detail="You have no grading in this session to remove.")
    session["sentences"] = copy.deepcopy(version.get("sentences") or [])
    draft = session.get("owner_draft")
    if isinstance(draft, dict):
        _strip_user_work(draft.get("sentences") or [], user)
    records = session.setdefault("withdrawn_grading", {})
    previous = records.get(user_id) if (records.get(user_id) or {}).get("version_name") == active else None
    records[user_id] = {
        "version_name": active,
        "withdrawn_at": datetime.utcnow().isoformat(),
        "items": (previous or {}).get("items", []) + removed,
    }
    _save_loaded_session(json_path, session)
    await manager.broadcast(session_id, {"type": "session_updated", "version_name": active, "updated_by": user_id})
    return {"ok": True, "removed": len(removed)}


@app.post("/api/session/{session_id}/restore-grading")
async def restore_my_grading(session_id: str, user: Dict[str, Any] = Depends(current_user)):
    """Puts back the caller's removed grading work (only where nothing newer is in its place)."""
    json_path, session = _load_session_for_access(session_id)
    user_id = str(user.get("id") or "").strip()
    active = _resolve_current_version_name(session)
    record = (session.get("withdrawn_grading") or {}).get(user_id)
    if not record or record.get("version_name") != active:
        raise HTTPException(status_code=404, detail="There is no removed grading to restore for the current version.")
    version = next((v for v in session.get("versions") or [] if v.get("name") == active), None)
    if version is None:
        raise HTTPException(status_code=404, detail="Active version not found.")
    restored = _restore_user_work(version.setdefault("sentences", []), user_id, record.get("items") or [])
    session["sentences"] = copy.deepcopy(version["sentences"])
    session["withdrawn_grading"].pop(user_id, None)
    _save_loaded_session(json_path, session)
    await manager.broadcast(session_id, {"type": "session_updated", "version_name": active, "updated_by": user_id})
    return {"ok": True, "restored": restored}


@app.post("/api/triples/mark-removal")
async def mark_triple_removal(body: MarkTripleRemovalRequest, user: Dict[str, Any] = Depends(current_user)):
    json_path, session = _load_session_for_access(body.session_id)

    sentence, triple = _find_target_triple_and_sentence(session, body.version_name, body.sentence_id, body.triple_id)
    if not sentence or not triple:
        raise HTTPException(status_code=404, detail="Sentence or triple not found.")

    requests = _removal_requests(triple)
    caller_id = str(user.get("id") or "").strip()
    if body.marked:
        requests.setdefault(caller_id, {"user_id": caller_id, "user_name": display_name(user),
                                        "reason": "Not needed", "requested_at": datetime.utcnow().isoformat()})
    elif _is_session_owner(session, json_path, user):
        requests = {}
    else:
        requests.pop(caller_id, None)
    _set_removal_requests(triple, requests)

    # Also sync to top-level sentences if distinct
    for s in session.get("sentences", []):
        sid = str(s.get("id") or s.get("sentence_id") or "")
        target_sid = str(sentence.get("id") or sentence.get("sentence_id") or "")
        if sid == target_sid:
            for t in s.get("triples", []):
                tid = str(t.get("id") or t.get("triple_id") or "")
                target_tid = str(triple.get("id") or triple.get("triple_id") or "")
                if tid == target_tid:
                    for key in ("removal_requests", "marked_for_removal", "marked_for_removal_by",
                                "marked_for_removal_by_name", "removal_reason"):
                        t[key] = copy.deepcopy(triple.get(key))

    _save_loaded_session(json_path, session)

    return {"ok": True}


# ---------------------------------------------------------------------------
# Evaluation endpoints
# ---------------------------------------------------------------------------

class EvaluationRequest(BaseModel):
    match_mode: str = "soft"  # "exact" or "soft"
    gold_source: str = "graded_only"  # "graded_only" or "all"


class EvaluationPreviewRequest(BaseModel):
    gold_source: str = "graded_only"


@app.post("/api/evaluate/{session_id}/preview")
async def evaluate_preview_endpoint(
    session_id: str,
    body: EvaluationPreviewRequest,
    user: Dict[str, Any] = Depends(current_user),
):
    """Return a lightweight preview of which sentences will be evaluated.
    Does NOT run stanza — just returns sentence metadata."""
    _, session = _load_session_for_access(session_id)
    user_scoped_session = _session_for_user_view(session, user)

    sentences = user_scoped_session.get("sentences", [])
    review = []
    total_gold = 0
    for s in sentences:
        all_triples = s.get("triples", [])
        graded_count = sum(1 for t in all_triples if t.get("grade") is not None)
        if body.gold_source == "graded_only":
            gold_count = graded_count
        else:
            gold_count = len(all_triples)
        total_gold += gold_count
        review.append({
            "sentence_id": s.get("id"),
            "text": (s.get("text") or "").strip(),
            "total_triples": len(all_triples),
            "graded_triples": graded_count,
            "gold_triples_used": gold_count,
            "has_text": bool((s.get("text") or "").strip()),
        })

    return {
        "session_id": session_id,
        "gold_source": body.gold_source,
        "total_sentences": len(sentences),
        "sentences_with_text": sum(1 for r in review if r["has_text"]),
        "sentences_with_gold": sum(1 for r in review if r["gold_triples_used"] > 0),
        "total_gold_triples": total_gold,
        "sentences": review,
    }


@app.post("/api/evaluate/{session_id}")
async def evaluate_session_endpoint(
    session_id: str,
    body: EvaluationRequest,
    user: Dict[str, Any] = Depends(current_user),
):
    """Run OpenIE evaluation against a graded session and return P/R/F1 results."""
    _, session = _load_session_for_access(session_id)
    user_scoped_session = _session_for_user_view(session, user)

    if body.match_mode not in ("exact", "soft"):
        raise HTTPException(status_code=400, detail="match_mode must be 'exact' or 'soft'.")
    if body.gold_source not in ("graded_only", "all"):
        raise HTTPException(status_code=400, detail="gold_source must be 'graded_only' or 'all'.")

    # Lazy import so stanza only loads when this endpoint is called
    try:
        from openie_eval import evaluate_session as _eval_session
    except ImportError:
        raise HTTPException(
            status_code=503,
            detail="OpenIE evaluation module not available. Ensure stanza is installed.",
        )

    try:
        result = _eval_session(
            user_scoped_session,
            match_mode=body.match_mode,
            gold_source=body.gold_source,
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Evaluation failed.")

    # Store the owner's result on the session so it can be retrieved later; other users'
    # runs are returned but never replace the stored evaluation.
    session_path, _ = _load_session_for_access(session_id)
    if _is_session_owner(session, session_path, user):
        session["evaluation"] = result
        session["evaluation"]["evaluated_at"] = datetime.utcnow().isoformat()
        _save_loaded_session(session_path, session)

    return result


@app.get("/api/evaluate/{session_id}/download/{fmt}")
async def download_evaluation(
    session_id: str,
    fmt: str,
    user: Dict[str, Any] = Depends(current_user),
):
    """Download the last evaluation result for a session as JSON or CSV."""
    session_path, session = _load_session_for_access(session_id)
    if not _is_session_owner(session, session_path, user):
        raise HTTPException(status_code=403, detail="Only the session owner can download the stored evaluation.")

    evaluation = session.get("evaluation")
    if not evaluation:
        raise HTTPException(
            status_code=404,
            detail="No evaluation found for this session. Run POST /api/evaluate/{session_id} first.",
        )

    fmt = fmt.lower()
    filename_base = session.get("source_filename", "session").rsplit(".", 1)[0]

    if fmt == "json":
        data = json.dumps(evaluation, indent=2, ensure_ascii=False).encode("utf-8")
        media_type = "application/json"
        disposition = f'attachment; filename="{filename_base}_evaluation.json"'

    elif fmt == "csv":
        import io as _io
        import csv as _csv
        rows = []
        for s in evaluation.get("per_sentence", []):
            gold_str = "; ".join(
                f"{t.get('subject','')} | {t.get('predicate','')} | {t.get('object','')}"
                for t in s.get("gold_triples", [])
            )
            pred_str = "; ".join(
                f"{t.get('subject','')} | {t.get('predicate','')} | {t.get('object','')}"
                for t in s.get("pred_triples", [])
            )
            rows.append({
                "session_id":     evaluation.get("session_id", ""),
                "source_file":    evaluation.get("source_filename", ""),
                "match_mode":     evaluation.get("match_mode", ""),
                "gold_source":    evaluation.get("gold_source", "graded_only"),
                "sentence_id":    s["sentence_id"],
                "sentence_text":  s["sentence_text"],
                "n_gold":         s["n_gold"],
                "n_pred":         s["n_pred"],
                "true_positives": s["true_positives"],
                "precision":      s["precision"],
                "recall":         s["recall"],
                "f1":             s["f1"],
                "gold_triples":   gold_str,
                "pred_triples":   pred_str,
            })
        for agg_key in ("macro", "micro"):
            agg = evaluation.get(agg_key, {})
            rows.append({
                "session_id": evaluation.get("session_id", ""),
                "source_file": evaluation.get("source_filename", ""),
                "match_mode": evaluation.get("match_mode", ""),
                "gold_source": evaluation.get("gold_source", "graded_only"),
                "sentence_id": f"[{agg_key}]",
                "sentence_text": "",
                "n_gold": agg.get("n_gold", ""),
                "n_pred": agg.get("n_pred", ""),
                "true_positives": agg.get("true_positives", ""),
                "precision": agg.get("precision", ""),
                "recall": agg.get("recall", ""),
                "f1": agg.get("f1", ""),
                "gold_triples": "",
                "pred_triples": "",
            })
        fieldnames = [
            "session_id", "source_file", "match_mode", "sentence_id",
            "gold_source",
            "sentence_text", "n_gold", "n_pred", "true_positives",
            "precision", "recall", "f1", "gold_triples", "pred_triples",
        ]
        buf = _io.StringIO()
        writer = _csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        data = buf.getvalue().encode("utf-8-sig")
        media_type = "text/csv"
        disposition = f'attachment; filename="{filename_base}_evaluation.csv"'

    else:
        raise HTTPException(status_code=400, detail="Format must be 'json' or 'csv'.")

    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": disposition},
    )


# ---------------------------------------------------------------------------
# Serve the React build in production
# Mount AFTER all API routes so /api/* is never intercepted.
# ---------------------------------------------------------------------------
if _FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(_FRONTEND_DIST), html=True), name="static")
else:
    from fastapi.responses import RedirectResponse

    @app.get("/", include_in_schema=False)
    async def root_redirect():
        return RedirectResponse(url="/docs" if _API_DOCS_ENABLED else "/api/health")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
