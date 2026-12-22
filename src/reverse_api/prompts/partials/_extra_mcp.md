
**MCP server:** also write a Model Context Protocol server beside the client, `{scripts_dir}/mcp_server{extension}`, that exposes the client to AI agents over stdio:
- One tool per operation of the client, each with a short description and a JSON schema for its inputs. Keep results small: return the fields that matter and cap long lists
- It imports the client instead of copying its code, and loads credentials from the same `.env`. Never put a credential in the server's code, a tool description, or the client config the README shows
- Tools only read by default. An operation that changes something on the user's account (create, update, delete, send, pay) is exposed only when the environment sets an opt-in variable with this API's prefix, such as `ACME_MCP_ALLOW_WRITES=1`, and its description says what it changes
- Use the official MCP SDK of the language (Python: the `mcp` package and its `FastMCP`; JavaScript and TypeScript: `@modelcontextprotocol/sdk`), listed in the dependency file
- Test it: start it and send `initialize`, then `tools/list` and one read-only `tools/call` over stdio, and check each answer
- Add a section to `{scripts_dir}/README.md` showing how to register it, with the absolute path of the server and of the interpreter that runs it, for example `claude mcp add <name> -- <command>`
