"""Run the demo CRM: `python -m apps.demo_crm` (port: DEMO_CRM_PORT, default 8100)."""

import os

import uvicorn

from apps.demo_crm import Settings, create_app


def main() -> None:
    """Serve the demo CRM on localhost."""
    port = int(os.environ.get("DEMO_CRM_PORT", "8100"))
    uvicorn.run(create_app(Settings.from_env()), host="127.0.0.1", port=port)


if __name__ == "__main__":  # pragma: no cover
    main()
