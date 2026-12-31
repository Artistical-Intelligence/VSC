"""Chrome/Edge native messaging entrypoint; stdout is binary protocol only."""
from vsc_mcp.autofill import native_main
if __name__ == '__main__':
    raise SystemExit(native_main())
