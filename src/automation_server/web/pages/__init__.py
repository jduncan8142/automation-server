"""FastHTML page modules. Each exposes ``router`` (``fasthtml.core.APIRouter``); ``web/app.py``
registers every one. Routes use explicit paths and ``name=``; path params are validated in handlers
(importing fasthtml lets ``{param}`` match empty segments).
"""
