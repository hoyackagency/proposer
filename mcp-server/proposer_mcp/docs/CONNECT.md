Connect your assistant to NorthStar

Use this server address
{address}

A connected assistant can list clients and work on proposals. If you own the workspace and approve setup access, it can also change setup details. Check the workspace and permissions on the consent screen before you allow access.

ChatGPT
Open Settings and find Apps or Connectors. Enable developer mode if needed. Create an app with the server address, choose OAuth, then sign in to NorthStar and approve the connection.

claude.ai and Claude Desktop
Open Customize and choose Connectors. Add a custom connector with the server address. Sign in to NorthStar when prompted.

Claude Code
Run this command in your project, then use /mcp to sign in.

claude mcp add --transport http northstar {address}

Cursor
Add this entry to your MCP configuration in mcp.json and sign in when prompted.

{"mcpServers":{"northstar":{"url":"{address}"}}}

If you prefer a key, get one from Settings → MCP access. Use an Authorization header with Bearer followed by the key. Keep it out of shared files.

Disconnect
In NorthStar, open Settings → MCP access → Connected apps and revoke access. If you used a key instead, revoke that key under MCP access.
