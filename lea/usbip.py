# Serveur USB/IP local : sert a Windows deux appareils USB virtuels (pilote usbip-win2, signe Microsoft).
#  1-1 : la puce Bluetooth virtuelle (Windows y branche son Bluetooth normal) ;
#  1-2 : le casque « Buds3 Pro » (Windows y branche son pilote audio normal) ;
#  1-3 et suivants : souris/claviers Bluetooth LE relayes par notre pile (HID USB).
import asyncio, collections, heapq, logging, struct, subprocess, threading, time

log = logging.getLogger("lea.usbip")
USBIP = r"C:\Program Files\USBip\usbip.exe"
EPIPE, ECONNRESET = -32, -104


def chaine(s):
    b = s.encode("utf-16-le"); return bytes([2 + len(b), 3]) + b


class Appareil:
    busid = b"1-1"
    vid = pid = 0
    classe = (0, 0, 0)
    interfaces = []                                   # [(classe, sous-classe, protocole)]
    vitesse = 2                                       # pleine vitesse
    bcd = 0x0100
    DEV = CONF = b""; CHAINES = {}

    def info(self):
        c = self.classe
        return (b"/lea/" + self.busid).ljust(256, b"\0") + self.busid.ljust(32, b"\0") + \
            struct.pack(">III", 1, int(self.busid[-1:]), self.vitesse) + struct.pack(">HHH", self.vid, self.pid, self.bcd) + \
            bytes([c[0], c[1], c[2], 1, 1, len(self.interfaces)])

    def info_liste(self):
        return self.info() + b"".join(bytes([a, b, c, 0]) for a, b, c in self.interfaces)

    # --- session
    def ouvrir(self, w):
        self.w = w
    def fermer(self): self.w = None

    def ret(self, seq, sens, ep, statut, data=b"", longueur=None, npaq=0, iso=b""):
        if not self.w: return
        lg = len(data) if longueur is None else longueur
        self.w.write(struct.pack(">IIIII", 3, seq, 0, sens, ep) + struct.pack(">iiiii", statut, lg, 0, npaq, 0) + bytes(8) + data + iso)

    def controle_standard(self, seq, sens, setup, data):
        """Requetes USB standard. Renvoie True si traitee."""
        rt, req, val, idx, lg = struct.unpack("<BBHHH", setup)
        rep = None
        if rt == 0x80 and req == 6:
            t, i = val >> 8, val & 0xFF
            rep = self.DEV if t == 1 else self.CONF if t == 2 else self.CHAINES.get(i) if t == 3 else None
            if rep is None: self.ret(seq, sens, 0, EPIPE); return True
        elif rt in (0x80, 0x81, 0x82) and req == 0: rep = b"\0\0"
        elif rt == 0x81 and req == 10: rep = b"\0"
        elif rt == 0x80 and req == 8: rep = b"\x01"
        elif rt in (0x00, 0x02) and req in (1, 3, 9): rep = b""
        elif rt == 0x01 and req == 11:
            self.interface(idx, val); rep = b""
        else:
            return False
        rep = rep[:lg] if sens == 1 else b""
        self.ret(seq, sens, 0, 0, rep, longueur=len(rep) if sens == 1 else len(data))
        return True

    def interface(self, idx, val): pass
    def urb(self, seq, sens, ep, setup, data, npaq, desc): self.ret(seq, sens, ep, EPIPE)
    def annuler(self, seq): return False


