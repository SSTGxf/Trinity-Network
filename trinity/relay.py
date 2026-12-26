"""Fixed destination TCP relay; no TLS termination, routing API, or arbitrary proxy."""
import socket
import socketserver
import threading
from .common import TrinityError

def make_relay(config):
    upstream=(config["upstream"],int(config.get("upstream_port",8766)))
    bind=(config["bind"],int(config.get("port",8766)))
    limit=threading.BoundedSemaphore(16)
    class Relay(socketserver.ThreadingTCPServer):
        allow_reuse_address=True
        daemon_threads=True
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            if not limit.acquire(blocking=False): return
            try:
                with socket.create_connection(upstream,timeout=10) as target:
                    self.request.settimeout(30); target.settimeout(30)
                    def copy(src,dst):
                        try:
                            while True:
                                data=src.recv(65536)
                                if not data: break
                                dst.sendall(data)
                        except OSError: pass
                        finally:
                            try: dst.shutdown(socket.SHUT_WR)
                            except OSError: pass
                    thread=threading.Thread(target=copy,args=(self.request,target),daemon=True)
                    thread.start(); copy(target,self.request); thread.join(timeout=2)
            except OSError: pass
            finally: limit.release()
    return Relay(bind,Handler)

def serve(config):
    with make_relay(config) as server:
        print(f"Trinity gateway {server.server_address} -> {config['upstream']}:{config.get('upstream_port',8766)} (end-to-end TLS)",flush=True)
        try: server.serve_forever()
        except KeyboardInterrupt: pass
