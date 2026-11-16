"""Local FTP (2121) + FTPS (2990) servers for the tests. Needs: pip install pyftpdlib pyopenssl
and ftps.pem (key + self-signed cert):  openssl req -x509 -newkey rsa:2048 -nodes -keyout k -out c
-subj /CN=localtest && cat k c > ftps.pem"""
import os
import threading

from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler, TLS_FTPHandler
from pyftpdlib.servers import ThreadedFTPServer

ROOT = os.path.abspath('ftproot')


def make(port, tls):
    os.makedirs(ROOT, exist_ok=True)
    auth = DummyAuthorizer()
    auth.add_user('mdtest', 'mdpass123', ROOT, perm='elradfmwMT')
    handler = type('H', (TLS_FTPHandler if tls else FTPHandler,), {})
    handler.authorizer = auth
    handler.passive_ports = range(30000, 30200)
    if tls:
        handler.certfile = os.path.abspath('ftps.pem')
        handler.tls_control_required = handler.tls_data_required = True
    server = ThreadedFTPServer(('127.0.0.1', port), handler)
    server.max_cons = 64
    return server


if __name__ == '__main__':
    for port, tls in ((2121, False), (2990, True)):
        threading.Thread(target=make(port, tls).serve_forever, daemon=True).start()
    print('FTP on 2121, FTPS on 2990 - Ctrl+C to stop')
    threading.Event().wait()
