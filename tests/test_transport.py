import socket
import threading
import time

from scopemcp.transport import SocketTransport, open_transport


def _server(script):
    """One-connection TCP server: for each received line, send the scripted chunks."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        f = conn.makefile("rb")
        for chunks in script:
            f.readline()
            for c in chunks:
                conn.sendall(c)
                time.sleep(0.05)
        time.sleep(0.2)
        conn.close()
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


def test_terminator_arriving_late_is_dropped():
    port = _server([[b"#14abcd", b"\n"], [b"42\n"]])
    t = SocketTransport("127.0.0.1", port, timeout=2)
    assert t.query_binary("CURVe?") == b"abcd"
    assert t.query("*OPC?") == "42"
    t.close()


def test_visa_socket_resource_uses_socket_transport():
    port = _server([[b"TEKTRONIX,MSO58,1,2\n"]])
    t = open_transport(f"TCPIP0::127.0.0.1::{port}::SOCKET", timeout=2)
    assert isinstance(t, SocketTransport)
    assert t.query("*IDN?").startswith("TEKTRONIX")
    assert t.timeout == 2
    t.close()
