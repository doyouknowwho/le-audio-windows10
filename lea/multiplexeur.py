# Aiguilleur HCI : une seule puce Bluetooth, deux "hotes" qui s'en servent en meme temps.
#  - "windows" : la pile Bluetooth de Windows, via la fausse puce USB/IP (souris, enceintes, page Bluetooth).
#  - "interne" : notre pile Bumble, pour le LE Audio des Buds.
# Regles :
#  - une seule commande en vol a la fois ; la reponse (Command Complete/Status) va a celui qui l'a envoyee ;
#  - chaque connexion appartient a un hote ; tout ce qui porte sa poignee lui revient ;
#  - les reglages globaux (masques d'evenements) sont fusionnes ; les reglages "Windows" ne sont jamais ecrases ;
#  - la recherche (balayage) de presence des Buds est faite ici, et cede toujours la place a Windows ;
#  - une connexion LE lancee par nous passe avant l'attente de connexion de fond de Windows (annulee puis remise).
import asyncio, collections, os, struct, logging, time

log = logging.getLogger("lea.mux")

CMD, ACL, SCO, EVT, ISO = 1, 2, 3, 4, 5
OP_RESET = 0x0C03
OP_EVENT_MASK, OP_EVENT_MASK_P2, OP_LE_EVENT_MASK = 0x0C01, 0x0C63, 0x2001
# Windows (et donc nous) utilisent les commandes LE "etendues" (Bluetooth 5) : la puce refuse de melanger les deux familles.
OP_LE_SCAN_PARAMS, OP_LE_SCAN_ENABLE = 0x2041, 0x2042
SCAN_PARAMS, SCAN_ENABLE = (0x200B, 0x2041), (0x200C, 0x2042)
ARRET_SCAN = bytes([CMD]) + struct.pack("<HB", 0x2042, 6) + bytes(6)
OP_LE_CHIFFRER = 0x2019
OP_LE_CREATE, OP_LE_CREATE_CANCEL, OP_LE_EXT_CREATE = 0x200D, 0x200E, 0x2043
OP_DISCONNECT = 0x0406
OP_LE_READ_BUFFER, OP_LE_READ_BUFFER_V2 = 0x2002, 0x2060
# Reglages "Windows" que notre pile ne doit pas toucher : on lui repond "fait" sans rien envoyer.
FAUX_POUR_INTERNE = {0x0C13, 0x0C24, 0x0C43, 0x0C47, 0x0C56, 0x0C7A, 0x0C6D, 0x0C1A, 0x080F,
                     0x0C18, 0x0C16, 0x0C1C, 0x0C1E, 0x0C45, 0x0C52, 0x0C33}
MASQUE_DEFAUT, MASQUE_LE_DEFAUT = 0x00001FFFFFFFFFFF, 0x1F
# Sous-evenements LE : position de la poignee de connexion dans les parametres (None = pas de poignee)
LE_POIGNEE = {0x01: 2, 0x0A: 2, 0x03: 2, 0x04: 2, 0x05: 1, 0x06: 1, 0x07: 1, 0x0C: 2, 0x14: 1, 0x19: 2,
              0x1A: 1, 0x21: 2}
# Evenements classiques portant une poignee : position dans les parametres
EVT_POIGNEE = {0x03: 1, 0x05: 1, 0x06: 1, 0x08: 1, 0x0B: 1, 0x0C: 1, 0x0D: 1, 0x11: 0, 0x14: 1, 0x1B: 0,
               0x1C: 1, 0x1D: 1, 0x23: 1, 0x2C: 1, 0x2D: 1, 0x2E: 1, 0x30: 1, 0x38: 0, 0x39: 0, 0x57: 0, 0x59: 1}
ADV_REPORTS = {0x02, 0x0D, 0x0B}
# Evenements classiques reperes par l'adresse du pair (demande de connexion, appairage...) : position de l'adresse
EVT_ADRESSE = {0x04: 0, 0x03: 3, 0x07: 1, 0x12: 1, 0x16: 0, 0x17: 0, 0x18: 0, 0x31: 0, 0x32: 0, 0x33: 0,
               0x34: 0, 0x36: 1, 0x3D: 0}
