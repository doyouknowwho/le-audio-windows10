# Les Buds en LE Audio : connexion, preparation, flux son + micro, et pont avec le casque USB virtuel.
import asyncio
import collections, logging, os, struct, time
from bumble import gatt
from array import array
from bumble import hci
from bumble.device import Peer, CigParameters, IsoPacketStream
from bumble.profiles.pacs import PublishedAudioCapabilitiesServiceProxy
from bumble.profiles.ascs import AudioStreamControlServiceProxy
from bumble.profiles.bap import SupportedSamplingFrequency as SSF
import lc3

log = logging.getLogger("lea.buds")
FREQS = [(48000, SSF.FREQ_48000, 0x08), (32000, SSF.FREQ_32000, 0x06), (24000, SSF.FREQ_24000, 0x05), (16000, SSF.FREQ_16000, 0x03)]
OCTETS = {48000: 100, 32000: 80, 24000: 60, 16000: 40}
OCTETS_MAX = 155                              # LC3 48_6 : la meilleure qualite standard du LE Audio
# Debits essayes (octets par trame de 10 ms, contexte conversation : son + micro sans coupure).
# Si la radio sature (Wi-Fi charge sur la meme antenne, souris...), on descend d'un cran ;
# apres 30 min sans souci, on retente le cran au-dessus.
REGLAGES = [(155, 0x0004), (155, 0x0008), (155, 0x0002), (120, 0x0008), (120, 0x0002), (100, 0x0002)]   # media d'abord (musique), puis jeu ; conversation en dernier : traitement d'appel, son terne
NOMS_CONTEXTE = {0x0002: "conversation", 0x0008: "jeu", 0x0004: "media"}
REGLAGE = [0]
T_BAISSE = [0.0]

def baisser_reglage():
    if REGLAGE[0] + 1 < len(REGLAGES): REGLAGE[0] += 1
    T_BAISSE[0] = time.monotonic()

from bumble.device import ConnectionParametersPreferences as _CPP
PARAMS_BUDS = {hci.Phy.LE_1M: _CPP(connection_interval_min=30, connection_interval_max=30, max_latency=0, supervision_timeout=4000)}   # multiple des 10 ms du son
from bumble.device import ConnectionParametersPreferences as _CPP
# Rythme radio rapide pour la mise en route (decouverte et lectures GATT 3 fois plus vite) ; multiple des 10 ms du son.
# Les Buds demandent ensuite leur propre rythme, accepte tel quel.
PARAMS_RAPIDES = {hci.Phy.LE_1M: _CPP(connection_interval_min=10, connection_interval_max=10, max_latency=0, supervision_timeout=4000)}
ETATS = {0: "repos", 1: "codec", 2: "qos", 3: "activation", 4: "flux", 5: "desactivation", 6: "liberation"}
SON_HZ, MIC_HZ = 48000, 32000                 # formats du casque USB virtuel
MIC_RADIO_HZ = 16000                          # micro sur la radio : qualite voix standard, deux fois moins de place que 32 kHz
BLOC = SON_HZ // 100 * 4                      # 10 ms de son stereo 16 bits
CIBLE = 4 * BLOC                              # reserve visee : 40 ms (absorbe les envois par paquets de Windows)
AVANCE = 3                                    # SDU d'avance par ecouteur dans la puce (8 tampons ISO sur l'AX210)
CIG = 1


def choisir(pacs, plafond, haute_qualite=False):
    """Meilleure frequence <= plafond ; en haute qualite, le plus gros debit accepte (jusqu'a 155 octets = 124 kbit/s, LC3 48_6)."""
    for hz, drapeau, code in FREQS:
        caps = [p.codec_specific_capabilities for p in pacs if drapeau in p.codec_specific_capabilities.supported_sampling_frequencies]
        if hz <= plafond and caps:
            mini, maxi = min(c.min_octets_per_codec_frame for c in caps), max(c.max_octets_per_codec_frame for c in caps)
            voulu = OCTETS_MAX if haute_qualite else OCTETS[hz]
            return hz, code, min(max(voulu, mini), maxi)
    return None


def ltv_config(code, octets, alloc):
    return bytes([2, 0x01, code, 2, 0x02, 0x01, 5, 0x03]) + struct.pack("<I", alloc) + bytes([3, 0x04]) + struct.pack("<H", octets)


