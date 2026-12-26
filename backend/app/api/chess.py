import logging
import re
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, ValidationError

from app.agent.visual.chess_runner import (
    LichessBoardSnapshot,
    extract_chess_state_from_snapshot,
)
from app.api.extension import _get_bridge
from app.browser.extension_bridge import ExtensionBrowserAdapter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chess", tags=["chess"])

_EXT_TAB_RE = re.compile(r"^ext_tab_(\d+)$")
_DIGITS_RE = re.compile(r"^\d+$")


def _normalize_tab_id(raw: int | str) -> tuple[str, str]:
    """Return (canonical_ext_tab_id, original_display_id) or raise ValueError."""
    if isinstance(raw, bool):
        raise ValueError("tab_id must be a positive integer or 'ext_tab_<id>'.")
    if isinstance(raw, int):
        if raw < 0:
            raise ValueError("tab_id must be non-negative.")
        return f"ext_tab_{raw}", str(raw)
    text = str(raw).strip()
    if _EXT_TAB_RE.match(text):
        return text, text
    if _DIGITS_RE.match(text):
        return f"ext_tab_{text}", text
    raise ValueError(f"Invalid tab_id '{raw}'. Expected positive integer or 'ext_tab_<id>'.")


def _is_lichess_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host == "lichess.org" or host.endswith(".lichess.org")


class ChessExtractRequest(BaseModel):
    tab_id: Any = Field(..., description="Browser tab ID (integer or 'ext_tab_<id>')")


class ExtractedPieceInfo(BaseModel):
    color: str
    piece_type: str
    square: str


class BoardDimensionsInfo(BaseModel):
    x: float
    y: float
    width: float
    height: float
    device_pixel_ratio: float = 1.0


class ChessExtractResponse(BaseModel):
    success: bool = True
    tab_id: str
    url: str
    orientation: str
    fen: str
    piece_count: int
    side_to_move: str
    game_status: str
    is_game_over: bool = False
    result_text: str = ""
    pieces: list[ExtractedPieceInfo]
    board_bounds: BoardDimensionsInfo
    message: str = "Chessboard extracted successfully."


@router.post("/extract", response_model=ChessExtractResponse)
async def extract_chess_board(
    request: Request,
    payload: ChessExtractRequest,
) -> ChessExtractResponse:
    """Read-only diagnostic endpoint: extract a Lichess board from an existing Brave tab."""
    try:
        canonical_tab_id, _ = _normalize_tab_id(payload.tab_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    bridge = _get_bridge(request)
    if not bridge.is_connected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Browser extension bridge is not connected. Open Brave with DEEPDIVE enabled.",
        )

    adapter = ExtensionBrowserAdapter(bridge)

    try:
        tabs = await adapter.get_tabs()
    except TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Timed out while querying browser tabs from extension.",
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected error listing tabs for chess extract")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to retrieve tabs from browser extension.",
        ) from exc

    tab = next((t for t in tabs if t.tab_id == canonical_tab_id), None)
    if tab is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tab '{canonical_tab_id}' was not found in the connected browser.",
        )

    # Read-only inspection allows idle user tabs, but refuses tabs actively owned by a task.
    if tab.assigned_task_id is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Tab '{canonical_tab_id}' is currently assigned to active task '{tab.assigned_task_id}'.",
        )

    if not _is_lichess_url(tab.url):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Tab '{canonical_tab_id}' is not a supported Lichess page ({tab.url or 'unknown URL'}).",
        )

    try:
        raw_board = await adapter.extract_chess_board(canonical_tab_id)
    except TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Timed out while extracting chessboard from Lichess tab.",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Malformed RPC response from extension: {exc}",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected error extracting chess board on %s", canonical_tab_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected server error during chessboard extraction.",
        ) from exc

    if raw_board is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="No Lichess chessboard (<cg-board>) was found on this tab.",
        )

    try:
        snapshot = LichessBoardSnapshot.model_validate(raw_board)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Extension returned a malformed chessboard snapshot.",
        ) from exc

    try:
        state = extract_chess_state_from_snapshot(snapshot)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid chess position: {exc}",
        ) from exc

    pieces_sorted = sorted(
        (
            ExtractedPieceInfo(color=p.color, piece_type=p.piece_type, square=sq)
            for sq, p in state.board.items()
        ),
        key=lambda x: (x.color, x.piece_type, x.square),
    )

    return ChessExtractResponse(
        success=True,
        tab_id=canonical_tab_id,
        url=tab.url,
        orientation=snapshot.orientation,
        fen=state.to_fen(),
        piece_count=len(pieces_sorted),
        side_to_move=state.turn,
        game_status=state.game_status(),
        is_game_over=snapshot.is_game_over,
        result_text=snapshot.result_text,
        pieces=pieces_sorted,
        board_bounds=BoardDimensionsInfo(
            x=snapshot.bounds.x,
            y=snapshot.bounds.y,
            width=snapshot.bounds.width,
            height=snapshot.bounds.height,
            device_pixel_ratio=snapshot.bounds.device_pixel_ratio,
        ),
        message="Chessboard extracted successfully.",
    )
