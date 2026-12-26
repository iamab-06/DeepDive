from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

FILES = "abcdefgh"
RANKS = "12345678"
STARTING_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"

Color = Literal["white", "black"]
PieceType = Literal["pawn", "knight", "bishop", "rook", "queen", "king"]

_PIECE_FROM_CHAR: dict[str, tuple[Color, PieceType]] = {
    "P": ("white", "pawn"),
    "N": ("white", "knight"),
    "B": ("white", "bishop"),
    "R": ("white", "rook"),
    "Q": ("white", "queen"),
    "K": ("white", "king"),
    "p": ("black", "pawn"),
    "n": ("black", "knight"),
    "b": ("black", "bishop"),
    "r": ("black", "rook"),
    "q": ("black", "queen"),
    "k": ("black", "king"),
}
_CHAR_FROM_PIECE: dict[tuple[Color, PieceType], str] = {v: k for k, v in _PIECE_FROM_CHAR.items()}
_PIECE_VALUES: dict[PieceType, int] = {
    "pawn": 1,
    "knight": 3,
    "bishop": 3,
    "rook": 5,
    "queen": 9,
    "king": 100,
}


class BoardBounds(BaseModel):
    """Viewport bounding box of a chessboard (CSS pixels)."""

    x: float
    y: float
    width: float = Field(..., gt=0)
    height: float = Field(..., gt=0)
    device_pixel_ratio: float = Field(default=1.0, gt=0)


class ChessPiece(BaseModel):
    color: Color
    piece_type: PieceType


class MoveVerificationResult(BaseModel):
    valid_transition: bool
    moved_piece: str | None = None
    turn_changed: bool = False
    reason: str = ""


def parse_square(square: str) -> tuple[int, int]:
    """Convert algebraic square (e.g. 'e2') to (file_idx 0..7, rank_idx 0..7)."""
    sq = square.strip().lower()
    if len(sq) != 2 or sq[0] not in FILES or sq[1] not in RANKS:
        raise ValueError(f"Invalid chess square '{square}'.")
    return FILES.index(sq[0]), RANKS.index(sq[1])


def format_square(file_idx: int, rank_idx: int) -> str:
    if not (0 <= file_idx < 8 and 0 <= rank_idx < 8):
        raise ValueError(f"Square indices out of range: ({file_idx}, {rank_idx}).")
    return f"{FILES[file_idx]}{RANKS[rank_idx]}"


def square_to_viewport_center(
    square: str,
    bounds: BoardBounds,
    *,
    orientation: Color = "white",
) -> tuple[float, float]:
    """Map an algebraic square (e.g. 'e2') to its center (x, y) in CSS viewport coordinates."""
    f, r = parse_square(square)
    sq_w = bounds.width / 8.0
    sq_h = bounds.height / 8.0
    if orientation == "white":
        col = f
        row = 7 - r
    else:
        col = 7 - f
        row = r
    cx = bounds.x + (col + 0.5) * sq_w
    cy = bounds.y + (row + 0.5) * sq_h
    return round(cx, 1), round(cy, 1)


def image_to_css_coords(
    img_x: float,
    img_y: float,
    *,
    device_pixel_ratio: float = 1.0,
) -> tuple[float, float]:
    """Convert HiDPI screenshot pixel coordinates to CSS viewport coordinates."""
    dpr = device_pixel_ratio if device_pixel_ratio > 0 else 1.0
    return round(img_x / dpr, 1), round(img_y / dpr, 1)


def viewport_point_to_square(
    x: float,
    y: float,
    bounds: BoardBounds,
    *,
    orientation: Color = "white",
) -> str | None:
    """Map a CSS viewport point (x, y) back to an algebraic square, or None if outside board."""
    if x < bounds.x or y < bounds.y or x >= bounds.x + bounds.width or y >= bounds.y + bounds.height:
        return None
    col = int((x - bounds.x) / (bounds.width / 8.0))
    row = int((y - bounds.y) / (bounds.height / 8.0))
    col = max(0, min(7, col))
    row = max(0, min(7, row))
    if orientation == "white":
        f, r = col, 7 - row
    else:
        f, r = 7 - col, row
    return format_square(f, r)