def reechantillonner(pcm, src, dst):
    if src == dst: return pcm
    a = array("h"); a.frombytes(pcm); n = len(a); m = n * dst // src
    if not n: return b""
    if dst == 2 * src:                                           # micro 16 -> 32 kHz : interpolation lineaire
        b = array("h", bytes(4 * n)); b[0::2] = a
        b[1::2] = array("h", ((a[i] + a[min(i + 1, n - 1)]) >> 1 for i in range(n)))
        return b.tobytes()
    return array("h", (a[min(n - 1, i * src // dst)] for i in range(m))).tobytes()


def etirer(pcm):
    """Ramene un bloc stereo de 479 ou 481 echantillons a 480 par interpolation : rattrapage inaudible."""
    a = array("h"); a.frombytes(pcm); m = len(a) // 2; k = BLOC // 4
    out = array("h", bytes(BLOC)); r = (m - 1) / (k - 1)
    for j in range(k):
        x = j * r; i = int(x); f = x - i; i2 = min(i + 1, m - 1)
        out[2 * j] = int(a[2 * i] + (a[2 * i2] - a[2 * i]) * f)
        out[2 * j + 1] = int(a[2 * i + 1] + (a[2 * i2 + 1] - a[2 * i + 1]) * f)
    return out.tobytes()


def annonce_le_audio(d):
    """Vrai si l'annonce porte le service de flux audio LE (ASCS, 0x184E)."""
    i = 0
    while i + 1 < len(d):
        lg = d[i]
        if lg == 0: break
        t, v = d[i + 1], d[i + 2:i + 1 + lg]
        if t in (2, 3) and any(v[j] | v[j + 1] << 8 == 0x184E for j in range(0, len(v) - 1, 2)): return True
        if t == 0x16 and len(v) >= 2 and v[0] | v[1] << 8 == 0x184E: return True
        i += 1 + lg
    return False


class Ecouteur:
    def __init__(self, c):
        self.c, self.etats, self.attente, self.cfg = c, {}, {}, {}
        self.oct_min, self.oct_max = 0, 155
        self.sink = self.source = None            # (ase_id, hz, code, octets)
        self.nom = str(c.peer_address)

    def notif_ase(self, v):
        v = bytes(v); aid, st = v[0], v[1]
        self.etats[aid] = st
        if st == 1 and len(v) >= 13:
            self.cfg[aid] = dict(rtn=v[4], lat=struct.unpack_from("<H", v, 5)[0],
                                 pdmin=int.from_bytes(v[7:10], "little"), pdmax=int.from_bytes(v[10:13], "little"))
        for (a, voulu), ev in list(self.attente.items()):
            if a == aid and voulu == st: ev.set()

    async def attendre(self, aid, st, delai=5):
        if self.etats.get(aid) == st: return True
        ev = asyncio.Event(); self.attente[(aid, st)] = ev
        try:
            await asyncio.wait_for(ev.wait(), delai); return True
        except asyncio.TimeoutError:
            log.warning("%s : ASE %s reste %s (attendu %s)", self.nom, aid, ETATS.get(self.etats.get(aid)), ETATS.get(st)); return False
        finally: self.attente.pop((aid, st), None)

    async def cp(self, octets):
        await self.ascs.ase_control_point.write_value(bytes(octets), with_response=True)

    def pref(self, aid, k, d): return self.cfg.get(aid, {}).get(k, d)

    async def preparer(self):
        c = self.c; t0 = time.monotonic()
        if not c.is_encrypted:
            try: await asyncio.wait_for(c.encrypt(), 10)
            except Exception as x:
                log.info("%s : cle refusee (%s %s, adresse vue %s), nouvel appairage", self.nom, type(x).__name__, x,
                         getattr(c, "peer_resolvable_address", None))
                await asyncio.wait_for(c.pair(), 30)
        gs = getattr(c.device, "gatt_service", None)     # nos services ont change (commande media ajoutee) : les Buds relisent les notres
        if gs is not None and gs.service_changed_characteristic is not None:
            async def signaler():
                try: await asyncio.wait_for(c.device.indicate_subscriber(c, gs.service_changed_characteristic,
                                                                       value=struct.pack("<HH", 1, 0xFFFF), force=True), 3)
                except Exception as x: log.info("%s : changement de services non signale (%s)", self.nom, type(x).__name__)
            asyncio.ensure_future(signaler())
        peer = Peer(c)                                   # seulement les deux services audio : bien plus rapide que tout lire
        async def decouvrir():
            for sv in await peer.discover_services([gatt.GATT_PUBLISHED_AUDIO_CAPABILITIES_SERVICE, gatt.GATT_AUDIO_STREAM_CONTROL_SERVICE]):
                await peer.discover_characteristics(service=sv)
        t1 = time.monotonic()
        await asyncio.wait_for(decouvrir(), 30)
        t2 = time.monotonic()
        pacs = peer.create_service_proxy(PublishedAudioCapabilitiesServiceProxy)
        self.ascs = peer.create_service_proxy(AudioStreamControlServiceProxy)
        if not pacs or not self.ascs: raise RuntimeError("pas de service LE Audio")
        self.alloc_son = int(await pacs.sink_audio_locations.read_value()) if pacs.sink_audio_locations else 0
        self.alloc_mic = int(await pacs.source_audio_locations.read_value()) if pacs.source_audio_locations else 0
        sink_pac = await pacs.sink_pac.read_value() if pacs.sink_pac else []
        source_pac = await pacs.source_pac.read_value() if pacs.source_pac else []
        await self.ascs.ase_control_point.subscribe(lambda v: None)
        for ch in self.ascs.sink_ase + self.ascs.source_ase:
            await ch.subscribe(self.notif_ase); self.notif_ase(await ch.read_value())
        if sink_pac and self.ascs.sink_ase:
            ch = choisir(sink_pac, SON_HZ, haute_qualite=True)
            self.oct_min = min(p.codec_specific_capabilities.min_octets_per_codec_frame for p in sink_pac)
            self.oct_max = max(p.codec_specific_capabilities.max_octets_per_codec_frame for p in sink_pac)
            if ch: self.sink = (bytes(await self.ascs.sink_ase[0].read_value())[0],) + ch
        if source_pac and self.ascs.source_ase:
            ch = choisir(source_pac, MIC_RADIO_HZ)
            if ch: self.source = (bytes(await self.ascs.source_ase[0].read_value())[0],) + ch
        # voie : 0 gauche, 1 droite, 2 les deux (melange)
        self.voie = 0 if self.alloc_son & 0x01 and not self.alloc_son & 0x02 else 1 if self.alloc_son & 0x02 and not self.alloc_son & 0x01 else 2
        log.info("%s pret : son %s, micro %s, voie %s (chiffrement %.1f s, decouverte %.1f s, lectures %.1f s, intervalle %.2f ms)",
                 self.nom, self.sink, self.source, self.voie, t1 - t0, t2 - t1, time.monotonic() - t2,
                 getattr(getattr(c, "parameters", None), "connection_interval", 0))


class Pont:
    """Relie le casque USB virtuel de Windows aux Buds."""
    def __init__(self, dev, mux, lc3dll, sur_presence):
        self.dev, self.mux, self.lc3dll, self.sur_presence = dev, mux, lc3dll, sur_presence
        self.ecs = []                   # ecouteurs connectes et prets
        self.en_cours = set()           # adresses en cours de connexion
        self.libre = set()              # connexions pour lesquelles le son laisse la radio libre
        self.rates = {}                 # dernier echec de connexion par Buds
        self.t_cours = {}               # debut de chaque connexion en cours
        self.verrou_creation = asyncio.Lock()
        self.voulu = False              # Windows a ouvert le son ou le micro
        self.en_flux = False
        self.son, self.mic, self.mic_pret = bytearray(), bytearray(), False
        self.reveil = asyncio.Event()
        self.liens, self.pompe_tache, self.flux_ecs = [], None, []
        self.chaud = False              # groupe de flux prepare pour les deux oreilles (ajout/retrait sans couper)
        self.sorties, self.modifs, self.liens_voie = [], [], {}
        self.perte = asyncio.Event()
        self.stats = {"blocs_son": 0, "manques_son": 0, "trames_micro": 0, "micro_lu": 0, "micro_vide": 0, "crete_micro": 0}
        self.qualite = collections.Counter()
        self.sur_connexion = None; self.avant_connexion = None       # rappel(ident) : Buds prete en LE (lien classique des gestes)

    # ------------------------------------------------------------ cote Windows (casque USB virtuel)
    def son_recu(self, pcm):
        if not self.en_flux: return
        t = time.perf_counter(); q = self.qualite
        if q["t_arr"]: q["ecart_max"] = max(q["ecart_max"], int((t - q["t_arr"]) * 1000))
        q["recu"] += len(pcm); q["t_arr"] = t; q["lot_max"] = max(q["lot_max"], len(pcm) // (BLOC // 10))
        self.son += pcm
        if len(self.son) > BLOC * 30:                            # securite seulement (300 ms) : jamais en marche normale
            del self.son[:len(self.son) - CIBLE]; self.qualite["coupes"] += 1

    def lire_micro(self, k):
        if not self.mic_pret:
            if len(self.mic) < 1280: return bytes(k)
            self.mic_pret = True
        if len(self.mic) < k:
            self.mic_pret = False; self.stats["micro_vide"] += 1; return bytes(k)
        d = bytes(self.mic[:k]); del self.mic[:k]; self.stats["micro_lu"] += 1; return d

    def etat_windows(self, son, mic):
        log.info("Windows : son %s, micro %s", "ouvert" if son else "ferme", "ouvert" if mic else "ferme")
        self.voulu = son or mic; self.reveil.set()

    # ------------------------------------------------------------ connexion des Buds
    async def chercher(self, duree=2.0):
        vus = {}; n = {"annonces": 0, "le_audio": 0}; autres = set()
        res = self.dev.address_resolver; trouve = asyncio.Event()
        deja = {str(e.c.peer_address) for e in self.ecs}
        def annonce(adr, adt, rssi, d):
            n["annonces"] += 1
            a = hci.Address(bytes(adr), adt)
            cles = res.resolving_keys if res else []
            ident = res.resolve(a) if cles and adt == 1 else None
            if ident is None:                                                     # nos Buds (cle connue) : meme sans annoncer LE Audio
                if not annonce_le_audio(d): return
                n["le_audio"] += 1; autres.add(bytes(adr)[::-1].hex(":"))
                if cles and not res.can_resolve_to(a): return                      # seulement nos Buds appairees
                if not cles and rssi < -65: return                                 # premier appairage : Buds tout pres
            vus[str(ident or a)] = a
            if len(set(vus) - deja) >= 2 - len(deja): trouve.set()                # tout ce qui manquait est la : on y va
            if str(ident or a) not in deja and not trouve.is_set() and not n.get("fin"):   # une Buds qui manquait :
                n["fin"] = 1; asyncio.get_running_loop().call_later(0.3, trouve.set)       # encore 0,3 s pour l'autre, puis on y va
        await self.mux.balayer(annonce, duree, trouve)
        self.n_recherches = getattr(self, "n_recherches", 0) + 1
        (log.info if vus or autres or self.n_recherches % 6 == 1 else log.debug)("recherche : %s, LE Audio vus %s, a nous %s", n, sorted(autres), list(vus))   # journal leger
        return vus

    async def connecter(self, ident, adr):
        if ident in self.en_cours or any(str(e.c.peer_address) == ident for e in self.ecs): return
        rate = time.monotonic() - self.rates.get(ident, -1e9) < 60
        self.en_cours.add(ident); self.t_cours[ident] = time.monotonic()
        asyncio.get_running_loop().call_later(2.6, self.reveil.set)
        # Radio libre (son coupe) le temps de la connexion : bien plus rapide. Mais si le son joue deja dans l'autre
        # oreille, on ne le coupe jamais : l'ecouteur s'ajoutera a chaud (releve le 20/12 : couper apres un echec
        # recent coupait le son pour rien, la connexion passe aussi pendant le son).
        if not rate and not self.en_flux:
            self.libre.add(ident); self.reveil.set()
            for _ in range(30):
                if not self.en_flux: break
                await asyncio.sleep(0.05)
        try:
            if self.avant_connexion and not self.ecs:        # sortie de boite : la Buds principale appelle d'abord le PC
                await self.avant_connexion()                 # (lien de commande) ; on lui en laisse le temps
            v = self.verrou_creation
            v.attente += 1; v.prioritaire.set()          # la souris (qui guette en boucle) nous cede la place aussitot
            try: await v.acquire()                       # une creation a la fois ; la preparation, elle, se fait en parallele
            finally:
                v.attente -= 1
                if not v.attente: v.prioritaire.clear()
            try:
                await self.mux.avant_creation_interne()
                try:
                    c = await asyncio.wait_for(self.dev.connect(adr, timeout=5, connection_parameters_preferences=PARAMS_RAPIDES), 10)    # vues il y a un instant : 5 s suffisent
                finally:
                    self.mux.fin_creation_interne()
            finally:
                v.release()
            e = Ecouteur(c)
            coupe = asyncio.get_running_loop().create_future()
            def perdu(raison, e=e):
                if not coupe.done(): coupe.set_result(raison)
                self._perdu(e, raison)
            c.on("disconnection", perdu)
            prep = asyncio.ensure_future(e.preparer())
            fini, _ = await asyncio.wait({prep, coupe}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
            if prep not in fini:                         # raccroche pendant la mise en route : on n'attend pas pour rien
                prep.cancel(); raise RuntimeError("perdue pendant la mise en route" if coupe.done() else "mise en route trop longue")
            prep.result()
            if c.handle is None or not e.sink: raise RuntimeError("ecouteur inutilisable")
            self.ecs.append(e); self.t_connexion = time.monotonic(); log.info("connecte : %s (%d ecouteur(s))", ident, len(self.ecs))
            self.sur_presence(True); self.reveil.set()
            if self.sur_connexion: self.sur_connexion(ident)
        except Exception as x:
            log.info("connexion %s impossible : %s %s", ident, type(x).__name__, x); self.rates[ident] = time.monotonic()
        finally:
            self.en_cours.discard(ident); self.libre.discard(ident); self.reveil.set()

    def _perdu(self, e, raison):
        if e in self.ecs: self.ecs.remove(e)
        log.info("deconnecte : %s (raison %s), reste %d", e.nom, raison, len(self.ecs))
        if not self.ecs: self.sur_presence(False)
        self.t_perte = time.monotonic()
        self.reveil.set(); self.perte.set()

    async def veiller(self):
        """Garde les Buds connectees : courtes recherches, plus espacees quand rien n'est trouve."""
        pause = 5
        while True:
            if len(self.ecs) < 2:
                try:
                    vus = await self.chercher(2.0)
                    await asyncio.gather(*(self.connecter(ident, adr) for ident, adr in vus.items()))
                except Exception as x:
                    log.warning("recherche : %s %s", type(x).__name__, x)
                recent = time.monotonic() - getattr(self, "t_perte", 0) < 300
                pause = 0.1 if recent else 3   # 5 min apres une perte : on ecoute sans arret (retour quasi immediat), sinon toutes les 3 s
                if len(self.ecs) == 1 and time.monotonic() - getattr(self, "t_connexion", 0) < 60:
                    pause = 0.5                # une oreille vient d'arriver, l'autre suit : on la cherche aussitot (une minute au plus)
            self.perte.clear()
            try: await asyncio.wait_for(self.perte.wait(), pause if len(self.ecs) < 2 else None)
            except asyncio.TimeoutError: pass
            else: pause = 5

    # ------------------------------------------------------------ pilotage du flux
    async def piloter(self):
        """Ne meurt jamais : une erreur imprevue est notee, puis le pilotage reprend (sinon plus de son du tout)."""
        while True:
            try: await self._piloter()
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling(): raise
                log.warning("pilotage : annulation parasite, on reprend")
            except BaseException as x:
                log.exception("pilotage tombe (%s), on reprend", type(x).__name__)
            await asyncio.sleep(1); self.reveil.set()

    async def _piloter(self):
        while True:
            await self.reveil.wait(); self.reveil.clear()
            try:
                if self.en_flux and self.voulu and self.ecs and not self.libre and set(self.ecs) != set(self.flux_ecs) \
                        and await self._a_chaud():
                    continue
                if self.en_flux and (not self.voulu or not self.ecs or set(self.ecs) != set(self.flux_ecs) or self.libre):
                    if self.voulu and self.ecs or not self.ecs:
                        await self.arreter()                     # un ecouteur a change (ou plus aucun) : on coupe, puis on relance si besoin
                    else:                                        # Windows a ferme son et micro : petit delai avant de couper
                        try: await asyncio.wait_for(self._attendre_voulu(), 4)   # petit delai avant de couper
                        except asyncio.TimeoutError: await self.arreter()
                        continue
                if self.voulu and self.ecs and not self.en_flux and not self.libre:   # radio libre pendant une connexion ;
                    await self.demarrer()                        # l'autre oreille, elle, s'ajoutera a chaud
            except Exception as x:
                log.info("flux impossible : %s %s", type(x).__name__, x)
                if isinstance(x, hci.HCI_Error):
                    baisser_reglage(); log.info("reglage suivant : %d kbit/s, %s", REGLAGES[REGLAGE[0]][0] * 8 // 10, NOMS_CONTEXTE[REGLAGES[REGLAGE[0]][1]])
                try: await self.arreter()
                except Exception: pass
                await self.liberer()                             # ASE remis a zero, sinon tout redemarrage echoue
                await asyncio.sleep(1); self.reveil.set()

    async def _saturee(self):
        baisser_reglage()
        log.info("radio saturee : on passe a %d kbit/s, %s", REGLAGES[REGLAGE[0]][0] * 8 // 10, NOMS_CONTEXTE[REGLAGES[REGLAGE[0]][1]])
        try: await self.arreter()
        except Exception: pass
        await self.liberer(); self.reveil.set()

    async def _fermer_liens(self):
        """Ferme tout lien radio du groupe encore ouvert, puis le groupe : sinon la puce refuse le suivant."""
        for h in getattr(self, "poignees", None) or []:
            try: await asyncio.wait_for(self.dev.send_command(hci.HCI_Disconnect_Command(connection_handle=h, reason=0x13)), 2)
            except Exception: pass
        try: await asyncio.wait_for(self.dev.send_command(hci.HCI_LE_Remove_CIG_Command(cig_id=CIG)), 2)
        except Exception: pass
        self.poignees = []

    async def liberer(self):
        for e in self.ecs:
            ase = [a for a in (e.sink, e.source) if a and e.etats.get(a[0]) not in (None, 0, 1)]
            if not ase: continue
            try:
                await e.cp(bytes([0x08, len(ase)] + [a[0] for a in ase]))
                for a in ase:
                    for _ in range(30):
                        if e.etats.get(a[0]) in (0, 1): break
                        await asyncio.sleep(0.1)
            except Exception as x: log.info("%s : liberation %s", e.nom, type(x).__name__)
        await self._fermer_liens()

    async def _attendre_voulu(self):
        while not self.voulu: await asyncio.sleep(0.2)
        await asyncio.sleep(0)                                   # toujours rendre la main (sinon la boucle de pilotage peut figer tout)
        self.reveil.set()

    async def demarrer(self):
        t0 = time.perf_counter()
        ecs = sorted([e for e in self.ecs if e.sink], key=lambda e: e.voie)
        micro = next((e for e in ecs if e.source), None)
        if REGLAGE[0] and time.monotonic() - T_BAISSE[0] > 1800:     # 30 min sans souci : on retente plus haut
            REGLAGE[0] -= 1; T_BAISSE[0] = time.monotonic()
        octets, contexte = REGLAGES[REGLAGE[0]]
        for e in ecs: e.sink = e.sink[:3] + (max(min(octets, e.oct_max), e.oct_min),)
        self.flux_ecs = list(ecs)
        try: await self.dev.send_command(hci.HCI_LE_Remove_CIG_Command(cig_id=CIG))
        except Exception: pass
        # 1. codec
        for e in ecs:
            ops = [(e.sink[0], e.sink[2], e.sink[3], e.alloc_son)] + ([(e.source[0], e.source[2], e.source[3], e.alloc_mic)] if e is micro else [])
            pdu = bytes([0x01, len(ops)])
            for aid, code, o, alloc in ops:
                cfg = ltv_config(code, o, alloc); pdu += bytes([aid, 0x02, 0x02, 0x06, 0, 0, 0, 0, len(cfg)]) + cfg
            await e.cp(pdu)
            for aid, *_ in ops: await e.attendre(aid, 1)
        # 2. groupe de flux. Comme un telephone : prepare d'emblee pour les deux oreilles (lien n = voie), meme si une
        # seule est la ; la seconde s'y ajoute ensuite sans couper la premiere.
        lat = max(10, min(e.pref(e.sink[0], "lat", 20) for e in ecs))
        self.chaud = len(ecs) <= 2 and len({e.voie for e in ecs}) == len(ecs) and all(e.voie in (0, 1) for e in ecs)
        ids = {e: (e.voie if self.chaud else n) for n, e in enumerate(ecs)}
        ref = ecs[0]
        def params(n):
            e = next((x for x in ecs if ids[x] == n), None); r = e or ref
            return CigParameters.CisParameters(cis_id=n, max_sdu_c_to_p=r.sink[3], max_sdu_p_to_c=e.source[3] if e is micro and e else 0,
                                               rtn_c_to_p=r.pref(r.sink[0], "rtn", 2), rtn_p_to_c=e.pref(e.source[0], "rtn", 2) if e is micro and e else 0)
        cis = [params(n) for n in ((0, 1) if self.chaud else range(len(ecs)))]
        self.lat = lat
        await self._fermer_liens()
        poignees = self.poignees = await self.dev.setup_cig(CigParameters(cig_id=CIG, cis_parameters=cis, sdu_interval_c_to_p=10000, sdu_interval_p_to_c=10000,
                                                          max_transport_latency_c_to_p=lat, max_transport_latency_p_to_c=lat))
        # 3. QoS puis activation (contexte conversation : son et micro en meme temps, sans coupure)
        for n, e in enumerate(ecs):
            ops = [e.sink] + ([e.source] if e is micro else [])
            pdu = bytes([0x02, len(ops)])
            for aid, hz, code, o in ops:
                pd = max(e.pref(aid, "pdmin", 40000), 40000); pd = min(pd, e.pref(aid, "pdmax", pd) or pd)
                pdu += bytes([aid, CIG, ids[e]]) + (10000).to_bytes(3, "little") + bytes([0, 0x02]) + struct.pack("<H", o) + \
                       bytes([e.pref(aid, "rtn", 2)]) + struct.pack("<H", lat) + pd.to_bytes(3, "little")
            await e.cp(pdu)
            for aid, *_ in ops: await e.attendre(aid, 2)
        meta = bytes([3, 0x02]) + struct.pack("<H", contexte) + bytes([2, 0x05, 1])   # + CCID du service commande media (gestes)
        for e in ecs:
            ops = [e.sink] + ([e.source] if e is micro else [])
            pdu = bytes([0x03, len(ops)])
            for aid, *_ in ops: pdu += bytes([aid, len(meta)]) + meta
            await e.cp(pdu)
            for aid, *_ in ops: await e.attendre(aid, 3)
        # 4. liens radio
        self.liens = await self.dev.create_cis([(poignees[ids[e]], e.c) for e in ecs])
        self.liens_voie = {e: l for e, l in zip(ecs, self.liens)}
        for l in self.liens:
            log.info("lien %s : intervalle %.2f ms, bn %d, ft %d, nse %d, latence %d us, pdu %d, phy %s", l.handle, l.iso_interval,
                     l.bn_c_to_p, l.ft_c_to_p, l.nse, l.transport_latency_c_to_p, l.max_pdu_c_to_p, l.phy_c_to_p)
        sorties = []
        for lien, e in zip(self.liens, ecs):
            await lien.setup_data_path(direction=lien.Direction.HOST_TO_CONTROLLER)
            if e is micro:
                await lien.setup_data_path(direction=lien.Direction.CONTROLLER_TO_HOST)
                dec = lc3.Decoder(10000, e.source[1], libpath=self.lc3dll); vide = bytes(2 * dec.get_frame_samples())
                hz = e.source[1]
                def recu(pkt, dec=dec, vide=vide, hz=hz):
                    d = pkt.iso_sdu_fragment
                    try: pcm = dec.decode(d, bit_depth=16) if d else vide
                    except Exception: pcm = vide
                    self.mic += reechantillonner(pcm, hz, MIC_HZ); self.stats["trames_micro"] += 1
                    if self.stats["trames_micro"] % 50 == 0:
                        a = array("h"); a.frombytes(pcm); self.stats["crete_micro"] = max(self.stats["crete_micro"], max(map(abs, a)))
                    if len(self.mic) > 12800: del self.mic[:len(self.mic) - 2560]
                lien.sink = recu
                await e.cp(bytes([0x04, 1, e.source[0]]))
            sorties.append((IsoPacketStream(lien, AVANCE), e, lc3.Encoder(10000, e.sink[1], libpath=self.lc3dll)))
        for e in ecs:
            await e.attendre(e.sink[0], 4)
            if e is micro: await e.attendre(e.source[0], 4)
        self.son.clear(); self.mic.clear(); self.mic_pret = False
        self.en_flux = True
        self.sorties, self.modifs = sorties, []
        self.pompe_tache = asyncio.create_task(self.pompe(sorties)); self.t_flux = time.perf_counter()
        self.n0 = self.stats["blocs_son"] + self.stats["manques_son"]
        log.info("flux demarre en %.2f s : %d ecouteur(s), micro %s, son %d kbit/s par oreille, contexte %s", time.perf_counter() - t0, len(ecs),
                 micro.nom if micro else "aucun", max(e.sink[3] for e in ecs) * 8 // 10, NOMS_CONTEXTE[contexte])

    async def pompe(self, sorties):
        """Un bloc de 10 ms par intervalle radio, au rythme de la puce (accuses de paquets).
        Reserve de CIBLE avant de jouer ; l'ecart d'horloge Windows/puce est rattrape d'un echantillon a la fois."""
        joue, t_bilan = False, time.monotonic()
        q = self.qualite; q.clear(); q["niv_min"] = 10 ** 9
        async def sonde():                                       # retard de la boucle asyncio (seulement pendant le flux)
            avant, t_radio = {}, time.monotonic()
            dernier, t_avance = -1, time.monotonic()
            while True:
                t = time.perf_counter(); await asyncio.sleep(0.05)
                r = int((time.perf_counter() - t - 0.05) * 1000); q["boucle_max"] = max(q["boucle_max"], r)
                if q["iter"] != dernier: dernier, t_avance = q["iter"], time.monotonic()
                elif time.monotonic() - t_avance > 2 and self.en_flux:   # la radio n'avance plus : debit trop haut
                    asyncio.get_running_loop().create_task(self._saturee()); return
                if time.monotonic() - t_radio < 30: continue
                t_radio = time.monotonic()
                for stream, e, _ in sorties:                     # pertes radio par ecouteur (LE Read ISO Link Quality)
                    try:
                        ev = await self.mux.commande(0x2075, struct.pack("<H", stream.iso_link.handle))
                        if ev[6] != 0: continue
                        v = struct.unpack_from("<7I", ev, 9); d = [x - y for x, y in zip(v, avant.get(e.nom, v))]; avant[e.nom] = v
                        if d[0] or d[1] or d[5]: log.info("radio %s : non acquittes %d, jetes %d, au dernier essai %d, retransmis %d, crc %d, micro non recus %d",
                                 "gauche" if e.voie == 0 else "droite" if e.voie == 1 else e.nom, d[0], d[1], d[2], d[3], d[4], d[5])
                    except Exception as x:
                        log.info("qualite radio illisible : %s %s", type(x).__name__, x)
        ts = asyncio.create_task(sonde())
        try: await self._pomper(sorties, q, joue, t_bilan)
        finally: ts.cancel()

    async def _pomper(self, sorties, q, joue, t_bilan):
        while True:
            while self.modifs:                                   # ajout / retrait a chaud, entre deux blocs
                op, x = self.modifs.pop(0)
                if op == "+": sorties.append(x)
                else: sorties[:] = [t for t in sorties if t[1] is not x]
            n = len(self.son)
            if not joue and n >= CIBLE:
                joue = True; plancher, compte, sens = 10 ** 9, 0, 0
                if n > 2 * CIBLE: del self.son[:n - CIBLE]; n = CIBLE   # surplus du depart : on joue au plus tot
            if joue:                                             # le point bas de chaque seconde pilote la correction
                plancher = min(plancher, n); compte += 1
                if compte == 100:
                    if plancher > CIBLE + 3 * BLOC:              # gros surplus (Windows a livre d'un coup) : on le coupe une fois
                        del self.son[:plancher - CIBLE]; n = len(self.son); q["retire"] += 1; sens = 0
                    else:                                        # derive lente : correction douce, avec marge pour ne pas osciller
                        sens = -1 if plancher > CIBLE + BLOC else 1 if plancher < BLOC // 2 else 0
                    plancher, compte = 10 ** 9, 0
            if joue and n >= BLOC:
                if sens < 0 and n > BLOC + 4:                    # Windows va un peu plus vite : un echantillon en moins
                    d = etirer(bytes(self.son[:BLOC + 4])); del self.son[:BLOC + 4]; q["retire"] += 1
                elif sens > 0:                                   # un peu plus lent : un echantillon double
                    d = etirer(bytes(self.son[:BLOC - 4])); del self.son[:BLOC - 4]; q["ajoute"] += 1
                else:
                    d = bytes(self.son[:BLOC]); del self.son[:BLOC]
                self.stats["blocs_son"] += 1
                q["niv_min"] = min(q["niv_min"], n); q["niv_max"] = max(q["niv_max"], n)
            else:
                if joue: q["trous"] += 1; joue = False            # reserve vide : on se tait et on la reconstitue
                d = bytes(BLOC); self.stats["manques_son"] += 1
            st = array("h"); st.frombytes(d)
            sdus = []
            for stream, e, enc in sorties:
                if e.voie in (0, 1): ch = st[e.voie::2]
                else: g, r = st[0::2], st[1::2]; ch = array("h", ((a + b) >> 1 for a, b in zip(g, r)))
                sdus.append(enc.encode(reechantillonner(ch.tobytes(), SON_HZ, e.sink[1]), e.sink[3], bit_depth=16))
            q["iter"] += 1
            t_att = time.perf_counter()
            for stream, _, _ in sorties: await stream._semaphore.acquire()     # place pour tous d'abord...
            att = int((time.perf_counter() - t_att) * 1000); q["attente_max"] = max(q["attente_max"], att)
            if att > 25: q["attentes_longues"] += 1
            for (stream, _, _), sdu in zip(sorties, sdus):                      # ...puis gauche et droite ensemble
                try: stream.iso_link.write(sdu); stream._thresholds.append(stream.data_packet_queue.queued)
                except Exception: pass                                           # oreille partie : retiree au bloc suivant
            if time.monotonic() - t_bilan > 30:
                if q["trous"] or q["coupes"] or q["iter"] < 2900:       # rien a dire quand tout va bien (100 blocs/s)
                    dec = ""
                    log.info("son : trous %d, coupes %d, rattrapages +%d/-%d, reserve %d a %d ms, arrivees : ecart max %d ms, lot max %d ms, attente puce max %d ms (%d > 25 ms), retard boucle max %d ms, recu %.1f s / envoye %.1f s en %.1f s%s",
                             q["trous"], q["coupes"], q["ajoute"], q["retire"], (q["niv_min"] if q["niv_max"] else 0) // (BLOC // 10),
                             q["niv_max"] // (BLOC // 10), q["ecart_max"], q["lot_max"], q["attente_max"], q["attentes_longues"], q["boucle_max"], q["recu"] / (BLOC * 100), q["iter"] / 100, time.monotonic() - t_bilan, dec)
                t_arr = q["t_arr"]; q.clear(); q["niv_min"] = 10 ** 9; q["t_arr"] = t_arr; t_bilan = time.monotonic()

    async def _a_chaud(self):
        """Une oreille arrive ou part pendant le son : ajout ou retrait sans couper l'autre. Faux si impossible
        (il faut alors tout redemarrer)."""
        if not self.chaud: return False
        partis = [e for e in self.flux_ecs if e not in self.ecs]
        venus = [e for e in self.ecs if e not in self.flux_ecs and e.sink]
        restants = [e for e in self.flux_ecs if e in self.ecs]
        if not restants or any(e.source and e.etats.get(e.source[0]) == 4 for e in partis):
            return False                                         # plus personne, ou l'oreille du micro est partie
        if any(e.voie not in (0, 1) or any(x.voie == e.voie for x in restants) for e in venus):
            return False
        for e in partis:
            self.flux_ecs.remove(e); self.modifs.append(("-", e))
            for stream, x, _ in self.sorties:                    # la pompe attend peut-etre ce lien mort : on la debloque
                if x is e:
                    for _ in range(4): stream._semaphore.release()
            mort = self.liens_voie.pop(e, None)
            if mort in self.liens: self.liens.remove(mort)
            log.info("%s retire a chaud", e.nom)
        for e in venus:
            t0 = time.perf_counter()
            try: await self._ajouter(e)
            except Exception as x:
                log.info("%s : ajout a chaud impossible (%s %s), on redemarre", e.nom, type(x).__name__, x)
                return False
            log.info("%s ajoute a chaud en %.2f s : %d ecouteur(s)", e.nom, time.perf_counter() - t0, len(self.flux_ecs))
        return True

    async def _ajouter(self, e):
        octets = self.flux_ecs[0].sink[3]
        e.sink = e.sink[:3] + (max(min(octets, e.oct_max), e.oct_min),)
        aid, hz, code, o = e.sink
        cfg = ltv_config(code, o, e.alloc_son)
        await e.cp(bytes([0x01, 1, aid, 0x02, 0x02, 0x06, 0, 0, 0, 0, len(cfg)]) + cfg); await e.attendre(aid, 1)
        pd = max(e.pref(aid, "pdmin", 40000), 40000); pd = min(pd, e.pref(aid, "pdmax", pd) or pd)
        await e.cp(bytes([0x02, 1, aid, CIG, e.voie]) + (10000).to_bytes(3, "little") + bytes([0, 0x02]) + struct.pack("<H", o) +
                   bytes([e.pref(aid, "rtn", 2)]) + struct.pack("<H", self.lat) + pd.to_bytes(3, "little"))
        await e.attendre(aid, 2)
        contexte = REGLAGES[REGLAGE[0]][1]
        meta = bytes([3, 0x02]) + struct.pack("<H", contexte) + bytes([2, 0x05, 1])
        await e.cp(bytes([0x03, 1, aid, len(meta)]) + meta); await e.attendre(aid, 3)
        (lien,) = await self.dev.create_cis([(self.poignees[e.voie], e.c)])
        await lien.setup_data_path(direction=lien.Direction.HOST_TO_CONTROLLER)
        await e.attendre(aid, 4)
        self.liens.append(lien); self.liens_voie[e] = lien; self.flux_ecs.append(e)
        self.modifs.append(("+", (IsoPacketStream(lien, AVANCE), e, lc3.Encoder(10000, e.sink[1], libpath=self.lc3dll))))

    async def arreter(self):
        if not self.en_flux and not self.liens: return
        self.en_flux = False
        if self.pompe_tache: self.pompe_tache.cancel(); self.pompe_tache = None
        for e in self.flux_ecs:
            if e not in self.ecs: continue
            ops = [e.sink] + ([e.source] if e.source and e.etats.get(e.source[0]) in (3, 4) else [])
            try:
                await e.cp(bytes([0x05, len(ops)] + [x[0] for x in ops]))
                if len(ops) > 1:
                    await e.attendre(ops[1][0], 5, 2); await e.cp(bytes([0x06, 1, ops[1][0]]))
                await e.cp(bytes([0x08, len(ops)] + [x[0] for x in ops]))
            except Exception as x: log.info("%s : arret %s", e.nom, type(x).__name__)
        for lien in self.liens:
            try: await asyncio.wait_for(lien.disconnect(), 2)
            except Exception: pass
        self.liens = []
        try: await self.dev.send_command(hci.HCI_LE_Remove_CIG_Command(cig_id=CIG))
        except Exception: pass
        n = self.stats["blocs_son"] + self.stats["manques_son"] - getattr(self, "n0", 0)
        log.info("flux arrete (%s), cadence %.0f blocs/s", self.stats, n / max(0.1, time.perf_counter() - getattr(self, "t_flux", 0)))
