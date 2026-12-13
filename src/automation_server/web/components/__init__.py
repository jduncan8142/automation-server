"""Reusable FastHTML components. Components never emit ``style=`` attributes (CSP ``style-src 'self'``)
and never inline ``<script>`` bodies; panel models go into ``<script type="application/json">`` blocks.
"""
