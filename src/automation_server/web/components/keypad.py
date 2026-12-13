"""On-screen keypads: the PIN sheet (main panel → advanced page) and the pairing keypad (``/pair``).
Both are a 3×4 grid (``1-9``, ``⌫ 0 ✓``) of round keys ≥ 76 px, never a focused ``<input>`` (the OS
keyboard must not pop up on a wall panel). ``static/js/keypad.js`` drives them:

- :func:`PinSheet` (``[data-pin-sheet]``, hidden until the gear is tapped): dots that never echo
  digits, auto-submit at ``data-length``, ``fetch`` POST of the form field ``pin`` to ``data-url``
  (``HX-Request`` header; the handler reads ``await req.form()``), shake + ``aria-live`` "Incorrect PIN"
  on failure, a countdown while locked, closes after 30 s idle. ``data-skip-url`` (a signed-in user
  with ``panel.advanced``) makes the gear go straight to the advanced page instead.
- :func:`PairKeypad` (``[data-pair-keypad]``): a native ``<form method="post" action="/pair">`` with a
  hidden ``code`` field the keys fill; it submits itself at ``data-length`` digits. ``retry_after``
  renders a locked keypad with a friendly countdown (``data-retry-after``).
"""

from __future__ import annotations

from typing import Any, Final

from fasthtml.common import H1, H2, Button, Div, Form, Input, P, Span

from automation_server.web.components.icons import Icon

__all__ = ["KEYS", "Keypad", "PairKeypad", "PinSheet", "format_wait"]

KEYS: Final[tuple[str, ...]] = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "del", "0", "ok")


def format_wait(seconds: float) -> str:
    """``42`` → ``0:42``; ``75`` → ``1:15`` (lockout countdowns)."""
    total = max(0, int(seconds + 0.999))
    return f"{total // 60}:{total % 60:02d}"


def Keypad(*, label: str, submit_label: str = "Submit") -> Any:
    """The 3×4 key grid (``button.key[data-key]``)."""
    keys = []
    for key in KEYS:
        if key == "del":
            keys.append(
                Button(
                    Icon("delete"),
                    type="button",
                    cls="key key-fn",
                    data_key="del",
                    aria_label="Delete last digit",
                )
            )
        elif key == "ok":
            keys.append(
                Button(
                    Icon("check"),
                    type="button",
                    cls="key key-ok",
                    data_key="ok",
                    aria_label=submit_label,
                    aria_disabled="true",
                )
            )
        else:
            keys.append(Button(key, type="button", cls="key", data_key=key))
    return Div(*keys, cls="keypad", role="group", aria_label=label)


def _dots(length: int, cls: str) -> Any:
    return Div(*(Span(cls="pin-dot") for _ in range(length)), cls=cls, data_pin_dots=True, aria_hidden="true")


def PinSheet(
    *,
    length: int = 6,
    panel_slug: str,
    panel_name: str = "",
    skip_url: str | None = None,
) -> Any:
    """The PIN sheet overlay (hidden until opened; see the module docstring)."""
    where = f" for {panel_name}" if panel_name else ""
    return Div(
        Div(
            Div(
                Span(Icon("lock"), cls="pin-lock", aria_hidden="true"),
                H2("Enter PIN", cls="pin-title", id="pin-title"),
                P(f"Unlock advanced controls{where}", cls="pin-sub"),
                _dots(length, "pin-dots"),
                P(cls="pin-msg", data_pin_msg=True, aria_live="assertive"),
                Span(cls="sr-only", data_pin_count=True, aria_live="polite"),
                cls="pin-intro",
            ),
            Keypad(label="PIN keypad", submit_label="Submit PIN"),
            Button("Cancel", type="button", cls="pin-cancel", data_pin_cancel=True),
            cls="pin-inner",
        ),
        cls="pin-sheet sheet-backdrop surface-kiosk kiosk-hardened",
        id="pin-sheet",
        role="dialog",
        aria_modal="true",
        aria_labelledby="pin-title",
        tabindex="-1",
        hidden=True,
        data_pin_sheet=True,
        data_url=f"/panel/{panel_slug}/pin",
        data_length=str(length),
        data_skip_url=skip_url,
    )


def PairKeypad(
    *,
    length: int = 6,
    error: str | None = None,
    retry_after: float | None = None,
) -> Any:
    """The ``/pair`` keypad (see the module docstring)."""
    locked = bool(retry_after and retry_after > 0)
    lines: list[Any] = []
    if error:
        lines.append(Span(Icon("alert-triangle"), Span(error), cls="pair-msg-line"))
    if locked:
        lines.append(
            Span(
                Icon("timer"),
                Span(
                    "Too many tries. Try again in ",
                    Span(format_wait(retry_after or 0), cls="tnum", data_pair_wait=True),
                ),
                cls="pair-msg-line is-wait",
                data_pair_wait_line=True,
            )
        )
    return Div(
        Div(
            Span(Icon("link"), cls="pair-icon", aria_hidden="true"),
            H1("Pair this panel", cls="pair-title", id="pair-title"),
            P(  # the menu path breaks only between its two chunks, never around every arrow
                f"Type the {length}-digit code shown in ",
                Span("Admin → Panels →", cls="pair-path"),
                " ",  # the path may wrap here, never around its other arrows
                Span("(this panel) → “Pair a kiosk”", cls="pair-path"),
                ".",
                cls="pair-sub",
            ),
            Div(
                *(Span(cls="pair-digit", data_pair_digit=str(i)) for i in range(length)),
                cls="pair-code",
                aria_hidden="true",
            ),
            Div(*lines, cls="pair-msg", data_pair_msg=True, role="alert"),
            Span(cls="sr-only", data_pair_count=True, aria_live="polite"),
            cls="pair-intro",
        ),
        Form(
            Input(type="hidden", name="code", value="", data_pair_code=True),
            Keypad(label="Pairing code keypad", submit_label="Pair"),
            method="post",
            action="/pair",
            cls="pair-form",
            data_pair_form=True,
        ),
        cls="pair" + (" is-locked" if locked else ""),
        aria_labelledby="pair-title",
        data_pair_keypad=True,
        data_kiosk_guard=True,
        data_length=str(length),
        data_retry_after=str(int(retry_after + 0.999)) if locked and retry_after else None,
    )