# Ecoute des appels classiques entrelacee (deux fenetres d'affilee, frequences complementaires) : les Buds
# qui appellent le PC pour ouvrir le lien de commande sont entendues des le premier passage. Cadence de
# Windows gardee (1,28 s) : une ecoute toutes les 160 ms, essayee le 20/12, empechait l'autre ecouteur
# de se connecter en LE.
OP_PAGE_SCAN_ACTIVITE, OP_PAGE_SCAN_TYPE = 0x0C1C, 0x0C47
PAGE_SCAN_RAPIDE = {OP_PAGE_SCAN_TYPE: b"\x01"}
OP_READ_BUFFER = 0x1005
PART_ACL_INTERNE = 2                             # tampons classiques laisses a notre pile (lien de commande des Buds)


def cc(opcode, params=b"\x00", credits=1):
    corps = bytes([credits]) + struct.pack("<H", opcode) + params
    return bytes([EVT, 0x0E, len(corps)]) + corps


class Hote:
    def __init__(self, nom, livrer, part_le_acl):
        self.nom, self.livrer, self.part_le_acl = nom, livrer, part_le_acl
        self.masque, self.masque_p2, self.masque_le = MASQUE_DEFAUT, 0, MASQUE_LE_DEFAUT
        self.balaye = False                     # Windows : balayage LE actif
        self.params_balayage = None
        self.marche_balayage = None
    def __repr__(self): return self.nom


