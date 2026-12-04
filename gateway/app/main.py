"""uvicorn entry point: `uvicorn gateway.app.main:app`.

The gateway lives in gasc.platform; this module only builds it from
$GASC_PLATFORM_CONFIG (default configs/platform.yaml). See PLATFORM.md.
"""

from __future__ import annotations

from gasc.platform.app import create_app

app = create_app()
