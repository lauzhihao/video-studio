#!/usr/bin/env python3
import socket
import threading
import sys

def handle(src, dst):
    def fwd(a, b):
        try:
            while True:
                data = a.recv(8192)
                if not data:
                    break
                b.sendall(data)
        except Exception:
            pass
        finally:
            try:
                a.close()
            except Exception:
                pass
            try:
                b.close()
            except Exception:
                pass

    t1 = threading.Thread(target=fwd, args=(src, dst), daemon=True)
    t2 = threading.Thread(target=fwd, args=(dst, src), daemon=True)
    t1.start()
    t2.start()

def main():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(('127.0.0.1', 56920))
    server.listen(32)
    sys.stderr.write("[+] SOCKS relay listening on 127.0.0.1:56920 -> 127.0.0.1:10808\n")
    sys.stderr.flush()

    while True:
        try:
            src, _ = server.accept()
            dst = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            dst.connect(('127.0.0.1', 10808))
            handle(src, dst)
        except Exception as e:
            pass

if __name__ == '__main__':
    main()
