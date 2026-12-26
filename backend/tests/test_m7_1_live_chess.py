import base64

import pytest

from app.agent.visual.chess_board import (
    STARTING_FEN,
    BoardBounds,
    ChessState,
    square_to_viewport_center,
)
from app.agent.visual.chess_runner import (
    ChessGameRunner,
    DomPiece,
    LichessBoardSnapshot,
    extract_chess_state_from_snapshot,
)
from app.browser import ExtensionBridge, ExtensionBrowserAdapter
from app.browser.actions import ActionExecutionResult, PageObservation
from app.browser.extension_bridge import compute_screenshot_hash
from app.permissions import PermissionEngine, PermissionPolicy


def _state_to_snapshot(
    state: ChessState,
    bounds: BoardBounds,
    *,
    orientation: str = "white",
    is_game_over: bool = False,
    result_text: str = "",
) -> LichessBoardSnapshot:
    pieces = []
    for sq, p in state.board.items():
        cx, cy = square_to_viewport_center(sq, bounds, orientation=orientation)  # type: ignore[arg-type]
        pieces.append(DomPiece(color=p.color, piece_type=p.piece_type, center_x=cx, center_y=cy))
    return LichessBoardSnapshot(
        bounds=bounds,
        orientation=orientation,  # type: ignore[arg-type]
        pieces=pieces,
        active_turn=state.turn,
        is_game_over=is_game_over,
        result_text=result_text,
    )


async def test_screenshot_hash_determinism_and_bridge_roundtrip():
    img_a = base64.b64encode(b"fake-png-bytes-A").decode("ascii")
    img_b = base64.b64encode(b"fake-png-bytes-B").decode("ascii")

    ha1 = compute_screenshot_hash(img_a)
    ha2 = compute_screenshot_hash(img_a)
    hb = compute_screenshot_hash(img_b)
    assert ha1 == ha2
    assert ha1 != hb
    assert ha1 is not None and len(ha1) == 16
    assert compute_screenshot_hash(None) is None

    bridge = ExtensionBridge(pairing_token="h" * 32)

    class _HashWS:
        async def send_json(self, payload):
            if payload.get("type") == "command" and payload.get("method") == "observe":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": payload["request_id"],
                    "ok": True,
                    "result": {
                        "observation": {
                            "observation_id": "obs_h1",
                            "url": "https://lichess.org/",
                            "title": "Lichess",
                            "active_tab_index": 0,
                            "tabs": [],
                            "elements": [],
                            "screenshot_b64": img_a,
                            "observation_latency_ms": 2.0,
                        }
                    },
                })

        async def close(self, code=1000, reason=""):
            return None

    await bridge.attach(_HashWS())  # type: ignore[arg-type]
    obs = await ExtensionBrowserAdapter(bridge).observe("ext_tab_1", include_screenshot=True)
    assert obs.screenshot_hash == ha1


def test_extract_chess_state_valid_and_ambiguous():
    bounds = BoardBounds(x=100, y=100, width=400, height=400)
    start = ChessState.from_fen(STARTING_FEN)

    snap_w = _state_to_snapshot(start, bounds, orientation="white")
    extracted_w = extract_chess_state_from_snapshot(snap_w)
    assert extracted_w.to_fen_placement() == start.to_fen_placement()

    snap_b = _state_to_snapshot(start, bounds, orientation="black")
    extracted_b = extract_chess_state_from_snapshot(snap_b)
    assert extracted_b.to_fen_placement() == start.to_fen_placement()

    # Missing king rejected
    bad_king = LichessBoardSnapshot(
        bounds=bounds,
        orientation="white",
        pieces=[DomPiece(color="white", piece_type="king", center_x=125, center_y=475)],
    )
    with pytest.raises(ValueError, match="king"):
        extract_chess_state_from_snapshot(bad_king)

    # Overlapping pieces rejected
    overlap = LichessBoardSnapshot(
        bounds=bounds,
        orientation="white",
        pieces=[
            DomPiece(color="white", piece_type="king", center_x=125, center_y=475),
            DomPiece(color="black", piece_type="king", center_x=125, center_y=475),
        ],
    )
    with pytest.raises(ValueError, match="multiple pieces"):
        extract_chess_state_from_snapshot(overlap)


