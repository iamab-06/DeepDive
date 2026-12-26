import json
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect, status

from app.browser.extension_bridge import (
    ExtensionBridge,
    is_allowed_extension_origin,
    is_loopback_host,
    load_or_create_pairing_token,
)
from app.config import get_settings

router = APIRouter(tags=["extension"])

_default_bridge: ExtensionBridge | None = None


def get_default_bridge() -> ExtensionBridge:
    global _default_bridge
    if _default_bridge is None:
        cfg = get_settings()
        token = load_or_create_pairing_token(configured_token=cfg.extension_pairing_token)
        _default_bridge = ExtensionBridge(pairing_token=token)
    return _default_bridge


def _get_bridge(obj: object) -> ExtensionBridge:
    app = getattr(obj, "app", None)
    if app is not None and hasattr(app.state, "extension_bridge"):
        return app.state.extension_bridge  # type: ignore[no-any-return]
    return get_default_bridge()


@router.get("/api/extension/status")
async def extension_status(request: Request) -> dict:
    bridge = _get_bridge(request)
    return bridge.status_snapshot


@router.post("/api/extension/pair")
async def pair_extension(request: Request) -> dict:
    """Issue the local pairing token ONLY to loopback browser-extension origins."""
    client_host = request.client.host if request.client else None
    if not is_loopback_host(client_host):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Extension pairing is restricted to loopback connections.",
        )
    origin = request.headers.get("origin")
    if not is_allowed_extension_origin(origin, allow_empty=False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Extension pairing requires a browser-extension Origin header.",
        )
    bridge = _get_bridge(request)
    return {"pairing_token": bridge.pairing_token}


@router.websocket("/ws/extension")
async def extension_bridge_ws(websocket: WebSocket) -> None:
    client_host = websocket.client.host if websocket.client else None
    if not is_loopback_host(client_host):
        await websocket.close(code=4403, reason="Loopback connections only")
        return

    origin = websocket.headers.get("origin")
    if not is_allowed_extension_origin(origin, allow_empty=False):
        await websocket.close(code=4403, reason="Invalid extension origin")
        return

    bridge = _get_bridge(websocket)
    token = websocket.query_params.get("token")
    if not bridge.verify_token(token):
        await websocket.close(code=4401, reason="Invalid pairing token")
        return

    await websocket.accept()
    await bridge.attach(websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                await bridge.handle_message(payload)
    except WebSocketDisconnect:
        pass
    finally:
        await bridge.detach(websocket)
