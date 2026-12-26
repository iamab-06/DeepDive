import asyncio

import pytest
from fastapi.testclient import TestClient

from app.agent.visual.chess_board import STARTING_FEN, BoardBounds, ChessState, square_to_viewport_center
from app.browser import ExtensionBridge
from app.main import create_app


def _make_board_payload(state: ChessState, bounds: BoardBounds, *, orientation: str = "white") -> dict:
    pieces = []
    for sq, p in state.board.items():
        cx, cy = square_to_viewport_center(sq, bounds, orientation=orientation)  # type: ignore[arg-type]
        pieces.append({"color": p.color, "piece_type": p.piece_type, "center_x": cx, "center_y": cy})
    return {
        "bounds": bounds.model_dump(),
        "orientation": orientation,
        "pieces": pieces,
        "active_turn": state.turn,
        "result_text": "",
        "is_game_over": False,
    }


def _make_app_with_bridge(bridge: ExtensionBridge):
    app = create_app()
    app.state.extension_bridge = bridge
    return app


def test_chess_extract_disconnected_and_invalid_tab_id():
    bridge = ExtensionBridge(pairing_token="d" * 32)
    app = _make_app_with_bridge(bridge)
    with TestClient(app) as client:
        # 503 when disconnected
        r503 = client.post("/api/chess/extract", json={"tab_id": 101})
        assert r503.status_code == 503

        # 400 when invalid tab_id
        for bad in ("abc", -1, "ext_tab_xyz", True):
            r400 = client.post("/api/chess/extract", json={"tab_id": bad})
            assert r400.status_code == 400


async def test_chess_extract_full_matrix():
    bounds = BoardBounds(x=100, y=100, width=400, height=400)
    start = ChessState.from_fen(STARTING_FEN)
    cfg = {
        "tabs": [
            {
                "tab_id": "ext_tab_10",
                "index": 0,
                "url": "https://lichess.org/game1",
                "title": "Lichess",
                "owner": "user",
                "active": True,
                "state": "idle",
                "assigned_task_id": None,
            },
            {
                "tab_id": "ext_tab_20",
                "index": 1,
                "url": "https://lichess.org/busy",
                "title": "Busy",
                "owner": "agent",
                "active": False,
                "state": "active",
                "assigned_task_id": "task_other",
            },
            {
                "tab_id": "ext_tab_30",
                "index": 2,
                "url": "https://github.com",
                "title": "GitHub",
                "owner": "user",
                "active": False,
                "state": "idle",
                "assigned_task_id": None,
            },
        ],
        "board_mode": "white",
    }

    bridge = ExtensionBridge(pairing_token="x" * 32, command_timeout_seconds=0.15)

    class _MockWS:
        async def send_json(self, payload):
            if payload.get("type") != "command":
                return
            req_id = payload["request_id"]
            method = payload["method"]
            if method == "get_tabs":
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {"tabs": cfg["tabs"]},
                })
                return

            bm = cfg["board_mode"]
            if bm == "white":
                result = {"board": _make_board_payload(start, bounds, orientation="white")}
            elif bm == "black":
                result = {"board": _make_board_payload(start, bounds, orientation="black")}
            elif bm == "missing":
                result = {"board": None}
            elif bm == "malformed_type":
                result = {"board": "oops"}
            elif bm == "malformed_schema":
                result = {"board": {"orientation": "invalid", "pieces": []}}
            elif bm == "missing_king":
                b = _make_board_payload(start, bounds)
                b["pieces"] = [p for p in b["pieces"] if not (p["color"] == "white" and p["piece_type"] == "king")]
                result = {"board": b}
            elif bm == "dup_king":
                b = _make_board_payload(start, bounds)
                cx, cy = square_to_viewport_center("e4", bounds, orientation="white")
                b["pieces"].append({"color": "white", "piece_type": "king", "center_x": cx, "center_y": cy})
                result = {"board": b}
            elif bm == "overlap":
                b = {
                    "bounds": bounds.model_dump(),
                    "orientation": "white",
                    "pieces": [
                        {"color": "white", "piece_type": "king", "center_x": 125, "center_y": 475},
                        {"color": "black", "piece_type": "king", "center_x": 125, "center_y": 475},
                    ],
                }
                result = {"board": b}
            elif bm == "oob":
                b = {
                    "bounds": bounds.model_dump(),
                    "orientation": "white",
                    "pieces": [
                        {"color": "white", "piece_type": "king", "center_x": 5, "center_y": 5},
                        {"color": "black", "piece_type": "king", "center_x": 475, "center_y": 125},
                    ],
                }
                result = {"board": b}
            elif bm == "timeout":
                await asyncio.sleep(0.4)
                return
            elif bm == "internal_error":
                raise RuntimeError("boom")
            else:
                result = {"board": None}

            await bridge.handle_message({
                "type": "response",
                "request_id": req_id,
                "ok": True,
                "result": result,
            })

        async def close(self, code=1000, reason=""):
            return None

    await bridge.attach(_MockWS())  # type: ignore[arg-type]
    app = _make_app_with_bridge(bridge)

    with TestClient(app) as client:
        # 1. Success (white starting position) using integer tab_id
        r_ok = client.post("/api/chess/extract", json={"tab_id": 10})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["success"] is True
        assert body["tab_id"] == "ext_tab_10"
        assert body["orientation"] == "white"
        assert body["piece_count"] == 32
        assert body["side_to_move"] == "white"
        assert body["fen"].startswith(start.to_fen_placement())
        assert body["board_bounds"]["width"] == 400

        # 2. Success (black orientation)
        cfg["board_mode"] = "black"
        r_blk = client.post("/api/chess/extract", json={"tab_id": "ext_tab_10"})
        assert r_blk.status_code == 200
        assert r_blk.json()["orientation"] == "black"
        assert r_blk.json()["fen"].startswith(start.to_fen_placement())

        # 3. 404 missing tab
        assert client.post("/api/chess/extract", json={"tab_id": 999}).status_code == 404

        # 4. 403 tab owned by active task
        assert client.post("/api/chess/extract", json={"tab_id": 20}).status_code == 403

        # 5. 422 non-Lichess page
        assert client.post("/api/chess/extract", json={"tab_id": 30}).status_code == 422

        # 6. 422 missing board & invalid chess positions
        for bad_mode in ("missing", "missing_king", "dup_king", "overlap", "oob"):
            cfg["board_mode"] = bad_mode
            assert client.post("/api/chess/extract", json={"tab_id": 10}).status_code == 422, bad_mode

        # 7. 502 malformed RPC responses
        for bad_rpc in ("malformed_type", "malformed_schema"):
            cfg["board_mode"] = bad_rpc
            assert client.post("/api/chess/extract", json={"tab_id": 10}).status_code == 502, bad_rpc

        # 8. 504 timeout
        cfg["board_mode"] = "timeout"
        assert client.post("/api/chess/extract", json={"tab_id": 10}).status_code == 504
