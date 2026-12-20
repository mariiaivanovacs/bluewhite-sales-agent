"""Запуск MCP-сервера по stdio с ролью менеджера (для Claude Desktop). См. docs/mcp.md."""

from mcp_server.server import Principal, build_server

if __name__ == "__main__":
    build_server(Principal(role="manager")).run("stdio")
