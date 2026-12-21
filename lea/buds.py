# Les Buds en LE Audio : connexion, preparation, flux son + micro, et pont avec le casque USB virtuel.
import asyncio
import collections, json, logging, os, struct, time
from bumble import gatt
from array import array
from bumble import hci
from bumble.core import PhysicalTransport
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

    async def lire_volume(self, peer):
        """Volume interne de l'ecouteur (service de volume, VCS) : s'il differe entre les deux oreilles, le son penche."""
        try:
            await asyncio.sleep(3)
            svs = await peer.discover_services([gatt.UUID("1844")])
            if not svs: log.info("%s : pas de service de volume", self.nom); return
            chs = await peer.discover_characteristics(uuids=[gatt.UUID("2B7D")], service=svs[0])
            v = bytes(await chs[0].read_value())
            self.volume = v[0]
            log.info("%s : volume interne %d/255, muet %d", self.nom, v[0], v[1])
        except Exception as x: log.info("%s : volume illisible (%s %s)", self.nom, type(x).__name__, x)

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
        try:                                             # capacites : 2 canaux dans un meme lien (son des deux cotes a une oreille) ?
            log.info("%s : emplacements son %#x micro %#x, canaux %s, trames par paquet %s", self.nom, self.alloc_son, self.alloc_mic,
                     sorted({n for p in sink_pac for n in p.codec_specific_capabilities.supported_audio_channel_count}),
                     max((p.codec_specific_capabilities.supported_max_codec_frames_per_sdu for p in sink_pac), default=None))
        except Exception as x: log.info("%s : capacites illisibles (%s)", self.nom, x)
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
        asyncio.ensure_future(self.lire_volume(peer))
        log.info("%s pret : son %s, micro %s, voie %s (chiffrement %.1f s, decouverte %.1f s, lectures %.1f s, intervalle %.2f ms)",
                 self.nom, self.sink, self.source, self.voie, t1 - t0, t2 - t1, time.monotonic() - t2,
                 getattr(getattr(c, "parameters", None), "connection_interval", 0))


REGLAGE_DECALAGE = os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "LE Audio", "decalage.txt")


