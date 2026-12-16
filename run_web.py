"""Start the banking web UI:  python run_web.py  ->  http://127.0.0.1:8080
(The MCP server must be running too:  python mcp_server/server.py)"""
import uvicorn

if __name__ == "__main__":
    uvicorn.run("web.app:app", host="127.0.0.1", port=8080)
