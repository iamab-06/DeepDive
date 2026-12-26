from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import BaseModel, Field

from app.agent.visual.chess_board import (
    BoardBounds,
    ChessPiece,
    ChessState,
    Color,
    PieceType,
    square_to_viewport_center,
    verify_move_transition,
    viewport_point_to_square,
)
from app.browser.adapter import BrowserAdapter
from app.browser.actions import DragBetweenAction, PageObservation
from app.permissions import PermissionDecisionStatus, PermissionEngine


class DomPiece(BaseModel):
    color: Color
    piece_type: PieceType
    center_x: float
    center_y: float


class LichessBoardSnapshot(BaseModel):
    """Structured snapshot extracted from Lichess <cg-board> DOM."""

    bounds: BoardBounds
    orientation: Color = "white"
    pieces: list[DomPiece] = Field(default_factory=list)
    active_turn: Color | None = None
    last_move_squares: list[str] = Field(default_factory=list)
    result_text: str = ""
    is_game_over: bool = False


class ChessMoveRecord(BaseModel):
    ply: int
    uci: str
    verified: bool
    note: str = ""
    latency_ms: float = 0.0


class ChessGameReport(BaseModel):
    status: Literal[
        "checkmate",
        "stalemate",
        "game_over",
        "ambiguous_position",
        "permission_blocked",
        "move_failed",
        "max_moves_reached",
        "timeout",
        "cancelled",
    ]
    total_moves: int = 0
    successful_moves: int = 0
    failed_moves: int = 0
    invalid_moves_attempted: int = 0
    duration_ms: float = 0.0
    final_fen: str = ""
    summary: str = ""
    moves: list[ChessMoveRecord] = Field(default_factory=list)


def extract_chess_state_from_snapshot(
    snapshot: LichessBoardSnapshot,
    *,
    fallback_turn: Color = "white",
) -> ChessState:
    """Convert a Lichess DOM board snapshot into a validated `ChessState`.

    Raises ValueError if the position is ambiguous (overlapping pieces, missing kings).
    """
    board: dict[str, ChessPiece] = {}
    for dp in snapshot.pieces:
        sq = viewport_point_to_square(
            dp.center_x,
            dp.center_y,
            snapshot.bounds,
            orientation=snapshot.orientation,
        )
        if sq is None:
            raise ValueError(
                f"Piece ({dp.color} {dp.piece_type}) at ({dp.center_x}, {dp.center_y}) lies outside board bounds."
            )
        if sq in board:
            raise ValueError(f"Ambiguous board: multiple pieces mapped to square '{sq}'.")
        board[sq] = ChessPiece(color=dp.color, piece_type=dp.piece_type)

    white_kings = sum(1 for p in board.values() if p.color == "white" and p.piece_type == "king")
    black_kings = sum(1 for p in board.values() if p.color == "black" and p.piece_type == "king")
    if white_kings != 1 or black_kings != 1:
        raise ValueError(
            f"Ambiguous board: expected 1 white king and 1 black king, got white={white_kings}, black={black_kings}."
        )

    turn = snapshot.active_turn or fallback_turn
    return ChessState(board=board, turn=turn)


SnapshotProvider = Callable[[], Awaitable[LichessBoardSnapshot]]


def make_extension_snapshot_provider(
    adapter: object,
    tab_id: str,
    *,
    task_id: str | None = None,
) -> SnapshotProvider:
    """Create a SnapshotProvider backed by ExtensionBrowserAdapter.extract_chess_board()."""

    async def _provider() -> LichessBoardSnapshot:
        raw = await adapter.extract_chess_board(tab_id, task_id=task_id)  # type: ignore[attr-defined]
        if raw is None:
            raise ValueError(f"No Lichess chessboard found on tab '{tab_id}'.")
        return LichessBoardSnapshot.model_validate(raw)

    return _provider


