import pytest

from app.agent.loop import _verify_transition
from app.agent.visual.chess_board import (
    STARTING_FEN,
    BoardBounds,
    ChessState,
    image_to_css_coords,
    square_to_viewport_center,
    verify_move_transition,
    viewport_point_to_square,
)
from app.browser.actions import ClickAtAction, PageObservation


def test_board_coordinate_mapping_both_orientations_and_hidpi():
    bounds = BoardBounds(x=100, y=50, width=400, height=400, device_pixel_ratio=1.5)

    # White orientation: a1 bottom-left, h8 top-right
    ax, ay = square_to_viewport_center("a1", bounds, orientation="white")
    hx, hy = square_to_viewport_center("h8", bounds, orientation="white")
    assert (ax, ay) == (125.0, 425.0)
    assert (hx, hy) == (475.0, 75.0)
    assert viewport_point_to_square(ax, ay, bounds, orientation="white") == "a1"
    assert viewport_point_to_square(hx, hy, bounds, orientation="white") == "h8"
    assert viewport_point_to_square(10, 10, bounds, orientation="white") is None

    # Black orientation flips both axes
    bx, by = square_to_viewport_center("a1", bounds, orientation="black")
    assert (bx, by) == (475.0, 75.0)
    assert viewport_point_to_square(bx, by, bounds, orientation="black") == "a1"

    # HiDPI conversion
    cx, cy = image_to_css_coords(450, 900, device_pixel_ratio=1.5)
    assert (cx, cy) == (300.0, 600.0)


def test_fen_parsing_legal_moves_and_illegal_move_rejection():
    state = ChessState.from_fen(STARTING_FEN)
    assert state.turn == "white"
    assert state.game_status() == "ongoing"
    legal = state.legal_moves()
    assert len(legal) == 20
    assert "e2e4" in legal
    assert "g1f3" in legal
    assert "e2e5" not in legal

    nxt = state.apply_move("e2e4")
    assert nxt.turn == "black"
    assert "e4" in nxt.board and "e2" not in nxt.board

    ver = verify_move_transition(state, nxt, "e2e4")
    assert ver.valid_transition is True
    assert ver.turn_changed is True

    # Failed move verification (piece didn't move)
    bad_ver = verify_move_transition(state, state, "e2e4")
    assert bad_ver.valid_transition is False

    # Illegal move raises ValueError
    with pytest.raises(ValueError, match="Illegal move"):
        state.apply_move("e2e5")


def test_checkmate_stalemate_promotion_and_engine_choice():
    # Fool's mate: black queen can deliver checkmate with d8h4 -> e1 checkmate
    mate_fen = "rnb1kbnr/pppp1ppp/8/4p3/6Pq/5P2/PPPPP2P/RNBQKBNR w KQkq - 1 3"
    mate_state = ChessState.from_fen(mate_fen)
    assert mate_state.is_in_check("white") is True
    assert mate_state.game_status() == "checkmate"
    assert mate_state.choose_move() is None

    # Stalemate position: Black king trapped with no legal moves
    stale_fen = "7k/5Q2/6K1/8/8/8/8/8 b - - 0 1"
    stale_state = ChessState.from_fen(stale_fen)
    assert stale_state.is_in_check("black") is False
    assert stale_state.game_status() == "stalemate"

    # Promotion: white pawn e7 -> e8q
    promo_fen = "7k/4P3/8/8/8/8/8/4K3 w - - 0 1"
    promo_state = ChessState.from_fen(promo_fen)
    assert "e7e8q" in promo_state.legal_moves()
    after_promo = promo_state.apply_move("e7e8q")
    assert after_promo.board["e8"].piece_type == "queen"
    assert promo_state.choose_move() == "e7e8q"


def test_verify_transition_rejects_background_text_tick_on_visual_click():
    before = PageObservation(
        observation_id="o1",
        url="https://lichess.org/",
        title="lichess.org",
        active_tab_index=0,
        tabs=[],
        elements=[],
        text_excerpt="14,200 players online",
        screenshot_hash="same_hash_123",
        observation_latency_ms=1.0,
    )
    after = PageObservation(
        observation_id="o2",
        url="https://lichess.org/",
        title="lichess.org",
        active_tab_index=0,
        tabs=[],
        elements=[],
        text_excerpt="14,205 players online",  # background counter ticked!
        screenshot_hash="same_hash_123",  # screenshot did NOT change!
        observation_latency_ms=1.0,
    )
    ok, note = _verify_transition(ClickAtAction(x=305, y=693, observation_id="o1"), before, after)
    assert ok is False
    assert "unchanged" in note.lower()

    after_visual = after.model_copy(update={"screenshot_hash": "new_hash_456"})
    ok2, note2 = _verify_transition(ClickAtAction(x=305, y=693, observation_id="o1"), before, after_visual)
    assert ok2 is True
    assert "visual" in note2.lower()
