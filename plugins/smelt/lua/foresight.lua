-- >>> Foresight plugin (smelt) <<<
do
  local ok, _ = pcall(function()
    smelt.mcp.register("foresight", {
      type = "local",
      description = "Foresight persistent memory system",
      command = { "mcp-remote", "{MCP_URL}" },
      timeout = 30000,
      enabled = true,
    })
  end)
end
-- <<< Foresight plugin (smelt) >>>
