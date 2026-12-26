import asyncio

import pytest
from pydantic import ValidationError

from app.agent.visual.chess_board import STARTING_FEN, BoardBounds, ChessState, square_to_viewport_center
from app.agent.visual.chess_runner import (
    ChessGameRunner,
    LichessBoardSnapshot,
    make_extension_snapshot_provider,
)
from app.browser import ExtensionBridge, ExtensionBrowserAdapter
from app.permissions import PermissionEngine, PermissionPolicy


def _board_dict(state: ChessState, bounds: BoardBounds) -> dict:
    pieces = []
    for sq, p in state.board.items():
        cx, cy = square_to_viewport_center(sq, bounds, orientation="white")
        pieces.append({"color": p.color, "piece_type": p.piece_type, "center_x": cx, "center_y": cy})
    return {
        "bounds": bounds.model_dump(),
        "orientation": "white",
        "pieces": pieces,
        "active_turn": state.turn,
        "result_text": "",
        "is_game_over": False,
    }


async def test_extract_chess_board_success_missing_invalid_tab_malformed_and_timeout():
    bounds = BoardBounds(x=100, y=100, width=400, height=400)
    start_board = _board_dict(ChessState.from_fen(STARTING_FEN), bounds)
    mode = {"case": "ok"}

    bridge = ExtensionBridge(pairing_token="c" * 32, command_timeout_seconds=0.15)

    class _FakeWS:
        async def send_json(self, payload):
            if payload.get("type") != "command":
                return
            req_id = payload["request_id"]
            if mode["case"] == "ok":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {"board": start_board},
                })
            elif mode["case"] == "missing":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {"board": None},
                })
            elif mode["case"] == "bad_tab":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": False,
                    "error": "Invalid tab_id 'bad_id'.",
                })
            elif mode["case"] == "malformed_type":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {"board": "not-a-dict"},
                })
            elif mode["case"] == "malformed_schema":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {"board": {"orientation": "purple", "pieces": []}},
                })
            elif mode["case"] == "timeout":
                # Do not reply -> trigger TimeoutError
                await asyncio.sleep(0.5)

        async def close(self, code=1000, reason=""):
            return None

    await bridge.attach(_FakeWS())  # type: ignore[arg-type]
    adapter = ExtensionBrowserAdapter(bridge)
    provider = make_extension_snapshot_provider(adapter, "ext_tab_1", task_id="chess-1")

    # 1. Success
    snap = await provider()
    assert isinstance(snap, LichessBoardSnapshot)
    assert snap.orientation == "white"
    assert len(snap.pieces) == 32

    # 2. Missing board
    mode["case"] = "missing"
    assert await adapter.extract_chess_board("ext_tab_1") is None
    with pytest.raises(ValueError, match="No Lichess chessboard"):
        await provider()

    # 3. Invalid tab ID
    mode["case"] = "bad_tab"
    with pytest.raises(RuntimeError, match="Invalid tab_id"):
        await adapter.extract_chess_board("bad_id")

    # 4. Malformed non-dict response
    mode["case"] = "malformed_type"
    with pytest.raises(ValueError, match="Malformed"):
        await adapter.extract_chess_board("ext_tab_1")

    # 5. Malformed snapshot schema
    mode["case"] = "malformed_schema"
    with pytest.raises(ValidationError):
        await provider()

    # 6. RPC timeout
    mode["case"] = "timeout"
    with pytest.raises(TimeoutError, match="timed out"):
        await adapter.extract_chess_board("ext_tab_1")


async def test_snapshot_provider_propagates_into_chess_game_runner():
    bounds = BoardBounds(x=100, y=100, width=400, height=400)
    state_ref = {"state": ChessState.from_fen("7k/8/6K1/7Q/8/8/8/8 w - - 0 1")}
    bridge = ExtensionBridge(pairing_token="r" * 32)

    class _RunnerWS:
        async def send_json(self, payload):
            if payload.get("type") != "command":
                return
            req_id = payload["request_id"]
            method = payload["method"]
            if method == "extract_chess_board":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {"board": _board_dict(state_ref["state"], bounds)},
                })
            elif method == "observe":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {
                        "observation": {
                            "observation_id": "obs_r1",
                            "url": "https://lichess.org/game",
                            "title": "Lichess",
                            "active_tab_index": 0,
                            "tabs": [],
                            "elements": [],
                            "viewport_width": 1280,
                            "viewport_height": 800,
                            "observation_latency_ms": 1.0,
                        }
                    },
                })
            elif method == "execute_action":
                uci = state_ref["state"].choose_move()
                state_ref["state"] = state_ref["state"].apply_move(uci)
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {
                        "result": {
                            "action": "drag_between",
                            "success": True,
                            "latency_ms": 10.0,
                            "url_before": "https://lichess.org/game",
                            "url_after": "https://lichess.org/game",
                            "detail": f"Played {uci}",
                        }
                    },
                })

        async def close(self, code=1000, reason=""):
            return None

    await bridge.attach(_RunnerWS())  # type: ignore[arg-type]
    adapter = ExtensionBrowserAdapter(bridge)
    provider = make_extension_snapshot_provider(adapter, "ext_tab_42", task_id="chess-rpc")

    runner = ChessGameRunner(
        adapter=adapter,
        permissions=PermissionEngine(policy=PermissionPolicy()),
        snapshot_provider=provider,
        player_color="white",
        max_moves=5,
    )
    report = await runner.play(tab_id="ext_tab_42", task_id="chess-rpc")
    assert report.status == "checkmate"
    assert report.successful_moves == 1
    assert report.moves[0].verified is True
