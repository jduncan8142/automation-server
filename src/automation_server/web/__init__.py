"""The FastHTML layer (HTML pages and components), mounted at ``/`` last by ``create_app``.

Named ``web`` (not ``ui``) to avoid confusion with design tokens. Page modules live in
``web/pages/`` and each exposes a module-level ``router`` (``fasthtml.core.APIRouter``) whose routes all
have explicit paths and ``name=``.
"""
