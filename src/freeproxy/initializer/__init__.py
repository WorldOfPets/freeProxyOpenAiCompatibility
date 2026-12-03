"""FreeProxy Smart Setup - interactive install/repair wizard.

The package is a coordinator, not a second implementation. Every real action
(environment preparation, provider authorization, AI-client configuration,
gateway start, end-to-end verification) is delegated to the existing CLIs:

* :mod:`freeproxy.up` - ``.env`` creation, keys, doctor, gateway start;
* :mod:`freeproxy.auth` - browser-assisted provider login;
* :mod:`freeproxy.setup` - AI-client configuration (Codex keeps ``responses``);
* :mod:`freeproxy.check` - health/readyz/models/chat smoke test;
* :mod:`freeproxy.doctor` - deep read-only diagnostics.

Sub-modules are split by responsibility so the wizard stays readable:
``ui`` (console), ``checks`` (preflight), ``envfile`` (config), ``providers``,
``clients``, ``launch``, ``verify``, ``recovery`` and ``wizard`` (the flow).
"""

from __future__ import annotations

__all__: list[str] = []