class Serveur:
    def __init__(self, appareils, port=3240):
        self.app = {a.busid: a for a in appareils}; self.port = port; self.actifs = {}
        self.voulus = set()             # seuls ces appareils peuvent etre branches (usbip-win2 retente seul les anciens)

    async def demarrer(self):
        self.srv = await asyncio.start_server(self._accueil, "127.0.0.1", self.port)

    def brancher(self, busid):
        """Demande a usbip-win2 de brancher l'appareil (asynchrone, sans fenetre)."""
        self.voulus.add(busid)
        subprocess.Popen([USBIP, "attach", "-r", "127.0.0.1", "-b", busid.decode(), "--once"],
                         creationflags=0x08000000, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def debrancher(self, busid):
        self.voulus.discard(busid)
        w = self.actifs.pop(busid, None)
        if w: w.close()
        a = self.app[busid]; a.fermer()

    async def _accueil(self, r, w):
        try:
            v, code, st = struct.unpack(">HHI", await r.readexactly(8))
            if code == 0x8005:
                w.write(struct.pack(">HHII", 0x0111, 5, 0, len(self.app)) + b"".join(a.info_liste() for a in self.app.values()))
                await w.drain(); w.close(); return
            if code != 0x8003: w.close(); return
            busid = (await r.readexactly(32)).rstrip(b"\0")
            a = self.app.get(busid)
            if not a or busid in self.actifs or busid not in self.voulus:
                w.write(struct.pack(">HHI", 0x0111, 3, 1)); await w.drain(); w.close(); return
            w.write(struct.pack(">HHI", 0x0111, 3, 0) + a.info()); await w.drain()
            self.actifs[busid] = w; a.ouvrir(w)
            log.info("Windows a branche %s", busid.decode())
            await self._session(a, r, w)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception:
            log.exception("session USB/IP")
        finally:
            for b, x in list(self.actifs.items()):
                if x is w: self.actifs.pop(b); self.app[b].fermer(); log.info("%s debranche", b.decode())

    async def _session(self, a, r, w):
        while True:
            t = await r.readexactly(48)
            cmd, seq, devid, sens, ep = struct.unpack(">IIIII", t[:20])
            if cmd == 1:
                flags, lg, debut, npaq, inter = struct.unpack(">Iiiii", t[20:40])
                data = await r.readexactly(lg) if sens == 0 and lg > 0 else b""
                desc = await r.readexactly(16 * npaq) if npaq > 0 else b""
                a.lg = lg
                if ep == 0 and a.controle_standard(seq, sens, t[40:48], data): pass
                else: a.urb(seq, sens, ep, t[40:48], data, npaq if npaq > 0 else 0, desc)
            elif cmd == 2:
                cible = struct.unpack(">I", t[20:24])[0]
                ok = a.annuler(cible)
                w.write(struct.pack(">IIIII", 4, seq, 0, sens, ep) + struct.pack(">i", ECONNRESET if ok else 0) + bytes(24))
            await w.drain()


# ====================================================================== puce Bluetooth virtuelle
class PuceUSBIP(Appareil):
    # Memes identifiants que la vraie puce : Windows y pose son pilote Intel habituel (comme en natif).
    busid = b"1-1"; vid, pid, bcd = 0x8087, 0x0032, 0x0000; classe = (0xE0, 1, 1); interfaces = [(0xE0, 1, 1), (0xE0, 1, 1)]
    DEV = struct.pack("<BBHBBBBHHHBBBB", 18, 1, 0x0200, 0xE0, 0x01, 0x01, 64, 0x8087, 0x0032, 0x0000, 1, 2, 3, 1)
    CHAINES = {0: bytes([4, 3, 0x09, 0x04]), 1: chaine("LE Audio maison"), 2: chaine("Bluetooth (LE Audio maison)"), 3: chaine("0001")}

    def __init__(self, mux):
        d = bytes([9, 4, 0, 0, 3, 0xE0, 1, 1, 0])
        d += bytes([7, 5, 0x81, 0x03]) + struct.pack("<H", 16) + bytes([1])
        d += bytes([7, 5, 0x82, 0x02]) + struct.pack("<H", 64) + bytes([0])
        d += bytes([7, 5, 0x02, 0x02]) + struct.pack("<H", 64) + bytes([0])
        for alt, t in enumerate([0, 9, 17, 25, 33, 49]):
            d += bytes([9, 4, 1, alt, 2, 0xE0, 1, 1, 0])
            d += bytes([7, 5, 0x83, 0x01]) + struct.pack("<H", t) + bytes([1])
            d += bytes([7, 5, 0x03, 0x01]) + struct.pack("<H", t) + bytes([1])
        self.CONF = bytes([9, 2]) + struct.pack("<H", 9 + len(d)) + bytes([2, 1, 0, 0xC0, 50]) + d   # pas de reveil a distance
        self.mux = mux; self.w = None
        mux.windows.livrer = self.de_la_puce
        self.donnees = {0x81: collections.deque(), 0x82: collections.deque()}
        self.urbs = {0x81: collections.deque(), 0x82: collections.deque()}
        self.acl_out = bytearray()

    def ouvrir(self, w):
        self.w = w
        for q in self.donnees.values(): q.clear()
        for q in self.urbs.values(): q.clear()
        self.acl_out.clear()
    def fermer(self):
        self.w = None
        for q in self.urbs.values(): q.clear()

    def de_la_puce(self, pkt):
        if not self.w: return
        t, corps = pkt[0], bytes(pkt[1:])
        ep = 0x81 if t == 4 else 0x82 if t == 2 else None
        if ep: self.donnees[ep].append(corps); self.pomper(ep)

    def pomper(self, ep):
        f, u = self.donnees[ep], self.urbs[ep]
        while f and u:
            seq, taille = u.popleft(); d = f.popleft()
            if len(d) > taille: f.appendleft(d[taille:]); d = d[:taille]
            self.ret(seq, 1, ep & 0x7F, 0, d)

    def urb(self, seq, sens, ep, setup, data, npaq, desc):
        if ep == 0:
            rt = setup[0]
            if rt == 0x20:                                    # commande HCI
                self.mux.depuis_hote(self.mux.windows, b"\x01" + data)
                return self.ret(seq, 0, 0, 0, longueur=len(data))
            return self.ret(seq, sens, 0, EPIPE)
        epa = ep | (0x80 if sens else 0)
        if epa in (0x81, 0x82):
            self.urbs[epa].append((seq, self.lg)); self.pomper(epa); return
        if epa == 0x02:
            self.acl_out += data
            while len(self.acl_out) >= 4:
                n = 4 + struct.unpack_from("<H", self.acl_out, 2)[0]
                if len(self.acl_out) < n: break
                self.mux.depuis_hote(self.mux.windows, b"\x02" + bytes(self.acl_out[:n])); del self.acl_out[:n]
            return self.ret(seq, 0, 2, 0, longueur=len(data))
        if npaq:                                              # SCO : pas encore relaye, paquets vides au rythme reel
            paqs = [struct.unpack(">IIII", desc[i*16:(i+1)*16]) for i in range(npaq)]
            l = [(o, n, 0 if sens else n) for o, n, _, _ in paqs]
            asyncio.get_running_loop().call_later(npaq / 1000, lambda: self.ret(
                seq, sens, ep, 0, b"", longueur=sum(x[2] for x in l), npaq=npaq,
                iso=b"".join(struct.pack(">IIIi", o, n, a, 0) for o, n, a in l)))
            return
        self.ret(seq, sens, ep, EPIPE)

    def annuler(self, seq):
        for q in self.urbs.values():
            for u in list(q):
                if u[0] == seq: q.remove(u); return True
        return False


# ====================================================================== casque audio virtuel
class Horloge(threading.Thread):
    """Rend les lots isochrones au rythme reel (sommeil haute resolution), hors de la boucle asyncio."""
    def __init__(self, loop):
        super().__init__(daemon=True); self.loop = loop; self.tas = []; self.n = 0
        self.cv = threading.Condition()
    def plus_tard(self, quand, f):
        with self.cv:
            self.n += 1; heapq.heappush(self.tas, (quand, self.n, f)); self.cv.notify()
    def vider(self):
        with self.cv: self.tas.clear()
    def run(self):
        while True:
            with self.cv:
                while not self.tas: self.cv.wait()
                quand, _, f = self.tas[0]
                r = quand - time.perf_counter()
                if r > 0.002:
                    self.cv.wait(r - 0.0015); continue
                heapq.heappop(self.tas)
            r = quand - time.perf_counter()
            if r > 0: time.sleep(r)
            self.loop.call_soon_threadsafe(f)


class CasqueUSBIP(Appareil):
    """Casque USB Audio 1.0 : sortie 48 kHz stereo 16 bits, micro 32 kHz mono 16 bits."""
    busid = b"1-2"; vid, pid = 0x1209, 0xB0D5; interfaces = [(1, 1, 0), (1, 2, 0), (1, 2, 0)]
    FREQ_SON, FREQ_MIC = 48000, 32000
    OCT_SON, OCT_MIC = 192, 64                             # octets par milliseconde

    def __init__(self, nom, sur_son, lire_micro, sur_etat):
        self.DEV = struct.pack("<BBHBBBBHHHBBBB", 18, 1, 0x0200, 0, 0, 0, 64, self.vid, self.pid, 0x0100, 1, 2, 3, 1)
        self.CHAINES = {0: bytes([4, 3, 0x09, 0x04]), 1: chaine("Samsung"), 2: chaine(nom), 3: chaine("0002")}
        ac = b""
        ac += bytes([12, 0x24, 2, 1]) + struct.pack("<H", 0x0101) + bytes([0, 2]) + struct.pack("<H", 3) + bytes([0, 0])
        ac += bytes([9, 0x24, 3, 3]) + struct.pack("<H", 0x0302) + bytes([0, 1, 0])        # casque : "Casque (Buds3 Pro)"
        ac += bytes([12, 0x24, 2, 4]) + struct.pack("<H", 0x0201) + bytes([0, 1]) + struct.pack("<H", 0) + bytes([0, 0])   # "Microphone (Buds3 Pro)"
        ac += bytes([9, 0x24, 3, 5]) + struct.pack("<H", 0x0101) + bytes([0, 4, 0])
        tete = bytes([10, 0x24, 1]) + struct.pack("<HH", 0x0100, 10 + len(ac)) + bytes([2, 1, 2])
        d = bytes([9, 4, 0, 0, 0, 1, 1, 0, 0]) + tete + ac
        def flux(itf, lien, canaux, freq, ep, attr, taille):
            return (bytes([9, 4, itf, 0, 0, 1, 2, 0, 0]) + bytes([9, 4, itf, 1, 1, 1, 2, 0, 0]) +
                    bytes([7, 0x24, 1, lien, 1]) + struct.pack("<H", 1) +
                    bytes([11, 0x24, 2, 1, canaux, 2, 16, 1]) + freq.to_bytes(3, "little") +
                    bytes([9, 5, ep, attr]) + struct.pack("<H", taille) + bytes([1, 0, 0]) + bytes([7, 0x25, 1, 0, 0, 0, 0]))
        d += flux(1, 1, 2, self.FREQ_SON, 0x01, 0x09, self.OCT_SON) + flux(2, 5, 1, self.FREQ_MIC, 0x82, 0x05, self.OCT_MIC)
        self.CONF = bytes([9, 2]) + struct.pack("<H", 9 + len(d)) + bytes([3, 1, 0, 0x80, 50]) + d
        self.sur_son, self.lire_micro, self.sur_etat = sur_son, lire_micro, sur_etat
        self.w = None; self.ouverts = {1: False, 2: False}; self.fin = {}; self.annules = set()
        self.horloge = None

    def ouvrir(self, w):
        self.w = w; self.ouverts = {1: False, 2: False}; self.fin = {}
        self.annules.clear()                               # les numeros d'envoi repartent de zero a chaque branchement :
        if not self.horloge:                               # garder les anciens annules ferait ignorer les nouveaux (son fige)
            self.horloge = Horloge(asyncio.get_running_loop()); self.horloge.start()
    def fermer(self):
        self.w = None; self.annules.clear()
        if self.horloge: self.horloge.vider()
        if any(self.ouverts.values()): self.ouverts = {1: False, 2: False}; self.sur_etat(False, False)

    def interface(self, idx, val):
        if idx in (1, 2):
            self.ouverts[idx] = bool(val); self.fin.pop(idx, None)
            self.sur_etat(self.ouverts[1], self.ouverts[2])

    def urb(self, seq, sens, ep, setup, data, npaq, desc):
        if ep == 0:
            rt, req = setup[0], setup[1]
            if rt == 0x22 and req == 1: return self.ret(seq, 0, 0, 0, longueur=len(data))      # SET_CUR frequence
            if rt == 0xA2 and req == 0x81:
                f = self.FREQ_SON if setup[4] == 0x01 else self.FREQ_MIC
                return self.ret(seq, 1, 0, 0, f.to_bytes(3, "little"))
            return self.ret(seq, sens, 0, EPIPE)
        if not npaq: return self.ret(seq, sens, ep, EPIPE)
        paqs = [struct.unpack(">IIII", desc[i*16:(i+1)*16]) for i in range(npaq)]
        if sens == 0:
            self.sur_son(b"".join(data[o:o + n] for o, n, _, _ in paqs))
            iso = b"".join(struct.pack(">IIIi", o, n, n, 0) for o, n, _, _ in paqs)
            def f():
                if seq in self.annules: self.annules.discard(seq); return
                self.ret(seq, 0, ep, 0, b"", npaq=npaq, iso=iso, longueur=sum(p[1] for p in paqs))
        else:
            def f():                                       # le micro est lu au moment de rendre le lot
                if seq in self.annules: self.annules.discard(seq); return
                corps, iso = bytearray(), b""
                for o, n, _, _ in paqs:
                    k = min(n, self.OCT_MIC); corps += self.lire_micro(k); iso += struct.pack(">IIIi", o, n, k, 0)
                self.ret(seq, 1, ep, 0, bytes(corps), npaq=npaq, iso=iso)
        now = time.perf_counter(); idx = 1 if sens == 0 else 2
        fin = self.fin.get(idx, now) + npaq / 1000         # horloge continue : 1 ms par paquet, sans cumuler nos retards
        if fin < now - 0.05: fin = now + npaq / 1000      # flux qui (re)demarre apres un silence
        self.fin[idx] = fin
        self.horloge.plus_tard(fin, f)

    def annuler(self, seq):
        self.annules.add(seq); return True


# ====================================================================== souris (ou clavier) Bluetooth relayee
class HidUSBIP(Appareil):
    """Peripherique HID USB qui reprend la carte de rapports d'un appareil Bluetooth LE (HID over GATT).
    Entrees : envoyer(rapport) ; sorties de Windows : sortie(id, type, donnees) ; lecture : lire(id, type) -> coroutine."""
    interfaces = [(3, 0, 0)]

    def __init__(self, busid, vid, pid, fabricant, nom, carte, sortie, lire):
        self.busid, self.vid, self.pid = busid, vid, pid
        self.carte, self.sortie, self.lire = carte, sortie, lire
        self.DEV = struct.pack("<BBHBBBBHHHBBBB", 18, 1, 0x0200, 0, 0, 0, 64, vid, pid, 0x0100, 1, 2, 3, 1)
        self.CHAINES = {0: bytes([4, 3, 0x09, 0x04]), 1: chaine(fabricant), 2: chaine(nom), 3: chaine(busid.decode())}
        self.HID = bytes([9, 0x21, 0x11, 0x01, 0, 1, 0x22]) + struct.pack("<H", len(carte))
        d = bytes([9, 4, 0, 0, 2, 3, 0, 0, 0]) + self.HID
        d += bytes([7, 5, 0x81, 0x03]) + struct.pack("<H", 64) + bytes([1])
        d += bytes([7, 5, 0x01, 0x03]) + struct.pack("<H", 64) + bytes([1])
        self.CONF = bytes([9, 2]) + struct.pack("<H", 9 + len(d)) + bytes([1, 1, 0, 0xA0, 50]) + d
        self.w = None; self.urbs = collections.deque(); self.attente = collections.deque(maxlen=64)

    def ouvrir(self, w):
        self.w = w; self.urbs.clear(); self.attente.clear()
    def fermer(self):
        self.w = None; self.urbs.clear()

    def envoyer(self, rapport):
        if not self.w: return
        self.attente.append(rapport); self.pomper()

    def pomper(self):
        while self.attente and self.urbs:
            seq, taille = self.urbs.popleft()
            self.ret(seq, 1, 1, 0, self.attente.popleft()[:taille])

    def urb(self, seq, sens, ep, setup, data, npaq, desc):
        if ep == 0:
            rt, req, val, idx, lg = struct.unpack("<BBHHH", setup)
            if rt == 0x81 and req == 6:                                   # descripteurs HID
                rep = self.carte if val >> 8 == 0x22 else self.HID if val >> 8 == 0x21 else None
                return self.ret(seq, 1, 0, 0, rep[:lg]) if rep is not None else self.ret(seq, 1, 0, EPIPE)
            if rt == 0x21 and req in (0x0A, 0x0B): return self.ret(seq, 0, 0, 0)          # SET_IDLE / SET_PROTOCOL
            if rt == 0x21 and req == 0x09:                                                 # SET_REPORT
                self.sortie(val & 0xFF, val >> 8, bytes(data[1:] if val & 0xFF and data[:1] == bytes([val & 0xFF]) else data))
                return self.ret(seq, 0, 0, 0, longueur=len(data))
            if rt == 0xA1 and req == 0x02: return self.ret(seq, 1, 0, 0, b"\0")             # GET_IDLE
            if rt == 0xA1 and req == 0x03: return self.ret(seq, 1, 0, 0, b"\x01")           # GET_PROTOCOL : rapports
            if rt == 0xA1 and req == 0x01:                                                 # GET_REPORT : lu sur l'appareil
                async def lire():
                    try:
                        v = await asyncio.wait_for(self.lire(val & 0xFF, val >> 8), 3)
                        self.ret(seq, 1, 0, 0, ((bytes([val & 0xFF]) if val & 0xFF else b"") + v)[:lg])
                    except Exception:
                        self.ret(seq, 1, 0, EPIPE)
                asyncio.get_running_loop().create_task(lire()); return
            return self.ret(seq, sens, 0, EPIPE)
        if ep == 1 and sens == 1:
            self.urbs.append((seq, self.lg)); self.pomper(); return
        if ep == 1 and sens == 0:                                                          # rapport de sortie
            if data: self.sortie(None, 2, bytes(data))                                    # id eventuel en tete
            return self.ret(seq, 0, 1, 0, longueur=len(data))
        self.ret(seq, sens, ep, EPIPE)

    def annuler(self, seq):
        for u in list(self.urbs):
            if u[0] == seq: self.urbs.remove(u); return True
        return False