def lire_decalage():
    """Decalage gauche/droite choisi a l'oreille (outils/decalage) : ms, positif = droite retardee."""
    try:
        with open(REGLAGE_DECALAGE, encoding="ascii") as f: return max(-60.0, min(60.0, float(f.read().strip() or 0)))
    except (OSError, ValueError): return 0.0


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
        self.decalage = lire_decalage(); self.ligne = (0, array("h"))   # retard d'une oreille, en echantillons
        self.coupures = {}              # derniere coupure du son pour connecter chaque oreille
        self.ajout_apres = {}; self.echecs_flux = 0
        dev.on("connection", self._surveiller_liaison)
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
            if adt in (2, 3):                                                     # resolue par la puce (liste de resolution)
                ident = getattr(self, "identites", {}).get(str(hci.Address(bytes(adr), adt - 2)))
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

    async def _chercher_autre(self):
        """Une oreille joue seule depuis 3 s : l'autre ne s'annonce souvent plus tant que le son tourne (vu le 20/12 :
        21 a 46 s de silence). Une fois par arrivee, on coupe le son jusqu'a 6 s pour lui laisser la place."""
        if len(self.ecs) != 1 or not self.en_flux or self.libre or self.en_cours: return
        t = getattr(self, "t_connexion", 0)
        if not 3 <= time.monotonic() - t <= 20 or getattr(self, "autre_tente", None) == t: return   # seulement a l arrivee
        self.autre_tente = t
        self.libre.add("autre"); self.reveil.set(); t0 = time.monotonic(); trouvee = False
        try:
            while time.monotonic() - t0 < 6 and len(self.ecs) == 1:
                vus = await self.chercher(2.0)
                neufs = {i: a for i, a in vus.items() if i not in {str(e.c.peer_address) for e in self.ecs}}
                if neufs:
                    trouvee = True
                    log.info("autre oreille vue %.1f s apres la coupure du son", time.monotonic() - t0)
                    await asyncio.gather(*(self.connecter(i, a) for i, a in neufs.items()))
                    break
            if not trouvee: log.info("autre oreille pas vue en %.0f s son coupe : on remet le son", time.monotonic() - t0)
        finally:
            self.libre.discard("autre"); self.reveil.set()

    def _buds_connues(self):
        """Adresses fixes des Buds deja connectees en LE Audio (pas la souris : sa cle reste hors de la puce)."""
        if not hasattr(self, "connues"):
            try:
                with open(os.path.join(os.environ.get("LEA_DONNEES", "."), "buds_connues.json"), encoding="utf-8") as f: self.connues = set(json.load(f))
            except (OSError, ValueError): self.connues = set()
        return self.connues

    def _noter_buds(self, ident):
        if ident in self._buds_connues(): return
        self.connues.add(ident); self.a_regler = True                    # liste de la puce a mettre a jour (entre deux recherches)
        try:
            with open(os.path.join(os.environ.get("LEA_DONNEES", "."), "buds_connues.json"), "w", encoding="utf-8") as f: json.dump(sorted(self.connues), f)
        except OSError: pass

    def _cible(self, ident):
        """Adresse fixe de la Buds, si la puce resout seule ses adresses changeantes (sinon None)."""
        a = getattr(self, "identites", {}).get(ident) if getattr(self, "resolution", False) else None
        return hci.Address(bytes(a), 2 if a.is_public else 3) if a is not None else None

    async def regler_resolution(self):
        """Comme le telephone : la puce connait les cles des Buds et reconnait seule leurs adresses."""
        res = self.dev.address_resolver; connues = self._buds_connues()
        cles = [(k, a) for k, a in (res.resolving_keys if res else []) if str(hci.Address(bytes(a), 0 if a.is_public else 1)) in connues]
        self.identites = {str(hci.Address(bytes(a), 0 if a.is_public else 1)): a for _, a in cles}
        self.resolution = False
        if not cles: return
        v = self.verrou_creation
        v.attente += 1; v.prioritaire.set()
        try: await v.acquire()
        finally:
            v.attente -= 1
            if not v.attente: v.prioritaire.clear()
        try: self.resolution = await self.mux.regler_resolution([(bytes(k), bytes(a), 0 if a.is_public else 1) for k, a in cles])
        except Exception as x: log.info("resolution par la puce impossible : %s %s", type(x).__name__, x)
        finally: v.release()
        log.info("resolution d'adresses par la puce : %s (%d appareil(s))", "oui" if self.resolution else "non", len(cles))

    def sortie_de_boite(self, appelant=None):
        """La Buds principale vient d'appeler le PC (lien classique) : comme le telephone, on se connecte tout de
        suite aux deux en LE, a leur adresse fixe, sans recherche (vu le 21/12 : gauche et droite connectees 1,1 et
        1,5 s apres l'appel, grace a un appel cible tres bref des Buds)."""
        if not getattr(self, "resolution", False): return
        self.t_appel = time.monotonic()
        deja = {str(e.c.peer_address) for e in self.ecs} | set(self.en_cours)
        manquent = sorted((i for i in self.identites if i not in deja), key=lambda i: i != appelant)
        if not manquent: return
        log.info("appel des Buds : connexion directe a %d oreille(s), sans recherche", len(manquent))
        for i in manquent: asyncio.ensure_future(self.connecter(i, self._cible(i)))

    async def connecter(self, ident, adr, forcer_coupure=False):
        if ident in self.en_cours or any(str(e.c.peer_address) == ident for e in self.ecs): return
        rate = time.monotonic() - self.rates.get(ident, -1e9) < 60
        self.en_cours.add(ident); self.t_cours[ident] = time.monotonic()
        asyncio.get_running_loop().call_later(2.6, self.reveil.set)
        # Radio libre (son coupe) le temps de la connexion : bien plus rapide. Mais si le son joue deja dans l'autre
        # oreille, on essaie d'abord sans le couper (ajout a chaud). Si cet essai a echoue, on coupe le temps de la
        # connexion : pendant le son, la radio rate parfois toutes ses tentatives (vu le 20/12, gauche absente 1 min).
        # Une coupure par minute au plus pour une meme oreille : sinon, si elle refuse toutes les connexions, le son
        # de l'autre est coupe toutes les 10 s (vu le 20/12).
        couper = self.en_flux and (forcer_coupure or rate and time.monotonic() - self.coupures.get(ident, -1e9) > 60)
        if couper: self.coupures[ident] = time.monotonic()
        if not rate and not self.en_flux or couper:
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
                    # Pendant le son de l'autre oreille, la radio a peu de place : un essai court (2,5 s), et s'il rate,
                    # le suivant se fait son coupe (une fois par minute au plus). Vu le 20/12 : 5 s d'essai pour rien.
                    delai = 2.5 if self.en_flux and ident not in self.libre else 5
                    cible = self._cible(ident) or adr
                    offload = self.dev.address_resolution_offload
                    self.dev.address_resolution_offload = offload or cible.is_resolved   # pas de recherche par Bumble
                    try: c = await asyncio.wait_for(self.dev.connect(cible, timeout=delai, connection_parameters_preferences=PARAMS_RAPIDES), 10)
                    finally: self.dev.address_resolution_offload = offload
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
            self.ecs.append(e); self.t_connexion = time.monotonic(); self._noter_buds(ident)
            t_appel = getattr(self, "t_appel", None)
            log.info("connecte : %s (%d ecouteur(s))%s", ident, len(self.ecs),
                     " %.1f s apres l'appel des Buds" % (self.t_connexion - t_appel) if t_appel and self.t_connexion - t_appel < 30 else "")
            if len(self.ecs) == 1 and not self.en_flux:  # sortie de boite, premiere oreille : l'autre ne s'annonce pas tant que le son
                self.autre_tente = self.t_connexion      # joue dans une seule (vu le 21/12 : vue 2,8 s apres la coupure, jamais avant).
                jeton = self.t_premiere = self.t_connexion; self.libre.add("attente")   # Donc pas de son tout de suite : 4 s au plus, radio libre.
                def fin_attente():
                    if getattr(self, "t_connexion", None) == jeton or len(self.ecs) != 1:
                        if "attente" in self.libre: log.info("autre oreille pas venue en 4 s : son dans une seule")
                        self.libre.discard("attente"); self.reveil.set()
                asyncio.get_running_loop().call_later(4.0, fin_attente)
            elif len(self.ecs) == 2 and "attente" in self.libre:
                log.info("autre oreille arrivee %.1f s apres la premiere, son pour les deux", time.monotonic() - self.t_premiere)
                self.libre.discard("attente")
            self.sur_presence(True); self.reveil.set()
            if self.sur_connexion: self.sur_connexion(ident)
        except (Exception, asyncio.CancelledError) as x:
            if isinstance(x, asyncio.CancelledError) and asyncio.current_task().cancelling(): raise
            log.info("connexion %s impossible : %s %s", ident, type(x).__name__, x); self.rates[ident] = time.monotonic()
            essai_court = type(x).__name__ == "TimeoutError" and ident not in self.libre and self.en_flux and not rate
            if essai_court:                              # essai court rate pendant le son : on recommence aussitot, son coupe
                log.info("%s : nouvel essai tout de suite, son coupe", ident)
                asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.connecter(ident, adr, forcer_coupure=True)))
        finally:
            self.en_cours.discard(ident); self.libre.discard(ident); self.reveil.set()

    def _surveiller_liaison(self, c):
        """Une liaison LE avec une Buds qui aboutit apres que notre tentative a expire reste ouverte sans servir :
        l'ecouteur y est accroche et refuse les suivantes. Au bout de 8 s, si personne ne l'utilise, on la coupe."""
        if c.transport != PhysicalTransport.LE: return
        async def verifier():
            await asyncio.sleep(8)
            ident = str(c.peer_address)
            if c.handle is None or c.handle not in self.dev.connections: return
            if ident not in self.t_cours or ident in self.en_cours or any(e.c is c for e in self.ecs): return
            log.info("%s : liaison ouverte sans servir (tentative expiree) : coupee", ident)
            try: await asyncio.wait_for(c.disconnect(), 3)
            except Exception as x: log.info("%s : coupure impossible (%s)", ident, type(x).__name__)
        asyncio.get_running_loop().create_task(verifier())

    def _perdu(self, e, raison):
        if e in self.ecs: self.ecs.remove(e)
        log.info("deconnecte : %s (raison %s), reste %d", e.nom, raison, len(self.ecs))
        if not self.ecs: self.sur_presence(False, raison in (19, "rangee"))   # rangees (les Buds raccrochent) : son rendu au PC aussitot
        self.t_perte = time.monotonic(); self.autre_tente = getattr(self, "t_connexion", None)   # une perte n'est pas une arrivee
        if raison == 19 and self.ecs:                    # l'une raccroche (rangee) : l'autre aussi, d'habitude ; sinon on verifie
            asyncio.get_running_loop().call_later(0.8, lambda: asyncio.ensure_future(self._verifier_restants()))
        self.reveil.set(); self.perte.set()

    async def veiller(self):
        """Ne meurt jamais : vu le 20/12, une annulation parasite (ecouteur range pendant sa mise en route) a tue
        la recherche, et plus aucune Buds ne revenait jusqu'au redemarrage."""
        while True:
            try: await self._veiller()
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling(): raise
                log.warning("recherche : annulation parasite, on reprend")
            except BaseException as x:
                log.exception("recherche tombee (%s), on reprend", type(x).__name__)
            await asyncio.sleep(0.5)

    async def _veiller(self):
        """Garde les Buds connectees : courtes recherches, plus espacees quand rien n'est trouve."""
        pause = 5
        if not hasattr(self, "resolution"): await self.regler_resolution()
        while True:
            if getattr(self, "a_regler", False):
                self.a_regler = False; await self.regler_resolution()
            if len(self.ecs) < 2:
                try:
                    self.t_recherche = time.monotonic()
                    vus = await self.chercher(2.0)
                    await asyncio.gather(*(self.connecter(ident, adr) for ident, adr in vus.items()))
                except Exception as x:
                    log.warning("recherche : %s %s", type(x).__name__, x)
                await self._chercher_autre()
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
                self.echecs_flux += 1
                etat_puce = isinstance(x, hci.HCI_Error) and getattr(x, "error_code", None) == hci.HCI_COMMAND_DISALLOWED_ERROR
                if isinstance(x, hci.HCI_Error) and not etat_puce:   # vrai refus radio : debit plus bas
                    baisser_reglage(); log.info("reglage suivant : %d kbit/s, %s", REGLAGES[REGLAGE[0]][0] * 8 // 10, NOMS_CONTEXTE[REGLAGES[REGLAGE[0]][1]])
                if self.echecs_flux >= 3:                        # la puce garde un groupe de flux coince : seule la
                    self.echecs_flux = 0                         # coupure des liaisons le libere (les Buds reviennent seules)
                    log.info("flux bloque : on coupe les liaisons des Buds pour tout remettre a zero")
                    for e in list(self.ecs):
                        try: await asyncio.wait_for(e.c.disconnect(), 3)
                        except Exception: pass
                try: await self.arreter()
                except Exception: pass
                await self.liberer()                             # ASE remis a zero, sinon tout redemarrage echoue
                await asyncio.sleep(1); self.reveil.set()

    def _guetter_accuses(self):
        """Note l'heure a laquelle la puce rend chaque bloc envoye, par oreille. Un bloc est rendu juste apres le tour
        radio qui l'a emporte : on voit donc dans quel tour chaque oreille recoit chaque bloc."""
        fq = self.dev.host.iso_packet_queue
        if fq is None or getattr(fq, "lea_guette", False): return
        orig = fq.on_packets_completed
        def rendu(count, handle):
            t = time.perf_counter(); f = self.ecrits.get(handle)
            if f is not None:
                ph = self.phases.setdefault(handle, collections.deque(maxlen=300))
                for _ in range(count):
                    if not f: break
                    gi = f.popleft()
                    if gi is not None and gi >= self.align_depuis: ph.append(t - gi * 0.010)
            return orig(count, handle)
        fq.on_packets_completed = rendu; fq.lea_guette = True

    def _remesurer(self):
        """Repart de zero apres un changement : les blocs deja partis dans la puce (ancien calage) sont ignores."""
        for ph in self.phases.values(): ph.clear()
        self.ecart_vu = None; self.align_depuis = self.n_sdu + AVANCE + 3

    def _verifier_alignement(self):
        """Ecart de tour radio entre gauche et droite pour un meme bloc. Les oreilles jouent chaque bloc au moment
        de son tour : si l'une recoit le bloc n un tour apres l'autre, elle joue 10 ms en retard, et ca reste
        (arrive quand gauche et droite tombent de part et d'autre d'un tour). Corrige en donnant un bloc de plus
        a l'oreille en avance."""
        par_voie = {e.voie: stream.iso_link.handle for stream, e, _ in self.sorties if e.voie in (0, 1)}
        if len(par_voie) != 2: return
        g, d = (self.phases.get(par_voie[v]) for v in (0, 1))
        if not g or not d or len(g) < 40 or len(d) < 40: return   # 0,4 s de blocs par oreille
        ecart = (min(d) - min(g)) * 1000                         # ms : positif = droite recoit plus tard
        tours = round(ecart / 10)
        if tours != self.ecart_vu: log.info("alignement gauche/droite : %+.1f ms (%+d tour(s))", ecart, tours)
        if any(self.ajouts.values()): return                     # correction en cours
        if tours and tours == self.ecart_vu and abs(tours) <= 6 and self.n_realign < 4:   # garde-fou : 4 au plus par flux
            h = par_voie[0] if tours > 0 else par_voie[1]
            self.ajouts[h] = self.ajouts.get(h, 0) + abs(tours)
            log.info("realignement : %d bloc(s) de plus a %s", abs(tours), "gauche" if tours > 0 else "droite"); self.n_realign += 1
            self._remesurer()
            tours = None
        self.ecart_vu = tours

    def _decaler(self, st):
        """Retarde une oreille de quelques echantillons (ligne a retard) : compense un ecart gauche/droite."""
        k = int(round(self.decalage * SON_HZ / 1000))
        if k != self.ligne[0]: self.ligne = (k, array("h", bytes(2 * abs(k))))
        if not k: return st
        voie = 1 if k > 0 else 0
        x = self.ligne[1] + st[voie::2]; n = len(st) // 2
        st[voie::2] = x[:n]; self.ligne = (k, x[n:])
        return st

    async def _repond(self, e, delai=2):
        try: await asyncio.wait_for(e.ascs.ase_control_point.read_value(), delai); return True
        except asyncio.TimeoutError: return False
        except Exception: return True                            # une erreur ATT est une reponse : il est la

    async def _verifier_restants(self):
        """Une oreille vient d'etre rangee. Le telephone voit les deux raccrocher ensemble ; chez nous, parfois la gauche
        garde sa liaison dans la boite sans plus repondre (vu le 21/12 : son reste sur les Buds 30 s et plus). Une
        oreille encore portee repond tout de suite : une muette est rangee aussi, on la lache."""
        for e in list(self.ecs):
            if not await self._repond(e, 1.5) and e in self.ecs:
                log.info("%s ne repond plus apres le rangement de l'autre : rangee aussi, on la lache", e.nom)
                self._perdu(e, "rangee")
                asyncio.get_running_loop().create_task(self._couper(e))

    async def _calage(self):
        """Le son n'avance plus. Le plus souvent un ecouteur range dans la boite garde sa liaison mais ne repond plus
        (vu le 20/12, jusqu'a 70 s : le son restait sur les Buds). On interroge chaque ecouteur ; un muet est lache
        comme s'il s'etait deconnecte. Sinon, c'est la radio qui sature : debit plus bas."""
        muets = [e for e, ok in zip(list(self.flux_ecs), await asyncio.gather(*(self._repond(e) for e in list(self.flux_ecs)))) if not ok and e in self.ecs]
        if not muets: return await self._saturee()
        for e in muets:
            log.info("%s ne repond plus (range dans la boite ?) : lache", e.nom)
            self._perdu(e, "muet")
            asyncio.get_running_loop().create_task(self._couper(e))

    async def _sans_creation(self, coro):
        """Execute coro initiateur LE libre : la souris cede la place, l'attente de fond de Windows est annulee."""
        v = self.verrou_creation
        v.attente += 1; v.prioritaire.set()
        try: await v.acquire()
        finally:
            v.attente -= 1
            if not v.attente: v.prioritaire.clear()
        try:
            await self.mux.avant_creation_interne()
            try: return await coro
            finally: self.mux.fin_creation_interne()
        finally: v.release()

    async def _couper(self, e):
        """Libere l'ecouteur range : tant que sa liaison existe, il ne se re-annonce pas (jusqu'a 20 s sinon)."""
        # La puce refuse parfois (COMMAND_DISALLOWED) tant que le flux de cet ecouteur n'est pas defait : vu le 20/12,
        # la gauche rangee est restee liee 15 a 80 s, et la sortie de boite suivante ratait (oreille absente longtemps).
        # On insiste jusqu'a 30 s, en defaisant aussi son flux.
        # Cause trouvee le 20/12 : la puce refuse toute coupure tant qu'une creation de connexion LE est en attente
        # (celle de fond de Windows, ou la souris qui guette). On libere donc l'initiateur, comme pour une connexion.
        t0 = time.monotonic(); dernier = None
        for essai in range(20):
            try:
                await asyncio.wait_for(self._sans_creation(e.c.disconnect(hci.HCI_REMOTE_USER_TERMINATED_CONNECTION_ERROR)), 8)
                log.info("%s : liaison coupee en %.1f s (%d essai(s))", e.nom, time.monotonic() - t0, essai + 1); return
            except Exception as x:
                if e.c.handle is None or e.c.handle not in self.dev.connections: return
                if essai == 0:
                    log.info("%s : liaison non coupee (%s %s), on insiste", e.nom, type(x).__name__, x)
                    h = self.poignees[e.voie] if e.voie in (0, 1) and len(self.poignees or []) > e.voie else None
                    if h is not None:
                        try: await asyncio.wait_for(self.dev.send_command(hci.HCI_Disconnect_Command(connection_handle=h, reason=0x13)), 2)
                        except Exception: pass
                dernier = x
                await asyncio.sleep(1.5)
        log.info("%s : liaison toujours pas coupee apres %.0f s (%s)", e.nom, time.monotonic() - t0, dernier)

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
        # Meme delai de restitution pour les deux oreilles (exige par la norme) : chaque ecouteur annonce sa plage,
        # on prend le plus petit delai que les deux acceptent. Chacun le sien = son decale gauche-droite.
        self.pd_son = max([40000] + [e.pref(e.sink[0], "pdmin", 40000) for e in ecs])
        plafond = min([e.pref(e.sink[0], "pdmax", 0) or 10 ** 7 for e in ecs])
        if self.pd_son > plafond: log.info("delais de restitution incompatibles : %d > %d us", self.pd_son, plafond)
        for e in ecs:
            log.info("%s : delai de restitution accepte %d-%d us, choisi %d us", e.nom, e.pref(e.sink[0], "pdmin", 0),
                     e.pref(e.sink[0], "pdmax", 0), self.pd_son)
        for n, e in enumerate(ecs):
            ops = [e.sink] + ([e.source] if e is micro else [])
            pdu = bytes([0x02, len(ops)])
            for aid, hz, code, o in ops:
                pd = max(e.pref(aid, "pdmin", 40000), 40000); pd = min(pd, e.pref(aid, "pdmax", pd) or pd)
                if aid == e.sink[0]: pd = self.pd_son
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
        self.n_sdu = 0; self.ecrits = {}; self.phases = {}; self.ajouts = {}; self.ecart_vu = None; self.n_realign = 0
        self.align_depuis = AVANCE + 3
        self._guetter_accuses()
        self.pompe_tache = asyncio.create_task(self.pompe(sorties)); self.t_flux = time.perf_counter()
        self.n0 = self.stats["blocs_son"] + self.stats["manques_son"]
        self.echecs_flux = 0
        log.info("flux demarre en %.2f s : %d ecouteur(s), micro %s, son %d kbit/s par oreille, contexte %s", time.perf_counter() - t0, len(ecs),
                 micro.nom if micro else "aucun", max(e.sink[3] for e in ecs) * 8 // 10, NOMS_CONTEXTE[contexte])

    async def pompe(self, sorties):
        """Un bloc de 10 ms par intervalle radio, au rythme de la puce (accuses de paquets).
        Reserve de CIBLE avant de jouer ; l'ecart d'horloge Windows/puce est rattrape d'un echantillon a la fois."""
        joue, t_bilan = False, time.monotonic()
        q = self.qualite; q.clear(); q["niv_min"] = 10 ** 9
        async def sonde():                                       # retard de la boucle asyncio (seulement pendant le flux)
            avant, t_radio = {}, time.monotonic()
            t_reglage, m_reglage, t_align = 0, None, time.monotonic()
            dernier, t_avance = -1, time.monotonic()
            while True:
                t = time.perf_counter(); await asyncio.sleep(0.05)
                r = int((time.perf_counter() - t - 0.05) * 1000); q["boucle_max"] = max(q["boucle_max"], r)
                if time.monotonic() - t_reglage > 1:              # reglage du decalage : relu chaque seconde
                    t_reglage = time.monotonic()
                    try: m = os.stat(REGLAGE_DECALAGE).st_mtime
                    except OSError: m = 0
                    if m != m_reglage:
                        m_reglage = m; v = lire_decalage()
                        if v != self.decalage: self.decalage = v; log.info("decalage gauche/droite : %+.1f ms", v)
                if time.monotonic() - t_align > 0.5:
                    t_align = time.monotonic()
                    try: self._verifier_alignement()
                    except Exception as x: log.info("alignement : %s %s", type(x).__name__, x)
                if q["iter"] != dernier: dernier, t_avance = q["iter"], time.monotonic()
                elif time.monotonic() - t_avance > 2 and self.en_flux:   # la radio n'avance plus : ecouteur range, ou debit trop haut
                    asyncio.get_running_loop().create_task(self._calage()); return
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
        async def depart():                                      # pertes au demarrage, par oreille : un ecouteur qui rate les
            await asyncio.sleep(1.5)                             # premiers blocs pourrait jouer en avance (decalage aleatoire)
            for stream, e, _ in list(sorties):
                try:
                    ev = await self.mux.commande(0x2075, struct.pack("<H", stream.iso_link.handle))
                    if ev[6] == 0:
                        log.info("depart %s : %s", "gauche" if e.voie == 0 else "droite", dict(zip(
                            ("non_acquittes", "jetes", "dernier_essai", "retransmis", "crc", "micro_non_recus", "doublons"), struct.unpack_from("<7I", ev, 9))))
                except Exception as x: log.info("depart illisible : %s", x)
        asyncio.get_running_loop().create_task(depart())
        ts = asyncio.create_task(sonde())
        try: await self._pomper(sorties, q, joue, t_bilan)
        finally: ts.cancel()

    async def _pomper(self, sorties, q, joue, t_bilan):
        while True:
            while self.modifs:                                   # ajout / retrait a chaud, entre deux blocs
                op, x = self.modifs.pop(0)
                if op == "+":
                    # L'arrivant part avec une file vide alors que l'autre oreille a deja quelques blocs d'avance dans
                    # la puce : il recevrait chaque bloc autant de tours radio plus tot (son decale, mesure -30 ms le
                    # 20/12). Autant de blocs de silence devant lui le calent d'emblee ; la mesure corrige le reste.
                    stream, e, enc = x
                    k = max((len(self.ecrits.get(t[0].iso_link.handle, ())) for t in sorties), default=0)
                    vide = enc.encode(bytes(2 * (e.sink[1] // 100)), e.sink[3], bit_depth=16)
                    f = self.ecrits.setdefault(stream.iso_link.handle, collections.deque())
                    for _ in range(k):
                        await stream._semaphore.acquire()
                        stream.iso_link.write(vide); stream._thresholds.append(stream.data_packet_queue.queued); f.append(None)
                    log.info("%s cale d'emblee : %d bloc(s) de silence", e.nom, k)
                    sorties.append(x)
                else: sorties[:] = [t for t in sorties if t[1] is not x]
                self._remesurer()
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
            if self.decalage or self.ligne[0]: st = self._decaler(st)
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
                h = stream.iso_link.handle; f = self.ecrits.setdefault(h, collections.deque())
                try:
                    stream.iso_link.write(sdu); stream._thresholds.append(stream.data_packet_queue.queued)
                    f.append(self.n_sdu)
                except Exception: pass                                           # oreille partie : retiree au bloc suivant
            for (stream, _, _), sdu in zip(sorties, sdus):                      # oreille en avance : le meme bloc une
                h = stream.iso_link.handle                                       # 2e fois la recule de 10 ms
                if self.ajouts.get(h):
                    try:
                        await stream._semaphore.acquire()
                        stream.iso_link.write(sdu); stream._thresholds.append(stream.data_packet_queue.queued)
                        self.ecrits[h].append(None); self.ajouts[h] -= 1
                    except Exception: self.ajouts[h] = 0
            self.n_sdu += 1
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
            if time.monotonic() < self.ajout_apres.get(e, 0): continue          # echec recent : on reessaie plus tard
            t0 = time.perf_counter()
            try: await self._ajouter(e)
            except Exception as x:
                # Ne pas tout couper : l'autre oreille continue, on remet celle-ci a zero et on reessaie dans 3 s.
                # (Vu le 20/12 : un ajout rate juste apres la connexion, puis relances en boucle et qualite au plus bas.)
                log.info("%s : ajout a chaud rate (%s %s), nouvel essai dans 3 s", e.nom, type(x).__name__, x)
                await self._annuler_ajout(e)
                self.ajout_apres[e] = time.monotonic() + 3
                asyncio.get_running_loop().call_later(3.1, self.reveil.set)
                continue
            log.info("%s ajoute a chaud en %.2f s : %d ecouteur(s)", e.nom, time.perf_counter() - t0, len(self.flux_ecs))
        return True

    async def _annuler_ajout(self, e):
        try:
            if e.etats.get(e.sink[0]) not in (None, 0, 1):
                await asyncio.wait_for(e.cp(bytes([0x08, 1, e.sink[0]])), 3)
                for _ in range(20):
                    if e.etats.get(e.sink[0]) in (0, 1): break
                    await asyncio.sleep(0.1)
        except Exception: pass
        h = (self.poignees or [None, None])[e.voie] if e.voie in (0, 1) and len(self.poignees or []) > e.voie else None
        if h is not None and not any(l.handle == h for l in self.liens):
            try: await asyncio.wait_for(self.dev.send_command(hci.HCI_Disconnect_Command(connection_handle=h, reason=0x13)), 2)
            except Exception: pass

    async def _ajouter(self, e):
        octets = self.flux_ecs[0].sink[3]
        e.sink = e.sink[:3] + (max(min(octets, e.oct_max), e.oct_min),)
        aid, hz, code, o = e.sink
        cfg = ltv_config(code, o, e.alloc_son)
        await e.cp(bytes([0x01, 1, aid, 0x02, 0x02, 0x06, 0, 0, 0, 0, len(cfg)]) + cfg); await e.attendre(aid, 1)
        pd = self.pd_son                                         # celui de l'oreille en route
        log.info("%s : delai de restitution accepte %d-%d us, choisi %d us", e.nom, e.pref(aid, "pdmin", 0), e.pref(aid, "pdmax", 0), pd)
        await e.cp(bytes([0x02, 1, aid, CIG, e.voie]) + (10000).to_bytes(3, "little") + bytes([0, 0x02]) + struct.pack("<H", o) +
                   bytes([e.pref(aid, "rtn", 2)]) + struct.pack("<H", self.lat) + pd.to_bytes(3, "little"))
        await e.attendre(aid, 2)
        contexte = REGLAGES[REGLAGE[0]][1]
        meta = bytes([3, 0x02]) + struct.pack("<H", contexte) + bytes([2, 0x05, 1])
        await e.cp(bytes([0x03, 1, aid, len(meta)]) + meta); await e.attendre(aid, 3)
        # Bumble oublie le CIS d'une voie deja etablie une fois (retire de _pending_cis) : apres une perte radio, la
        # remise de l'oreille echouait en boucle (KeyError, vu le 21/12). On le lui rappelle.
        self.dev._pending_cis.setdefault(self.poignees[e.voie], (e.voie, CIG))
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
