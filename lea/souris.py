# Souris et claviers Bluetooth LE relayes.
# Sous la puce partagee, le pilote HID LE de Windows 10 refuse de demarrer. Notre pile se connecte donc elle-meme
# a l'appareil, avec la cle que Windows a deja (pas de nouvel appairage), et Windows recoit a la place un
# peripherique USB virtuel qui reprend sa carte de rapports : souris normale pour Windows, sans pilote special.
import asyncio, json, logging, os, winreg
from bumble import hci, gatt
from bumble.core import UUID
from bumble.device import Peer, ConnectionParametersPreferences
from bumble.keys import PairingKeys
import bumble.device as bdev
from lea.usbip import HidUSBIP

log = logging.getLogger("lea.souris")
HKLM = winreg.HKEY_LOCAL_MACHINE
BTH = r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters"
HID, CARTE, RAPPORT = gatt.GATT_HUMAN_INTERFACE_DEVICE_SERVICE, gatt.GATT_REPORT_MAP_CHARACTERISTIC, gatt.GATT_REPORT_CHARACTERISTIC
REF, CCCD = gatt.GATT_REPORT_REFERENCE_DESCRIPTOR, gatt.GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR
# Balayage pendant l'attente de reconnexion : comme Windows en natif (18 ms toutes les 118 ms, ~15 %)
ATTENTE_INTERVALLE, ATTENTE_FENETRE = 118.125, 18.125
# Intervalle radio de la souris calé sur celui du son (10 ms) : sinon les deux se percutent sans cesse,
# la souris rame et la puce refuse d'ouvrir le son + micro (erreur 0x3E).
PARAMS = {hci.Phy.LE_1M: ConnectionParametersPreferences(connection_interval_min=10, connection_interval_max=10,
                                                          max_latency=44, supervision_timeout=2160)}


def caler_intervalles():
    """Demande d'intervalle d'un appareil : on prend un multiple de 10 ms s'il y en a un dans sa plage."""
    from bumble import l2cap
    vieux = l2cap.ChannelManager.on_l2cap_connection_parameter_update_request
    if getattr(vieux, "cale", False): return
    def nouveau(self, connection, cid, request):
        lo, hi = request.interval_min, request.interval_max
        v = next((m for m in range(8, 3201, 8) if lo <= m <= hi), None)
        if v: request.interval_min = request.interval_max = v    # jamais hors de ce que l'appareil demande (les Buds raccrochent sinon)
        t = request.timeout; request.timeout = _delai_court(request.interval_max, request.latency, t)
        log.info("parametres demandes par %s : intervalle %.2f-%.2f ms, latence %d, delai de perte %d ms (garde %d ms)", connection.peer_address,
                 lo * 1.25, hi * 1.25, request.latency, t * 10, request.timeout * 10)
        return vieux(self, connection, cid, request)
    nouveau.cale = True
    l2cap.ChannelManager.on_l2cap_connection_parameter_update_request = nouveau
    from bumble import host as _h                              # meme demande, par la couche radio
    vh = _h.Host.on_hci_le_remote_connection_parameter_request_event
    def nouveau_h(self, event):
        t = event.timeout; event.timeout = _delai_court(event.interval_max, event.max_latency, t)
        log.info("parametres demandes (radio) : intervalle %.2f-%.2f ms, latence %d, delai de perte %d ms (garde %d ms)",
                 event.interval_min * 1.25, event.interval_max * 1.25, event.max_latency, t * 10, event.timeout * 10)
        return vh(self, event)
    _h.Host.on_hci_le_remote_connection_parameter_request_event = nouveau_h


def _delai_court(intervalle, latence, t):
    """Delai de perte (unites de 10 ms) ramene a 4 s, comme un telephone : un ecouteur range qui ne repond plus libere
    sa liaison en 4 s au lieu d'une vingtaine, et peut se re-annoncer aussitot. Jamais sous le minimum de la norme."""
    mini = int((1 + latence) * intervalle * 1.25 * 2 / 10) + 10
    return min(t, max(400, mini))