class _FakeChessAdapter:
    def __init__(self, state_ref: dict, bounds: BoardBounds, *, fail_move: bool = False) -> None:
        self.state_ref = state_ref
        self.bounds = bounds
        self.fail_move = fail_move
        self.actions = 0

    @property
    def is_connected(self) -> bool:
        return True

    @property
    def mode(self) -> str:
        return "extension"

    async def observe(self, tab_id: str, **kwargs) -> PageObservation:
        return PageObservation(
            observation_id=f"obs_{self.actions}",
            url="https://lichess.org/game123",
            title="Lichess",
            active_tab_index=0,
            tabs=[],
            elements=[],
            viewport_width=1280,
            viewport_height=800,
            observation_latency_ms=1.0,
        )

    async def execute_action(self, tab_id: str, action, **kwargs) -> ActionExecutionResult:
        self.actions += 1
        if self.fail_move:
            return ActionExecutionResult(
                action=action.action,
                success=False,
                latency_ms=1.0,
                url_before="https://lichess.org/game123",
                url_after="https://lichess.org/game123",
                error="Drag failed",
            )
        # Apply move described in action.reason ("Play legal chess move <uci>")
        uci = action.reason.split()[-1]
        self.state_ref["state"] = self.state_ref["state"].apply_move(uci)
        return ActionExecutionResult(
            action=action.action,
            success=True,
            latency_ms=5.0,
            url_before="https://lichess.org/game123",
            url_after="https://lichess.org/game123",
            detail=f"Played {uci}",
        )


async def test_chess_game_runner_mate_in_one_and_opponent_wait():
    bounds = BoardBounds(x=100, y=100, width=400, height=400)
    # White queen on h5 can play f7? Use clean mate-in-1: Qf7# with Kh8, Kg6, Qh5 -> Qg7#
    mate_in_1 = ChessState.from_fen("7k/8/6K1/7Q/8/8/8/8 w - - 0 1")
    ref = {"state": mate_in_1}
    adapter = _FakeChessAdapter(ref, bounds)

    runner = ChessGameRunner(
        adapter=adapter,  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        snapshot_provider=lambda: _async_snap(ref["state"], bounds),
        player_color="white",
        max_moves=5,
        max_duration_seconds=10.0,
    )
    report = await runner.play(tab_id="ext_tab_1", task_id="chess-1")
    assert report.status == "checkmate"
    assert report.successful_moves == 1
    assert report.failed_moves == 0
    assert report.moves[0].verified is True


async def _async_snap(state: ChessState, bounds: BoardBounds) -> LichessBoardSnapshot:
    return _state_to_snapshot(state, bounds, orientation="white")


async def test_chess_game_runner_stops_safely_on_failure_and_ambiguous_board():
    bounds = BoardBounds(x=100, y=100, width=400, height=400)
    ref = {"state": ChessState.from_fen(STARTING_FEN)}

    # 1. Execution failure must stop without blind retry
    fail_adapter = _FakeChessAdapter(ref, bounds, fail_move=True)
    runner_fail = ChessGameRunner(
        adapter=fail_adapter,  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        snapshot_provider=lambda: _async_snap(ref["state"], bounds),
        player_color="white",
    )
    rep_fail = await runner_fail.play(tab_id="ext_tab_1", task_id="chess-fail")
    assert rep_fail.status == "move_failed"
    assert fail_adapter.actions == 1
    assert rep_fail.failed_moves == 1

    # 2. Ambiguous empty board stops cleanly without attempting moves
    async def _bad_snap():
        return LichessBoardSnapshot(bounds=bounds, orientation="white", pieces=[])

    ok_adapter = _FakeChessAdapter(ref, bounds)
    runner_amb = ChessGameRunner(
        adapter=ok_adapter,  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        snapshot_provider=_bad_snap,
        player_color="white",
    )
    rep_amb = await runner_amb.play(tab_id="ext_tab_1", task_id="chess-amb")
    assert rep_amb.status == "ambiguous_position"
    assert ok_adapter.actions == 0
