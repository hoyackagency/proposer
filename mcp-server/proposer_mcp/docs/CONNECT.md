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

Workspace owners can create a key in Settings → Proposals → MCP access. Use an Authorization header with Bearer followed by the key. Keep it out of shared files.

Disconnect
In NorthStar, open Settings → Proposals. Members and viewers can open Connected apps directly. Owners can find Connected apps under MCP access. Choose Disconnect beside the app, then confirm with Disconnect app. Owners can also revoke a key under MCP access.