def _valeur(cle, nom, defaut=None):
    try: return winreg.QueryValueEx(cle, nom)[0]
    except OSError: return defaut


def appareils_hid():
    """Appareils LE a service HID connus de Windows : [(adresse 'aabbccddeeff', vid, pid)]."""
    res = []
    try: k = winreg.OpenKey(HKLM, r"SYSTEM\CurrentControlSet\Enum\BTHLEDEVICE")
    except OSError: return res
    i = 0
    while True:
        try: n = winreg.EnumKey(k, i)
        except OSError: break
        i += 1
        b = n.lower()
        if not b.startswith("{00001812-"): continue
        try:
            adr = b.rsplit("_", 1)[1]
            vid = int(b.split("vid&")[1][:6], 16) & 0xFFFF; pid = int(b.split("pid&")[1][:4], 16)
        except (IndexError, ValueError):
            continue
        if len(adr) == 12 and adr not in [r[0] for r in res]: res.append((adr, vid, pid))
    return res


def cles_windows(radio, adr):
    """Cle LE que Windows garde pour cet appareil (lisible par SYSTEM seulement)."""
    with winreg.OpenKey(HKLM, rf"{BTH}\Keys\{radio}\{adr}") as k:
        return {"ltk": bytes(_valeur(k, "LTK")), "irk": bytes(_valeur(k, "IRK") or b""),
                "type": _valeur(k, "AddressType", 1), "auth": _valeur(k, "AuthReq", 0)}


def nom_windows(adr):
    try:
        with winreg.OpenKey(HKLM, rf"{BTH}\Devices\{adr}") as k:
            n = _valeur(k, "Name")
            return bytes(n).split(b"\0")[0].decode("utf-8", "replace") if n else None
    except OSError:
        return None


