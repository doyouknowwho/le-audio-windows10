"""Reglage a l'oreille du decalage gauche/droite des Buds.

Ouvre une page locale : un son de test identique dans les deux oreilles, et un curseur qui retarde l'une
d'elles. On le bouge jusqu'a entendre le son pile au centre. Le service lit le reglage en direct.
Lancer : python outils\\decalage.py  (puis fermer la fenetre de la console quand c'est regle)."""
import http.server, os, threading, webbrowser

FICHIER = os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "LE Audio", "decalage.txt")
PORT = 5213
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "decalage.html")


def lire():
    try:
        with open(FICHIER, encoding="ascii") as f: return float(f.read().strip() or 0)
    except (OSError, ValueError): return 0.0


class Gestion(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        if self.path.startswith("/valeur"):
            corps = ("%g" % lire()).encode()
            self.send_response(200); self.send_header("Content-Type", "text/plain")
        else:
            with open(PAGE, "rb") as f: corps = f.read()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(corps))); self.end_headers(); self.wfile.write(corps)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        try: v = max(-60.0, min(60.0, float(self.rfile.read(n).decode())))
        except ValueError: self.send_response(400); self.end_headers(); return
        os.makedirs(os.path.dirname(FICHIER), exist_ok=True)
        with open(FICHIER, "w", encoding="ascii") as f: f.write("%g" % v)
        self.send_response(204); self.end_headers()


if __name__ == "__main__":
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Gestion)
    threading.Timer(0.5, lambda: webbrowser.open("http://127.0.0.1:%d/" % PORT)).start()
    print("Reglage du decalage : http://127.0.0.1:%d/  (Ctrl+C pour arreter)" % PORT)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