@dataclass
class ChessState:
    """Pure-Python structured chess position with legal move validation and terminal detection."""

    board: dict[str, ChessPiece]
    turn: Color = "white"
    fullmove_number: int = 1
    halfmove_clock: int = 0

    @classmethod
    def from_fen(cls, fen: str = STARTING_FEN) -> ChessState:
        parts = fen.strip().split()
        if not parts:
            raise ValueError("Empty FEN string.")
        placement = parts[0]
        rows = placement.split("/")
        if len(rows) != 8:
            raise ValueError(f"Invalid FEN placement (expected 8 ranks): '{placement}'.")

        board: dict[str, ChessPiece] = {}
        for row_idx, rank_str in enumerate(rows):
            rank_idx = 7 - row_idx
            file_idx = 0
            for ch in rank_str:
                if ch.isdigit():
                    file_idx += int(ch)
                elif ch in _PIECE_FROM_CHAR:
                    if file_idx >= 8:
                        raise ValueError(f"FEN rank overflow in '{rank_str}'.")
                    color, ptype = _PIECE_FROM_CHAR[ch]
                    board[format_square(file_idx, rank_idx)] = ChessPiece(color=color, piece_type=ptype)
                    file_idx += 1
                else:
                    raise ValueError(f"Invalid FEN symbol '{ch}'.")
            if file_idx != 8:
                raise ValueError(f"FEN rank '{rank_str}' does not span 8 files.")

        turn: Color = "white"
        if len(parts) >= 2:
            if parts[1] == "b":
                turn = "black"
            elif parts[1] != "w":
                raise ValueError(f"Invalid FEN active color '{parts[1]}'.")

        halfmove = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else 0
        fullmove = int(parts[5]) if len(parts) >= 6 and parts[5].isdigit() else 1
        return cls(board=board, turn=turn, fullmove_number=fullmove, halfmove_clock=halfmove)

    def to_fen_placement(self) -> str:
        ranks: list[str] = []
        for rank_idx in range(7, -1, -1):
            empty = 0
            out = ""
            for file_idx in range(8):
                piece = self.board.get(format_square(file_idx, rank_idx))
                if piece is None:
                    empty += 1
                else:
                    if empty:
                        out += str(empty)
                        empty = 0
                    out += _CHAR_FROM_PIECE[(piece.color, piece.piece_type)]
            if empty:
                out += str(empty)
            ranks.append(out)
        return "/".join(ranks)

    def to_fen(self) -> str:
        t = "w" if self.turn == "white" else "b"
        return f"{self.to_fen_placement()} {t} - - {self.halfmove_clock} {self.fullmove_number}"

    def copy(self) -> ChessState:
        return ChessState(
            board={sq: ChessPiece(color=p.color, piece_type=p.piece_type) for sq, p in self.board.items()},
            turn=self.turn,
            fullmove_number=self.fullmove_number,
            halfmove_clock=self.halfmove_clock,
        )

    @staticmethod
    def opponent(color: Color) -> Color:
        return "black" if color == "white" else "white"

    def _king_square(self, color: Color) -> str | None:
        for sq, piece in self.board.items():
            if piece.color == color and piece.piece_type == "king":
                return sq
        return None

    def _pseudo_legal_targets(self, sq: str, piece: ChessPiece) -> list[str]:
        f, r = parse_square(sq)
        targets: list[str] = []
        opp = self.opponent(piece.color)

        def add_if_valid(nf: int, nr: int) -> bool:
            if not (0 <= nf < 8 and 0 <= nr < 8):
                return False
            dst = format_square(nf, nr)
            occ = self.board.get(dst)
            if occ is None:
                targets.append(dst)
                return True
            if occ.color == opp:
                targets.append(dst)
            return False

        if piece.piece_type == "pawn":
            step = 1 if piece.color == "white" else -1
            start_rank = 1 if piece.color == "white" else 6
            one = r + step
            if 0 <= one < 8 and format_square(f, one) not in self.board:
                targets.append(format_square(f, one))
                two = r + 2 * step
                if r == start_rank and format_square(f, two) not in self.board:
                    targets.append(format_square(f, two))
            for df in (-1, 1):
                nf = f + df
                if 0 <= nf < 8 and 0 <= one < 8:
                    dst = format_square(nf, one)
                    occ = self.board.get(dst)
                    if occ is not None and occ.color == opp:
                        targets.append(dst)
            return targets

        if piece.piece_type == "knight":
            for df, dr in ((1, 2), (2, 1), (2, -1), (1, -2), (-1, -2), (-2, -1), (-2, 1), (-1, 2)):
                add_if_valid(f + df, r + dr)
            return targets

        if piece.piece_type == "king":
            for df in (-1, 0, 1):
                for dr in (-1, 0, 1):
                    if df or dr:
                        add_if_valid(f + df, r + dr)
            return targets

        dirs: list[tuple[int, int]] = []
        if piece.piece_type in ("bishop", "queen"):
            dirs.extend(((1, 1), (1, -1), (-1, 1), (-1, -1)))
        if piece.piece_type in ("rook", "queen"):
            dirs.extend(((1, 0), (-1, 0), (0, 1), (0, -1)))
        for df, dr in dirs:
            nf, nr = f + df, r + dr
            while add_if_valid(nf, nr):
                nf += df
                nr += dr
        return targets

    def is_in_check(self, color: Color) -> bool:
        king_sq = self._king_square(color)
        if king_sq is None:
            return False
        opp = self.opponent(color)
        for sq, piece in self.board.items():
            if piece.color == opp and king_sq in self._pseudo_legal_targets(sq, piece):
                return True
        return False

    def legal_moves(self) -> list[str]:
        """Return all legal moves in UCI notation (e.g. 'e2e4', 'e7e8q')."""
        moves: list[str] = []
        for sq, piece in list(self.board.items()):
            if piece.color != self.turn:
                continue
            for dst in self._pseudo_legal_targets(sq, piece):
                is_promo = piece.piece_type == "pawn" and (
                    (piece.color == "white" and dst[1] == "8")
                    or (piece.color == "black" and dst[1] == "1")
                )
                candidates = [f"{sq}{dst}{p}" for p in ("q", "r", "b", "n")] if is_promo else [f"{sq}{dst}"]
                for uci in candidates:
                    nxt = self._apply_unchecked(uci)
                    if not nxt.is_in_check(self.turn):
                        moves.append(uci)
        return moves

    def _apply_unchecked(self, uci: str) -> ChessState:
        src, dst = uci[:2], uci[2:4]
        promo = uci[4].lower() if len(uci) == 5 else None
        nxt = self.copy()
        piece = nxt.board.pop(src)
        captured = nxt.board.pop(dst, None)
        if promo:
            promo_map = {"q": "queen", "r": "rook", "b": "bishop", "n": "knight"}
            piece = ChessPiece(color=piece.color, piece_type=promo_map[promo])  # type: ignore[arg-type]
        nxt.board[dst] = piece
        nxt.halfmove_clock = 0 if (piece.piece_type == "pawn" or captured is not None) else nxt.halfmove_clock + 1
        if nxt.turn == "black":
            nxt.fullmove_number += 1
        nxt.turn = nxt.opponent(nxt.turn)
        return nxt

    def is_legal_move(self, uci: str) -> bool:
        return uci.strip().lower() in self.legal_moves()

    def apply_move(self, uci: str) -> ChessState:
        norm = uci.strip().lower()
        if not self.is_legal_move(norm):
            raise ValueError(f"Illegal move '{uci}' for position '{self.to_fen()}'.")
        return self._apply_unchecked(norm)

    def game_status(self) -> Literal["ongoing", "check", "checkmate", "stalemate"]:
        moves = self.legal_moves()
        in_chk = self.is_in_check(self.turn)
        if not moves:
            return "checkmate" if in_chk else "stalemate"
        return "check" if in_chk else "ongoing"

    def choose_move(self) -> str | None:
        """Select a strong deterministic legal move (checkmate > capture > center > safe)."""
        moves = self.legal_moves()
        if not moves:
            return None
        center = {"d4", "e4", "d5", "e5"}
        best_move = moves[0]
        best_score = -10_000
        for uci in moves:
            score = 0
            dst = uci[2:4]
            target = self.board.get(dst)
            if target is not None:
                score += _PIECE_VALUES[target.piece_type] * 10
            if len(uci) == 5 and uci[4] == "q":
                score += 80
            if dst in center:
                score += 4
            nxt = self._apply_unchecked(uci)
            st = nxt.game_status()
            if st == "checkmate":
                return uci
            if st == "check":
                score += 6
            if st == "stalemate":
                score -= 50
            if score > best_score:
                best_score = score
                best_move = uci
        return best_move