class ChessGameRunner:
    """Executes a chess game through the existing BrowserAdapter and PermissionEngine.

    Never bypasses permissions, never retries uncertain moves, and stops safely
    on ambiguous positions, game completion, max moves, or timeout.
    """

    def __init__(
        self,
        *,
        adapter: BrowserAdapter,
        permissions: PermissionEngine,
        snapshot_provider: SnapshotProvider,
        player_color: Color = "white",
        max_moves: int = 80,
        max_duration_seconds: float = 180.0,
        opponent_wait_seconds: float = 0.2,
        max_opponent_polls: int = 20,
    ) -> None:
        self.adapter = adapter
        self.permissions = permissions
        self.snapshot_provider = snapshot_provider
        self.player_color = player_color
        self.max_moves = max(1, max_moves)
        self.max_duration_seconds = max(1.0, max_duration_seconds)
        self.opponent_wait_seconds = max(0.0, opponent_wait_seconds)
        self.max_opponent_polls = max(1, max_opponent_polls)

    async def play(
        self,
        *,
        tab_id: str,
        task_id: str,
        cancel_event: asyncio.Event | None = None,
    ) -> ChessGameReport:
        t0 = time.perf_counter()
        records: list[ChessMoveRecord] = []
        successful = 0
        failed = 0
        invalid_attempted = 0
        last_fen = ""

        def _finish(status: str, summary: str) -> ChessGameReport:
            return ChessGameReport(
                status=status,  # type: ignore[arg-type]
                total_moves=len(records),
                successful_moves=successful,
                failed_moves=failed,
                invalid_moves_attempted=invalid_attempted,
                duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                final_fen=last_fen,
                summary=summary,
                moves=records,
            )

        while successful < self.max_moves:
            if cancel_event is not None and cancel_event.is_set():
                return _finish("cancelled", "Chess game cancelled.")
            if (time.perf_counter() - t0) >= self.max_duration_seconds:
                return _finish("timeout", f"Exceeded max duration ({self.max_duration_seconds:.0f}s).")

            snapshot = await self.snapshot_provider()
            if snapshot.is_game_over:
                return _finish("game_over", snapshot.result_text or "Game over reported by board.")

            try:
                state = extract_chess_state_from_snapshot(snapshot, fallback_turn=self.player_color)
            except ValueError as exc:
                return _finish("ambiguous_position", str(exc))
            last_fen = state.to_fen()

            gs = state.game_status()
            if gs in {"checkmate", "stalemate"}:
                return _finish(gs, f"Terminal position reached: {gs}.")

            # Wait cleanly if it is currently the opponent's turn.
            if state.turn != self.player_color:
                progressed = False
                for _ in range(self.max_opponent_polls):
                    if cancel_event is not None and cancel_event.is_set():
                        return _finish("cancelled", "Cancelled while waiting for opponent.")
                    if (time.perf_counter() - t0) >= self.max_duration_seconds:
                        return _finish("timeout", "Timed out waiting for opponent move.")
                    await asyncio.sleep(self.opponent_wait_seconds)
                    next_snap = await self.snapshot_provider()
                    if next_snap.is_game_over:
                        return _finish("game_over", next_snap.result_text or "Game over.")
                    try:
                        next_state = extract_chess_state_from_snapshot(next_snap, fallback_turn=state.turn)
                    except ValueError as exc:
                        return _finish("ambiguous_position", str(exc))
                    last_fen = next_state.to_fen()
                    if next_state.game_status() in {"checkmate", "stalemate"}:
                        return _finish(next_state.game_status(), f"Terminal position: {next_state.game_status()}.")
                    if next_state.turn == self.player_color:
                        snapshot = next_snap
                        state = next_state
                        progressed = True
                        break
                if not progressed:
                    return _finish("timeout", "Opponent did not complete a move before poll limit.")

            uci = state.choose_move()
            if not uci:
                gs2 = state.game_status()
                return _finish(gs2 if gs2 in {"checkmate", "stalemate"} else "game_over", "No legal moves left.")
            if not state.is_legal_move(uci):
                invalid_attempted += 1
                return _finish("move_failed", f"Selected illegal move '{uci}'.")

            sx, sy = square_to_viewport_center(uci[:2], snapshot.bounds, orientation=snapshot.orientation)
            ex, ey = square_to_viewport_center(uci[2:4], snapshot.bounds, orientation=snapshot.orientation)

            obs = await self.adapter.observe(tab_id, include_screenshot=False)
            action = DragBetweenAction(
                start_x=sx,
                start_y=sy,
                end_x=ex,
                end_y=ey,
                observation_id=obs.observation_id,
                duration_ms=250,
                reason=f"Play legal chess move {uci}",
            )
            perm = self.permissions.evaluate(action, observation=obs, task_id=task_id)
            if perm.status != PermissionDecisionStatus.ALLOW:
                return _finish("permission_blocked", f"PermissionEngine blocked move {uci}: {perm.reason}")

            move_t0 = time.perf_counter()
            res = await self.adapter.execute_action(
                tab_id,
                action,
                expected_observation_id=obs.observation_id,
                current_observation=obs,
                cancel_event=cancel_event,
                task_id=task_id,
            )
            move_ms = round((time.perf_counter() - move_t0) * 1000, 1)
            if not res.success:
                failed += 1
                records.append(ChessMoveRecord(ply=len(records) + 1, uci=uci, verified=False, note=res.error or "Execution failed", latency_ms=move_ms))
                # Do NOT blindly retry an uncertain move.
                return _finish("move_failed", f"Move {uci} failed: {res.error}")

            after_snap = await self.snapshot_provider()
            if after_snap.is_game_over:
                successful += 1
                records.append(ChessMoveRecord(ply=len(records) + 1, uci=uci, verified=True, note="Game ended on move.", latency_ms=move_ms))
                return _finish("game_over", after_snap.result_text or "Game over.")
            try:
                expected_after_turn = ChessState.opponent(state.turn)
                after_state = extract_chess_state_from_snapshot(after_snap, fallback_turn=expected_after_turn)
            except ValueError as exc:
                failed += 1
                records.append(ChessMoveRecord(ply=len(records) + 1, uci=uci, verified=False, note=str(exc), latency_ms=move_ms))
                return _finish("ambiguous_position", str(exc))

            ver = verify_move_transition(state, after_state, uci)
            if not ver.valid_transition:
                failed += 1
                records.append(ChessMoveRecord(ply=len(records) + 1, uci=uci, verified=False, note=ver.reason, latency_ms=move_ms))
                return _finish("move_failed", ver.reason)

            successful += 1
            last_fen = after_state.to_fen()
            records.append(ChessMoveRecord(ply=len(records) + 1, uci=uci, verified=True, note=ver.reason, latency_ms=move_ms))

            post_gs = after_state.game_status()
            if post_gs in {"checkmate", "stalemate"}:
                return _finish(post_gs, f"Terminal position reached after {uci}: {post_gs}.")

        return _finish("max_moves_reached", f"Reached max_moves limit ({self.max_moves}).")
