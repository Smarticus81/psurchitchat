"""Per-run review session state + WebSocket control-channel hub.

One ``ReviewSession`` exists per run being reviewed. It owns:

  * the loaded review pack (rebuilt on demand),
  * agenda progress (which stops are complete),
  * staged edit diffs (proposed but not yet applied/rejected),
  * follow-up flags raised during the session,
  * the set of connected control-channel WebSocket clients.

State that must survive a server restart (agenda progress, follow-ups)
is persisted to ``<run_dir>/review/session_state.json`` on every
mutation; staged diffs are deliberately session-transient (an unconfirmed
edit should not survive a crash). The edit ledger itself is owned by
``edit_engine`` (append-only JSONL).
"""
import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import WebSocket

from review.pack_builder import build_review_pack


class ReviewSession:
    """Mutable state for one run's review session."""

    def __init__(self, run_id: str, run_dir: Path) -> None:
        self.run_id = run_id
        self.run_dir = Path(run_dir)
        self.review_dir = self.run_dir / "review"
        self.review_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._pack: Optional[Dict[str, Any]] = None
        self.staged_edits: Dict[str, Dict[str, Any]] = {}
        self._ws_clients: List[WebSocket] = []

        self.agenda_state: Dict[str, str] = {}   # stop_id → pending|complete
        self.followups: List[Dict[str, Any]] = []
        self._load_state()

    # ── Pack access ───────────────────────────────────────────────
    @property
    def pack_path(self) -> Path:
        return self.review_dir / "review_pack.json"

    def get_pack(self, rebuild: bool = False) -> Dict[str, Any]:
        """The review pack — from memory, then disk, else freshly built."""
        with self._lock:
            if rebuild or self._pack is None:
                if not rebuild and self.pack_path.exists():
                    with open(self.pack_path, encoding="utf-8") as f:
                        self._pack = json.load(f)
                else:
                    self._pack = build_review_pack(
                        self.run_dir, run_id=self.run_id)
                    with open(self.pack_path, "w", encoding="utf-8") as f:
                        json.dump(self._pack, f, indent=2, default=str)
            assert self._pack is not None
            return self._pack

    def invalidate_pack(self) -> None:
        """Drop the cached pack (e.g. after an applied edit)."""
        with self._lock:
            self._pack = None

    # ── Agenda / follow-ups (persisted) ───────────────────────────
    @property
    def state_path(self) -> Path:
        return self.review_dir / "session_state.json"

    def _load_state(self) -> None:
        if self.state_path.exists():
            try:
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.agenda_state = state.get("agenda_state", {})
                self.followups = state.get("followups", [])
            except (json.JSONDecodeError, OSError):
                pass

    def _save_state(self) -> None:
        self.state_path.write_text(json.dumps({
            "agenda_state": self.agenda_state,
            "followups": self.followups,
        }, indent=2), encoding="utf-8")

    def mark_stop_complete(self, stop_id: str) -> None:
        with self._lock:
            self.agenda_state[stop_id] = "complete"
            self._save_state()

    def add_followup(self, anchor: str, note: str) -> Dict[str, Any]:
        with self._lock:
            item = {"id": f"fu-{len(self.followups) + 1}",
                    "anchor": anchor, "note": note}
            self.followups.append(item)
            self._save_state()
            return item

    def agenda_with_state(self) -> List[Dict[str, Any]]:
        """The pack agenda annotated with per-stop completion state."""
        agenda = [dict(stop) for stop in self.get_pack()["agenda"]]
        for stop in agenda:
            stop["state"] = self.agenda_state.get(stop["stop_id"], "pending")
        return agenda

    # ── WebSocket hub ─────────────────────────────────────────────
    def register_ws(self, ws: WebSocket) -> None:
        with self._lock:
            self._ws_clients.append(ws)

    def unregister_ws(self, ws: WebSocket) -> None:
        with self._lock:
            if ws in self._ws_clients:
                self._ws_clients.remove(ws)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        """Push a control message to every connected UI client."""
        with self._lock:
            clients = list(self._ws_clients)
        for ws in clients:
            try:
                await ws.send_json(message)
            except Exception:  # noqa: BLE001 — dead client, drop it
                self.unregister_ws(ws)


class ReviewSessionManager:
    """Process-wide registry of review sessions, keyed by run id."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, ReviewSession] = {}

    def get(self, run_id: str, run_dir: Path) -> ReviewSession:
        with self._lock:
            session = self._sessions.get(run_id)
            if session is None:
                session = ReviewSession(run_id, run_dir)
                self._sessions[run_id] = session
            return session

    def peek(self, run_id: str) -> Optional[ReviewSession]:
        with self._lock:
            return self._sessions.get(run_id)


SESSIONS = ReviewSessionManager()
