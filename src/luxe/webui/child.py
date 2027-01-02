"""The luxe process behind a page of the gated port: `python -P -m luxe.webui.child chat --guest ...`.

It is `python -m luxe.cli` with one addition: when the PERSON quits (`/quit`, ctrl+d, ctrl+q), it tells the
server so, before anything is torn down. The server cannot see that by itself. However the app ends, textual's
driver sends the same "exit" packet and the process exits with 0: after a quit, after the server's own "quit"
request, after a SIGTERM, and after a crash inside the app.

All three ways to quit go through `ChatApp.action_quit_app`, and nothing else does, so that is what is wrapped.
The packet goes out on the pipe the server reads; what a model or a tool prints is framed as screen data and
cannot pass for it.
"""

from __future__ import annotations

import json
import sys

USER_QUIT = json.dumps({"type": "luxe_user_quit"}).encode()     # as the driver's `write_meta` spells it


def install() -> None:
    from luxe.chat.tui import ChatApp

    quit_app = ChatApp.action_quit_app

    def action_quit_app(self) -> None:
        try:
            self._driver.write_meta(json.loads(USER_QUIT))
        except Exception as e:      # not under the web driver, or the server is gone: quit all the same
            print(f"luxe webui: could not report the quit: {type(e).__name__}", file=sys.stderr)
        quit_app(self)

    ChatApp.action_quit_app = action_quit_app


def main() -> None:
    from luxe.cli import main as cli

    try:
        install()
    except (ImportError, AttributeError) as e:      # the chat still works; only its quit ends no login
        print(f"luxe webui: a quit will not end the login: {e}", file=sys.stderr)
    cli()


if __name__ == "__main__":
    main()