def verify_move_transition(
    before: ChessState,
    after: ChessState,
    expected_uci: str,
) -> MoveVerificationResult:
    """Verify that a chessboard actually transitioned according to `expected_uci`."""
    norm = expected_uci.strip().lower()
    src, dst = norm[:2], norm[2:4]
    turn_changed = after.turn != before.turn
    moved_piece = before.board.get(src)
    if moved_piece is None:
        return MoveVerificationResult(
            valid_transition=False,
            turn_changed=turn_changed,
            reason=f"No piece existed on source square '{src}' before move.",
        )
    if src in after.board:
        return MoveVerificationResult(
            valid_transition=False,
            turn_changed=turn_changed,
            reason=f"Piece is still on source square '{src}'; move did not execute.",
        )
    landed = after.board.get(dst)
    if landed is None or landed.color != moved_piece.color:
        return MoveVerificationResult(
            valid_transition=False,
            turn_changed=turn_changed,
            reason=f"Expected {moved_piece.color} piece on '{dst}', but destination does not match.",
        )
    if not turn_changed:
        return MoveVerificationResult(
            valid_transition=False,
            moved_piece=f"{moved_piece.color} {moved_piece.piece_type}",
            turn_changed=False,
            reason="Board changed, but active turn did not flip.",
        )
    return MoveVerificationResult(
        valid_transition=True,
        moved_piece=f"{moved_piece.color} {moved_piece.piece_type}",
        turn_changed=True,
        reason=f"Verified move {norm}: {moved_piece.color} {moved_piece.piece_type} moved to {dst}.",
    )
