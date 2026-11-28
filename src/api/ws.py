from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from src.game.protocol import decode_command, encode
router = APIRouter()


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    try:
        while True:
            msg = await ws.receive_text()
            
            await ws.send_text(f"Server received: {msg}")
            print(decode_command(msg))
    except WebSocketDisconnect:
        print("Connection lost.")

