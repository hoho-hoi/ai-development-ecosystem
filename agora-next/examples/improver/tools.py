def improve(ctx, module: str, dev_url: str, sessions: list[str]):
    """Look at sessions of a module and improve it. dev_url: the module's development MCP."""
    return ctx.start(f"Improve the module {module}. Its sessions to look at: {', '.join(sessions)}",
                     mcps={"target": dev_url})


tools = [improve]
