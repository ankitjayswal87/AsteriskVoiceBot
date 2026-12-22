class WebSocketManager:

    def __init__(self):
        self.connections = {}

    def register(self, call_sid, websocket):
        self.connections[call_sid] = websocket

    def unregister(self, call_sid):
        self.connections.pop(call_sid, None)

    def get(self, call_sid):
        return self.connections.get(call_sid)

    async def send(self, call_sid, message):
        websocket = self.get(call_sid)

        if websocket:
            await websocket.send(message)
            return True

        return False


ws_manager = WebSocketManager()