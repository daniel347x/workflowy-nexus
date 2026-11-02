"""Loop-local Windows AcceptEx reset recovery (CPython gh-93821).

The low-level accept sequence mirrors CPython's IocpProactor.accept (PSF license).
"""

import asyncio
import logging
import struct


# @beacon[
#   id=windows_accept@install,
#   role=install_accept_retry: loop-local Windows accept reset recovery,
#   slice_labels=nexus--daemon,
#   kind=ast,
#   comment=Installs accept on one running Proactor instance; closes and retries only WinError 64 peers while preserving the listener and cancellation; unfamiliar internals warn and remain unpatched.,
# ]
def install_accept_retry(loop) -> None:
    """Keep a reset peer from closing this loop's listener; unknown loops warn."""
    try:
        from asyncio import windows_events

        proactor = loop._proactor
        if not isinstance(proactor, windows_events.IocpProactor):
            raise TypeError("not an IOCP proactor")
        if not all(callable(getattr(proactor, name, None)) for name in (
            "accept", "_register_with_iocp", "_get_accept_socket", "_register",
        )):
            raise TypeError("unfamiliar IOCP accept interface")
        # Check the private dependencies before changing the instance, not at
        # its first connection. No Python-version gate: compatible loops work.
        overlapped = windows_events._overlapped
        if not callable(overlapped.Overlapped) or not callable(overlapped.Overlapped.AcceptEx):
            raise TypeError("unfamiliar overlapped accept interface")
        overlapped.SO_UPDATE_ACCEPT_CONTEXT
        windows_events.NULL
        windows_events.socket.SOL_SOCKET

        async def accept_peer(listener):
            while True:
                proactor._register_with_iocp(listener)
                conn = proactor._get_accept_socket(listener.family)
                try:
                    ov = overlapped.Overlapped(windows_events.NULL)
                    ov.AcceptEx(listener.fileno(), conn.fileno())

                    def finish_accept(trans, key, completed):
                        completed.getresult()
                        conn.setsockopt(
                            windows_events.socket.SOL_SOCKET,
                            overlapped.SO_UPDATE_ACCEPT_CONTEXT,
                            struct.pack("@P", listener.fileno()),
                        )
                        conn.settimeout(listener.gettimeout())
                        return conn, conn.getpeername()

                    return await proactor._register(ov, listener, finish_accept)
                except OSError as exc:
                    conn.close()
                    if getattr(exc, "winerror", None) != 64 or listener.fileno() == -1 or loop.is_closed():
                        raise
                    # Discard only this peer; the same caller awaits the next
                    # AcceptEx on the still-open listener, after a loop yield.
                    await asyncio.sleep(0)
                except BaseException:
                    conn.close()
                    raise

        # One owned loop instance only; no global class or runtime-file edits.
        proactor.accept = lambda listener: asyncio.ensure_future(accept_peer(listener), loop=loop)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Windows accept retry unavailable; continuing without patch (%s).",
            type(exc).__name__,
        )