class Relais:
    def __init__(self, dev, mux, srv, verrou, radio, adr, vid, pid, busid, donnees):
        self.dev, self.mux, self.srv, self.verrou = dev, mux, srv, verrou
        self.radio, self.adr, self.vid, self.pid, self.busid = radio, adr, vid, pid, busid
        self.nom = nom_windows(adr) or "Souris Bluetooth"
        self.f_cache = os.path.join(donnees, f"hid_{adr}.json")
        self.cache = {}
        if os.path.exists(self.f_cache):
            try:
                with open(self.f_cache, encoding="utf-8") as f: self.cache = json.load(f)
            except Exception: self.cache = {}
        self.c = self.gc = self.usb = None
        self.perdu = asyncio.Event()
        self.stats = {"connexions": 0, "rapports": 0}

    @property
    def avec_ids(self):
        return any(r[1] for r in self.cache.get("rapports", []))

    def _sauver(self):
        with open(self.f_cache, "w", encoding="utf-8") as f: json.dump(self.cache, f)

    # ------------------------------------------------------------------ mise en place
    async def demarrer(self):
        k = cles_windows(self.radio, self.adr)
        self.adresse = hci.Address(":".join(self.adr[i:i + 2] for i in range(0, 12, 2)).upper(),
                                   hci.Address.RANDOM_DEVICE_ADDRESS if k["type"] else hci.Address.PUBLIC_DEVICE_ADDRESS)
        self.mux.reserves.add(bytes(self.adresse.address_bytes))       # Windows ne la voit plus ni ne s'y connecte
        await self._poser_cles(k)
        if self.cache.get("carte"): self._brancher_usb()
        log.info("%s relayee (cle de Windows reprise)", self.nom)
        await self.veiller()

    async def _poser_cles(self, k=None):
        k = k or cles_windows(self.radio, self.adr)
        ltk = k["ltk"][::-1] if self.cache.get("ordre") == "inverse" else k["ltk"]
        cles = PairingKeys(address_type=self.adresse.address_type,
                           ltk=PairingKeys.Key(value=ltk, authenticated=bool(k["auth"] & 0x04)))
        # Pas d'IRK : avec elle, Bumble chercherait une adresse privee avant de se connecter, et la souris
        # (adresse statique) ne serait jamais trouvee.
        try: await self.dev.keystore.delete(str(self.adresse))      # update fusionne : repartir d'une entree propre
        except Exception: pass
        await self.dev.keystore.update(str(self.adresse), cles)
        await self.dev.refresh_resolving_list()

    def _brancher_usb(self):
        if self.usb: return
        self.usb = HidUSBIP(self.busid, self.vid, self.pid, "Logitech" if self.vid == 0x046D else "Bluetooth",
                            self.nom, bytes.fromhex(self.cache["carte"]), self.sortie, self.lire)
        self.srv.app[self.busid] = self.usb
        self.srv.brancher(self.busid)

    # ------------------------------------------------------------------ connexion
    async def veiller(self):
        while True:
            if self.c is None:
                try:
                    await self._connecter()
                    if self.c is None: await asyncio.sleep(0.2)      # jamais de boucle sans pause (elle figerait tout)
                except asyncio.CancelledError:
                    raise
                except Exception as x:
                    log.debug("souris : %s", x); await asyncio.sleep(1)
            else:
                await self.perdu.wait()

    async def _connecter(self):
        async with self.verrou:                              # une creation LE a la fois (les Buds aussi en font)
            await self.mux.avant_creation_interne(suspendre=False)
            av = bdev.DEVICE_DEFAULT_CONNECT_SCAN_INTERVAL, bdev.DEVICE_DEFAULT_CONNECT_SCAN_WINDOW
            bdev.DEVICE_DEFAULT_CONNECT_SCAN_INTERVAL, bdev.DEVICE_DEFAULT_CONNECT_SCAN_WINDOW = ATTENTE_INTERVALLE, ATTENTE_FENETRE
            try:
                prio = getattr(self.verrou, "prioritaire", None)
                if prio is not None and prio.is_set(): raise TimeoutError("place aux Buds")
                co = asyncio.ensure_future(asyncio.wait_for(self.dev.connect(self.adresse, own_address_type=hci.OwnAddressType.PUBLIC,
                                                            connection_parameters_preferences=PARAMS, timeout=4), 10))
                if prio is not None:                         # des Buds arrivent : on leur cede la radio tout de suite
                    w = asyncio.ensure_future(prio.wait())
                    await asyncio.wait({co, w}, return_when=asyncio.FIRST_COMPLETED); w.cancel()
                    if not co.done():
                        for _ in range(20):                  # la creation doit etre partie pour etre annulable
                            if self.dev.is_le_connecting: break
                            await asyncio.sleep(0.05)
                        try: await self.dev.cancel_connection()
                        except Exception: pass
                        try: await asyncio.wait_for(asyncio.shield(co), 3)
                        except BaseException: pass
                        if not co.done(): co.cancel()
                        raise TimeoutError("place aux Buds")
                c = await co
            except Exception as x:                           # pas reveillee : on recommence (le verrou laisse passer les Buds)
                self.echecs = getattr(self, "echecs", 0) + 1
                if self.echecs % 50 == 1: log.info("%s attendue (%s %s, essai %d)", self.nom, type(x).__name__, x, self.echecs)
                if getattr(x, "error_code", None) == hci.HCI_COMMAND_DISALLOWED_ERROR:   # une creation oubliee tient la puce :
                    try: await self.mux.commande(0x200E)    # on l'annule, sinon refus sans fin
                    except Exception: pass
                    await asyncio.sleep(0.5)
                return
            finally:
                bdev.DEVICE_DEFAULT_CONNECT_SCAN_INTERVAL, bdev.DEVICE_DEFAULT_CONNECT_SCAN_WINDOW = av
                self.mux.fin_creation_interne()
        self.c = c; self.perdu.clear(); self.stats["connexions"] += 1
        c.on("disconnection", lambda raison: self._fin(c, raison))
        try:
            await asyncio.wait_for(self._preparer(c), 20)
        except Exception as x:
            log.info("%s : preparation impossible (%s)", self.nom, x or type(x).__name__)
            try: await c.disconnect()
            except Exception: pass

    def _fin(self, c, raison):
        if self.c is c:
            self.c = self.gc = None; self.perdu.set()
            try: r = hci.HCI_Constant.error_name(raison)
            except Exception: r = raison
            log.info("%s deconnectee (%s)", self.nom, r)

    async def _preparer(self, c):
        try:
            await asyncio.wait_for(self.dev.encrypt(c), 6)
        except Exception as x:
            self.cache["ordre"] = "registre" if self.cache.get("ordre") == "inverse" else "inverse"   # l'autre sens de la cle
            self._sauver(); await self._poser_cles()
            raise RuntimeError(f"chiffrement refuse ({x}), cle essayee dans l'autre sens au prochain reveil")
        peer = Peer(c); self.gc = peer.gatt_client
        if not self.cache.get("carte"):
            await self._decouvrir(peer)
            self._brancher_usb()
        for h, rid, typ, cccd, props in self.cache["rapports"]:
            if typ == 1:
                self.gc.notification_subscribers.setdefault(h, set()).add(self._recepteur(rid))
        log.info("%s connectee", self.nom)
        for h, rid, typ, cccd, props in self.cache["rapports"]:      # la souris s'en souvient deja ; sans risque de le redire
            if typ == 1 and cccd:
                try: await self.gc.write_value(cccd, b"\x01\x00", with_response=True)
                except Exception: pass

    def _recepteur(self, rid):
        pre = bytes([rid]) if self.avec_ids else b""
        def recu(valeur):
            self.stats["rapports"] += 1
            if self.usb: self.usb.envoyer(pre + bytes(valeur))
        return recu

    async def _decouvrir(self, peer):
        s = (await peer.discover_services([HID]))[0]
        chs = await peer.discover_characteristics(service=s)
        carte, rapports = None, []
        for ch in chs:
            if ch.uuid == CARTE:
                carte = await peer.read_value(ch)
            elif ch.uuid == RAPPORT:
                ds = await peer.discover_descriptors(characteristic=ch)
                ref = next((d for d in ds if d.type == REF), None); cc = next((d for d in ds if d.type == CCCD), None)
                v = bytes(await peer.read_value(ref)) if ref else b"\0\1"
                rapports.append([ch.handle, v[0], v[1], cc.handle if cc else 0, int(ch.properties)])
        if not carte: raise RuntimeError("carte de rapports introuvable")
        self.cache.update(carte=bytes(carte).hex(), rapports=rapports); self._sauver()
        log.info("%s : carte de rapports lue (%d octets, %d rapports)", self.nom, len(carte), len(rapports))

    # ------------------------------------------------------------------ de Windows vers l'appareil
    def _poignee(self, rid, typ):
        return next((r for r in self.cache.get("rapports", []) if r[1] == rid and r[2] == typ), None)

    def sortie(self, rid, typ, donnees):
        if rid is None: rid, donnees = (donnees[0], donnees[1:]) if self.avec_ids else (0, donnees)
        r = self._poignee(rid, typ)
        if not r or not self.gc: return
        sans_reponse = bool(r[4] & 0x04) and typ == 2
        asyncio.get_running_loop().create_task(self._ecrire(r[0], donnees, not sans_reponse))

    async def _ecrire(self, h, donnees, avec_reponse):
        try: await self.gc.write_value(h, donnees, with_response=avec_reponse)
        except Exception as x: log.debug("ecriture rapport : %s", x)

    async def lire(self, rid, typ):
        r = self._poignee(rid, typ)
        if not r or not self.gc: raise RuntimeError("indisponible")
        return bytes(await self.gc.read_value(r[0]))