class Multiplexeur:
    def __init__(self, puce_sink):
        self.puce = puce_sink
        self.windows = Hote("windows", lambda p: None, 4)
        self.interne = Hote("interne", lambda p: None, 2)
        self.file = collections.deque()          # (hote|None, paquet, rappel)
        self.en_vol = None                       # (hote|None, opcode, rappel, t)
        self.proprio = {}                        # poignee -> Hote (ou "ignorer")
        self.sur_connexion_windows = None        # rappel : Windows vient de connecter un appareil LE (souris...)
        self.chiffrement = {}                    # poignee -> paquets ACL retenus jusqu'a l'evenement de chiffrement
        self.creation_le = None                  # Hote qui attend une connexion LE
        self.creation_windows = None             # commande de creation LE de Windows mise de cote
        self.suspendu_windows = False            # commandes Windows retenues pendant notre connexion
        self.retenues_windows = collections.deque()
        self.presence = None                     # rappel(adresse, type, rssi, donnees) pendant notre balayage
        self.balayage_interne = False            # vrai si c'est nous qui avons allume le balayage
        self.masquer = lambda donnees: False     # filtre : annonces a cacher a Windows (les Buds)
        self.reserves = set()                    # adresses LE (ordre HCI) tenues par notre pile : souris relayee
        self.classiques = set()                  # adresses BR/EDR (ordre HCI) tenues par notre pile : lien de commande des Buds
        self.creation_cachee = None              # creation de Windows vers une adresse reservee : jamais envoyee
        self.a_remettre = False                  # creation de Windows annulee pour la notre, a remettre ensuite
        self.stats = collections.Counter()
        t = os.environ.get("LEA_TRACE")                 # journal complet des echanges, pour le diagnostic
        self.trace = open(t, "w", encoding="ascii", buffering=1) if t else None
        self.t0 = time.monotonic(); self.trace_adr = None    # adresse visee par la derniere creation de Windows

    def tracer(self, sens, pkt):
        annonce = pkt[0] == EVT and pkt[1] == 0x3E and len(pkt) > 3 and pkt[3] in ADV_REPORTS and sens == "puce>"
        if annonce and self.trace and self.trace_adr and self.trace_adr in bytes(pkt):   # annonces d'un appareil suivi
            self.trace.write(f"{time.monotonic() - self.t0:9.3f} annonce {bytes(pkt[:24]).hex(' ')}\n")
        if self.trace and not annonce:
            self.trace.write(f"{time.monotonic() - self.t0:9.3f} {sens} {bytes(pkt[:40]).hex(' ')}{' ...' if len(pkt) > 40 else ''}\n")
            self.trace.flush()

    # ------------------------------------------------------------------ envoi a la puce
    def _pousser(self):
        if self.en_vol or not self.file: return
        hote, pkt, rappel = self.file.popleft()
        op = struct.unpack_from("<H", pkt, 1)[0]
        if op == OP_LE_CHIFFRER and len(pkt) >= 6:     # les cles arrivent parfois (autre tuyau USB) avant l'evenement
            self.chiffrement.setdefault(struct.unpack_from("<H", pkt, 4)[0] & 0x0FFF, [])
        vol = self.en_vol = (hote, op, rappel, time.monotonic())
        try: asyncio.get_running_loop().call_later(3, self._expirer, vol)
        except RuntimeError: pass
        self.puce.on_packet(pkt)

    def _expirer(self, vol):
        """Commande restee 3 s sans reponse : on l'abandonne (erreur rendue a qui l'a envoyee), sinon plus rien ne passe."""
        if self.en_vol is not vol: return
        hote, op, rappel, _ = vol
        log.warning("commande %#06x de %s sans reponse de la puce : abandonnee", op, hote or "aiguilleur")
        self.stats["commandes_perdues"] += 1
        self.en_vol = None
        rep = bytes([EVT, 0x0E, 4, 1]) + struct.pack("<H", op) + b"\x1f"
        if rappel: rappel(rep)
        elif isinstance(hote, Hote): hote.livrer(rep)
        self._pousser()

    def commande_interne_mux(self, pkt, rappel=None, devant=False):
        """Commande lancee par l'aiguilleur lui-meme ; reponse donnee au rappel, jamais a un hote."""
        (self.file.appendleft if devant else self.file.append)((None, pkt, rappel)); self._pousser()

    async def commande(self, op, params=b""):
        fut = asyncio.get_running_loop().create_future()
        self.commande_interne_mux(bytes([CMD]) + struct.pack("<HB", op, len(params)) + params,
                                  lambda evt: fut.done() or fut.set_result(evt))
        return await asyncio.wait_for(fut, 5)

    # ------------------------------------------------------------------ depuis un hote
    def depuis_hote(self, hote, pkt):
        if self.trace and pkt[0] != ISO: self.tracer(hote.nom[:3] + ">", pkt)
        t = pkt[0]
        if t == CMD:
            if hote is self.windows and self.suspendu_windows:
                self.retenues_windows.append(pkt); return
            self._commande_hote(hote, bytes(pkt))
        elif t in (ACL, ISO, SCO):
            self.stats[f"{hote.nom}>puce"] += 1
            self.puce.on_packet(bytes(pkt))

    def _commande_hote(self, hote, pkt):
        op = struct.unpack_from("<H", pkt, 1)[0]; p = pkt[4:]
        if op == OP_RESET:
            return self._reset_hote(hote)
        if hote is self.windows and op in (0xFC01, 0xFC09):      # remise a zero / micrologiciel Intel : deja fait
            log.info("commande Intel %#06x de Windows simulee", op); return hote.livrer(cc(op))
        if hote is self.interne and op in FAUX_POUR_INTERNE:
            return hote.livrer(cc(op))
        if hote is self.windows and op in PAGE_SCAN_RAPIDE:
            pkt = bytes(pkt[:4]) + PAGE_SCAN_RAPIDE[op]; p = pkt[4:]   # les Buds rouvrent plus vite le lien de commande
        if op in (OP_EVENT_MASK, OP_EVENT_MASK_P2, OP_LE_EVENT_MASK):
            v = int.from_bytes(p[:8], "little")
            if op == OP_EVENT_MASK: hote.masque = v
            elif op == OP_EVENT_MASK_P2: hote.masque_p2 = v
            else: hote.masque_le = v
            fus = {OP_EVENT_MASK: lambda: self.windows.masque | self.interne.masque,
                   OP_EVENT_MASK_P2: lambda: self.windows.masque_p2 | self.interne.masque_p2,
                   OP_LE_EVENT_MASK: lambda: self.windows.masque_le | self.interne.masque_le}[op]()
            pkt = pkt[:4] + fus.to_bytes(8, "little")
        if hote is self.windows and op in SCAN_PARAMS + SCAN_ENABLE:
            if op in SCAN_PARAMS: hote.params_balayage = pkt
            else: hote.balaye = bool(p[0]); hote.marche_balayage = pkt if p[0] else hote.marche_balayage
            if self.balayage_interne: self._arreter_balayage_interne()   # Windows reprend toujours la main
        if hote is self.windows and op == OP_LE_CREATE_CANCEL and self.creation_cachee:
            w = self.creation_cachee; self.creation_cachee = None
            hote.livrer(cc(op))
            pa = w[4 + (2 if struct.unpack_from("<H", w, 1)[0] == OP_LE_EXT_CREATE else 5):][:7]
            ev = bytes([0x0A, 0x02, 0, 0, 0]) + pa + bytes(12 + 7)
            return hote.livrer(bytes([EVT, 0x3E, len(ev)]) + ev)
        if hote is self.windows and 0x2027 <= op <= 0x202E and op not in getattr(self, "vus_resolution", set()):
            self.vus_resolution = getattr(self, "vus_resolution", set()) | {op}   # Windows touche a la resolution : a savoir
            log.info("Windows : commande de resolution d'adresses %#06x", op)
        if hote is self.windows and op in (0x2011, 0x2012) and bytes(p[1:7]) in self.reserves:
            return hote.livrer(cc(op))                            # liste d'acceptation : la souris reste a nous
        if hote is self.windows and op in (OP_LE_CREATE, OP_LE_EXT_CREATE):
            filtre, pair = (p[0], bytes(p[3:9])) if op == OP_LE_EXT_CREATE else (p[4], bytes(p[6:12]))
            if filtre == 0 and pair in self.reserves:              # Windows veut joindre la souris relayee : attente sans fin
                self.creation_cachee = pkt
                return hote.livrer(bytes([EVT, 0x0F, 4, 0, 1]) + struct.pack("<H", op))
        if hote is self.windows and op == OP_LE_CREATE_CANCEL and self.creation_le is not self.windows:
            # sa creation n'est pas sur la puce (mise de cote pendant la notre) : annuler ici, sans toucher a la notre
            if self.creation_windows:
                w = self.creation_windows; self.creation_windows = None
                hote.livrer(cc(op))
                pa = w[4 + (2 if struct.unpack_from("<H", w, 1)[0] == OP_LE_EXT_CREATE else 5):][:7]   # type + adresse du pair
                ev = bytes([0x0A, 0x02, 0, 0, 0]) + pa + bytes(12 + 7)
                return hote.livrer(bytes([EVT, 0x3E, len(ev)]) + ev)
            return hote.livrer(cc(op, b"\x0c"))
        if op in (OP_LE_CREATE, OP_LE_EXT_CREATE):
            if self.creation_le is None: self.creation_le = hote   # la connexion qui suivra sera la sienne
            if hote is self.windows:
                self.creation_windows = pkt
                self.trace_adr = bytes(pkt[7:13] if op == OP_LE_EXT_CREATE else pkt[10:16])
        self.file.append((hote, pkt, None)); self._pousser()

    def _reset_hote(self, hote):
        # Faux reset : on ne touche pas la puce (l'autre hote s'en sert). On coupe seulement ses connexions.
        for h, pr in list(self.proprio.items()):
            if pr is hote:
                self.proprio[h] = "ignorer"
                self.commande_interne_mux(bytes([CMD]) + struct.pack("<HB", OP_DISCONNECT, 3) + struct.pack("<HB", h, 0x13))
        hote.masque, hote.masque_p2, hote.masque_le = MASQUE_DEFAUT, 0, MASQUE_LE_DEFAUT
        if hote is self.windows:
            if hote.balaye and not self.balayage_interne:
                self.commande_interne_mux(ARRET_SCAN)
            hote.balaye = False
            if self.creation_le is hote:
                self.commande_interne_mux(bytes([CMD]) + struct.pack("<HB", OP_LE_CREATE_CANCEL, 0))
                self.creation_le = "ignorer"
            self.creation_windows = None; self.creation_cachee = None
        hote.livrer(cc(OP_RESET))
        log.info("reset simule pour %s", hote)

    # ------------------------------------------------------------------ depuis la puce
    def depuis_puce(self, pkt):
        if self.trace and pkt[0] != ISO: self.tracer("puce>", pkt)
        t = pkt[0]
        if t == EVT: return self._evenement(bytes(pkt))
        if t in (ACL, ISO, SCO):
            h = struct.unpack_from("<H", pkt, 1)[0] & 0x0FFF
            if t == ACL and h in self.chiffrement:
                self.chiffrement[h].append(pkt); return
            pr = self.proprio.get(h)
            if t == ISO: pr = self.interne
            if t == SCO or pr is None: pr = self.windows
            if isinstance(pr, Hote): self.stats[f"puce>{pr.nom}"] += 1; pr.livrer(pkt)

    def _evenement(self, pkt):
        code, p = pkt[1], pkt[3:]
        if code == 0xFF: return self.windows.livrer(pkt)          # evenements Intel : au pilote Intel de Windows
        if code in (0x0E, 0x0F):
            op = struct.unpack_from("<H", p, 1 if code == 0x0E else 2)[0]
            if op == 0: return
            if not self.en_vol or self.en_vol[1] != op:
                log.warning("reponse inattendue %#06x", op); return
            hote, _, rappel, _ = self.en_vol; self.en_vol = None
            statut = p[3] if code == 0x0E else p[0]
            if op == OP_LE_CHIFFRER and statut != 0:
                for h in [h for h, l in self.chiffrement.items() if not l]: self.chiffrement.pop(h)
            pkt = self._apres_commande(hote, op, pkt, statut)
            if rappel: rappel(pkt)
            elif isinstance(hote, Hote) and pkt: hote.livrer(pkt)
            self._pousser(); return
        if code == 0x13:                                          # paquets termines : partage par poignee
            n = p[0]; parts = {}
            for i in range(n):
                h, k = struct.unpack_from("<HH", p, 1 + 4 * i)
                pr = self.proprio.get(h & 0x0FFF, self.windows)
                if isinstance(pr, Hote): parts.setdefault(pr, []).append((h, k))
            for pr, l in parts.items():
                corps = bytes([len(l)]) + b"".join(struct.pack("<HH", h, k) for h, k in l)
                pr.livrer(bytes([EVT, 0x13, len(corps)]) + corps)
            return
        if code == 0x3E:
            return self._evenement_le(pkt, p[0], p)
        off = EVT_ADRESSE.get(code)
        if code in (0x03, 0x04) and off is not None:            # appels classiques : a qui, et avec quel resultat
            a = bytes(p[off:off + 6]); qui = "Buds" if a in self.classiques else "autre appareil"
            log.info("classique : %s %s (vers %s)", "demande de connexion de" if code == 0x04 else "connexion %s avec" %
                     ("etablie" if p[0] == 0 else "ratee 0x%02X" % p[0]), qui, "notre pile" if a in self.classiques else "Windows")
        if off is not None and self.classiques and bytes(p[off:off + 6]) in self.classiques:
            if code == 0x03 and p[0] == 0: self.proprio[struct.unpack_from("<H", p, 1)[0] & 0x0FFF] = self.interne
            return self.interne.livrer(pkt)
        if code in EVT_POIGNEE:
            off = EVT_POIGNEE[code]; h = struct.unpack_from("<H", p, off)[0] & 0x0FFF
            pr = self.proprio.get(h, self.windows)
            if code == 0x03 and p[0] == 0: self.proprio[h] = self.windows
            if code == 0x05:
                self.proprio.pop(h, None)
            if code == 0x59 and isinstance(pr, Hote) and not (pr.masque_p2 >> 25) & 1:
                pkt = bytes([EVT, 0x08, 4]) + bytes(p[:4])          # hote qui ne connait que l'ancien "chiffrement change" (Windows 10)
            if isinstance(pr, Hote): pr.livrer(pkt)
            if code in (0x05, 0x08, 0x59) and h in self.chiffrement:
                for a in self.chiffrement.pop(h):
                    if code != 0x05: self.depuis_puce(a)
            return
        if code == 0x10:                                          # erreur materielle : la puce doit etre rechargee
            log.error("erreur materielle de la puce (%#x) : redemarrage du programme", p[0] if p else 0)
            for h in logging.getLogger().handlers: h.flush()
            os._exit(4)
        if code in (0x10, 0x1A):                                  # erreur materielle / debordement : a tous
            self.windows.livrer(pkt); self.interne.livrer(pkt); return
        self.windows.livrer(pkt)                                  # tout le reste (classique) : Windows

    def _evenement_le(self, pkt, sous, p):
        if sous in ADV_REPORTS:
            if self.presence: self._lire_annonces(sous, p)
            if self.windows.balaye and not self.balayage_interne and not self._a_cacher(sous, p): self.windows.livrer(pkt)
            return
        if sous in (0x01, 0x0A, 0x29):                            # connexion LE terminee
            statut, h, role = p[1], struct.unpack_from("<H", p, 2)[0] & 0x0FFF, p[4]
            pr = self.creation_le if role == 0 else self.windows
            if role == 0: self.creation_le = None
            if pr is self.windows and role == 0: self.creation_windows = None
            if statut == 0 and isinstance(pr, Hote): self.proprio[h] = pr
            if statut == 0 and pr is self.windows and self.sur_connexion_windows: self.sur_connexion_windows()
            if pr is self.interne: self._reprendre_windows()
            if isinstance(pr, Hote): pr.livrer(pkt)
            elif statut == 0:
                # Liaison sans proprietaire (tentative annulee ou expiree au moment meme ou elle aboutissait) : personne
                # ne la connait, l'appareil y reste accroche et refuse toute nouvelle connexion (vu le 20/12 : une Buds
                # injoignable jusqu'au redemarrage). On la coupe aussitot, sans rien dire aux deux piles.
                self.proprio[h] = "orpheline"
                log.info("liaison LE orpheline (poignee %#x, attente %s) : coupee", h, pr)
                asyncio.get_running_loop().create_task(self.commande(OP_DISCONNECT, struct.pack("<HB", h, 0x13)))
            return
        if sous == 0x19:                                          # flux CIS etabli : a nous
            h = struct.unpack_from("<H", p, 2)[0] & 0x0FFF
            if p[1] == 0: self.proprio[h] = self.interne
            self.interne.livrer(pkt); return
        off = LE_POIGNEE.get(sous)
        if off is not None and len(p) >= off + 2:
            h = struct.unpack_from("<H", p, off)[0] & 0x0FFF
            pr = self.proprio.get(h, self.windows)
            if isinstance(pr, Hote): pr.livrer(pkt)
            return
        self.windows.livrer(pkt)

    def _apres_commande(self, hote, op, pkt, statut):
        """Ajuste la reponse a une commande avant de la rendre ; suit les connexions en cours."""
        if op in (OP_LE_CREATE, OP_LE_EXT_CREATE) and statut != 0 and self.creation_le is hote:
            self.creation_le = None
        if op == OP_LE_CREATE_CANCEL and hote is self.windows:
            self.creation_windows = None
        if op == OP_READ_BUFFER and pkt[1] == 0x0E and isinstance(hote, Hote) and statut == 0 and len(pkt) >= 14:
            b = bytearray(pkt); n = struct.unpack_from("<H", b, 10)[0]   # tampons ACL classiques partages
            n = min(n, PART_ACL_INTERNE) if hote is self.interne else max(1, n - PART_ACL_INTERNE)
            struct.pack_into("<H", b, 10, n); pkt = bytes(b)
        if op == OP_LE_READ_BUFFER and pkt[1] == 0x0E and isinstance(hote, Hote) and statut == 0:
            b = bytearray(pkt); b[9] = min(b[9], hote.part_le_acl) if b[9] else 0; pkt = bytes(b)
        if op == OP_LE_READ_BUFFER_V2 and pkt[1] == 0x0E and isinstance(hote, Hote) and statut == 0:
            b = bytearray(pkt); b[9] = min(b[9], hote.part_le_acl) if b[9] else 0; pkt = bytes(b)
        if op == 0x2003 and hote is self.windows and pkt[1] == 0x0E and statut == 0 and len(pkt) >= 15:
            b = bytearray(pkt); b[11] &= 0xFE; pkt = bytes(b)      # "CIS hote" : active par notre pile, pas par Windows (comme en natif)
        return pkt

    # ------------------------------------------------------------------ priorite a notre connexion LE
    async def avant_creation_interne(self, suspendre=True):
        """Libere l'initiateur LE : annule l'attente de fond de Windows et (si suspendre) retient ses commandes."""
        self.suspendu_windows = suspendre
        while (self.en_vol and self.en_vol[0] is self.windows) or any(h is self.windows for h, _, _ in self.file):
            await asyncio.sleep(0.01)                  # laisser passer ce que Windows a deja envoye
        if self.creation_le is self.windows:
            self.a_remettre = True
            self.creation_le = "ignorer"
            await self.commande(OP_LE_CREATE_CANCEL)
            for _ in range(100):                       # attendre l'evenement d'annulation (avale)
                if self.creation_le != "ignorer": break
                await asyncio.sleep(0.01)
            self.creation_le = None

    def _reprendre_windows(self):
        if not self.suspendu_windows and not self.a_remettre: return
        self.suspendu_windows = False; self.a_remettre = False
        if self.creation_windows:                      # remettre l'attente de fond de Windows
            pkt = self.creation_windows; self.creation_le = self.windows
            def echec(e):
                if e[1] == 0x0F and e[2] != 0 and self.creation_le is self.windows: self.creation_le = None
            self.commande_interne_mux(pkt, echec)
        while self.retenues_windows:
            self._commande_hote(self.windows, self.retenues_windows.popleft())

    def fin_creation_interne(self):
        """A appeler si notre connexion echoue (pas d'evenement de connexion)."""
        self._reprendre_windows()

    async def regler_resolution(self, entrees):
        """Comme un telephone : les Buds dans la liste de resolution de la puce. Elle reconnait alors seule leurs
        adresses changeantes, et une connexion peut viser directement leur adresse fixe, sans recherche prealable
        (les Buds lancent un appel cible de 1 s environ a la sortie de boite : il faut l'attraper tout de suite).
        entrees : [(irk 16 octets, adresse 6 octets, type 0/1)]. Rend True si la resolution est active."""
        await self.avant_creation_interne()                      # initiateur libre, commandes de Windows retenues
        balayait = self.windows.balaye and not self.balayage_interne
        try:
            if balayait: await self.commande(OP_LE_SCAN_ENABLE, bytes(6))   # puce au repos : sinon reglage refuse
            for _ in range(10):                                  # refuse tant qu'une recherche ou connexion est en cours
                e = await self.commande(0x202D, b"\x00")
                if not e[6]: break
                await asyncio.sleep(0.3)
            else: log.info("resolution : puce occupee (%#x)", e[6])
            for irk, adr, typ in entrees:
                await self.commande(0x2028, bytes([typ]) + adr)  # deja la (redemarrage du programme) : on remplace
                e = await self.commande(0x2027, bytes([typ]) + adr + irk + bytes(16))
                if e[6]: log.info("liste de resolution : ajout refuse (%#x)", e[6])
            e = await self.commande(0x202D, b"\x01")
            if e[6]: log.info("resolution d'adresses refusee par la puce (%#x)", e[6])
            return not e[6]
        finally:
            w = self.windows
            if balayait and w.balaye and not self.balayage_interne and w.marche_balayage: self.commande_interne_mux(w.marche_balayage)
            self._reprendre_windows()

    # ------------------------------------------------------------------ balayage de presence (Buds)
    def _a_cacher(self, sous, p):
        try: return any(self.masquer(d) or bytes(a) in self.reserves for a, _, _, d in self._annonces(sous, p))
        except Exception: return False

    def _annonces(self, sous, p):
        n, i = p[1], 2
        for _ in range(n):
            if sous == 0x02:
                typ, adt, adr = p[i], p[i + 1], p[i + 2:i + 8]; lg = p[i + 8]; d = p[i + 9:i + 9 + lg]
                rssi = struct.unpack_from("b", p, i + 9 + lg)[0]; i += 10 + lg
                yield adr, adt, rssi, d
            elif sous == 0x0D:
                adt, adr = p[i + 2], p[i + 3:i + 9]; rssi = struct.unpack_from("b", p, i + 13)[0]
                lg = p[i + 23]; d = p[i + 24:i + 24 + lg]; i += 24 + lg
                yield adr, adt, rssi, d
            else:
                return

    def _lire_annonces(self, sous, p):
        try:
            for adr, adt, rssi, d in self._annonces(sous, p): self.presence(adr, adt, rssi, d)
        except Exception as x:
            log.warning("annonce illisible : %s", x)

    async def balayer(self, rappel, duree, fin=None):
        """Ecoute les annonces pendant `duree` s avec nos reglages (sans filtre), puis rend a Windows les siens.
        Toute commande de recherche de Windows pendant ce temps lui rend aussitot la main."""
        self.presence = rappel
        self.balayage_interne = True
        try:
            if self.windows.balaye: await self.commande(OP_LE_SCAN_ENABLE, bytes(6))
            if self.balayage_interne:
                await self.commande(OP_LE_SCAN_PARAMS, bytes([0, 0, 1, 1]) + struct.pack("<HH", 0x60, 0x30))   # moitie du temps : l'autre moitie laisse la puce repondre aux appels classiques des Buds
            if self.balayage_interne:
                e = await self.commande(OP_LE_SCAN_ENABLE, b"\x01\x01" + bytes(4))
                if len(e) > 6 and e[6]: log.info("recherche refusee par la puce : %#x", e[6])
            if fin is None: await asyncio.sleep(duree)
            else:                                                # arret des que l'appelant a trouve ce qu'il cherchait
                try: await asyncio.wait_for(fin.wait(), duree)
                except asyncio.TimeoutError: pass
        finally:
            self.presence = None
            if self.balayage_interne:
                self.balayage_interne = False
                await self.commande(OP_LE_SCAN_ENABLE, bytes(6))
                w = self.windows
                if w.params_balayage: self.commande_interne_mux(w.params_balayage)
                if w.balaye and w.marche_balayage: self.commande_interne_mux(w.marche_balayage)

    def _arreter_balayage_interne(self):
        self.balayage_interne = False
        self.commande_interne_mux(ARRET_SCAN)


class TransportInterne:
    """Source/puits facon Bumble, branches sur l'aiguilleur."""
    def __init__(self, mux):
        self.mux, self.sink = mux, None
        self.terminated = asyncio.get_running_loop().create_future()
        mux.interne.livrer = self._livrer
    def set_packet_sink(self, sink): self.sink = sink
    def _livrer(self, pkt):
        if self.sink: self.sink.on_packet(pkt)
    def on_packet(self, pkt): self.mux.depuis_hote(self.mux.interne, pkt)
