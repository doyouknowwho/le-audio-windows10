"""Lien Bluetooth classique des Buds : c'est par lui qu'arrivent les gestes de la tige.

Releve sur un telephone en LE Audio : le son passe en LE, mais l'ecouteur principal ouvre en plus
un lien classique (A2DP sans flux, AVRCP), et chaque pincement y arrive en commande AVRCP « PASS THROUGH »
(lecture, pause, suivant, precedent). Jamais par le service media LE (MCP).
On sert donc ce lien nous-memes (pas Windows) : annuaire SDP, A2DP « source » muette, AVRCP cible.
Chaque commande devient aussitot une touche multimedia du clavier virtuel (commandes.py).
"""
import asyncio, json, logging, os, time
from bumble import a2dp, avc, avdtp, avrcp, hci
from bumble.core import PhysicalTransport

log = logging.getLogger("lea.classique")

TOUCHES = {avc.PassThroughFrame.OperationId.PLAY: 0x01, avc.PassThroughFrame.OperationId.PAUSE: 0x01,
           avc.PassThroughFrame.OperationId.FORWARD: 0x02, avc.PassThroughFrame.OperationId.BACKWARD: 0x04,
           avc.PassThroughFrame.OperationId.STOP: 0x08}
NOMS = {0x01: "lecture/pause", 0x02: "suivant", 0x04: "precedent", 0x08: "stop"}


class Delegue(avrcp.Delegate):
    """Cible AVRCP : comme le telephone, elle annonce l'etat de lecture (les Buds choisissent lecture ou pause d'apres lui)."""
    def __init__(self, tele):
        super().__init__(supported_events=(avrcp.EventId.PLAYBACK_STATUS_CHANGED, avrcp.EventId.TRACK_CHANGED,
                                           avrcp.EventId.VOLUME_CHANGED))
        self.tele = tele
        self.playback_status = avrcp.PlayStatus.PAUSED

    async def on_key_event(self, key, pressed, data):
        bit = TOUCHES.get(key)
        if not pressed: return                                  # l'appui suffit : la touche part tout de suite
        if bit:
            self.tele.appuyer(bit); log.info("geste des Buds : %s", NOMS[bit])
        else:
            log.info("touche AVRCP non geree : %s", key)


def _sbc():
    s = a2dp.SbcMediaCodecInformation
    info = s(sampling_frequency=s.SamplingFrequency.SF_48000 | s.SamplingFrequency.SF_44100,
             channel_mode=s.ChannelMode.JOINT_STEREO | s.ChannelMode.STEREO,
             block_length=s.BlockLength.BL_16, subbands=s.Subbands.S_8,
             allocation_method=s.AllocationMethod.LOUDNESS, minimum_bitpool_value=2, maximum_bitpool_value=53)
    return avdtp.MediaCodecCapabilities(media_type=avdtp.AVDTP_AUDIO_MEDIA_TYPE,
                                        media_codec_type=a2dp.A2DP_SBC_CODEC_TYPE, media_codec_information=info)


def separer_transports(dev):
    """Bumble previent toute connexion LE en attente de n'importe quelle connexion (ou echec) classique :
    la creation LE de la souris croirait alors avoir abouti ou echoue, alors que la puce l'a toujours en cours.
    On ne laisse donc pas les evenements classiques atteindre les attentes de connect_le."""
    emit = dev.emit
    def tri(event, *args, **kw):
        if event in (dev.EVENT_CONNECTION, dev.EVENT_CONNECTION_FAILURE) and args \
                and getattr(args[0], "transport", None) == PhysicalTransport.BR_EDR:
            for f, g in list(dev._events.get(event, {}).items()):     # (rappel d'origine, rappel enveloppe par pyee)
                if "connect_le" not in getattr(f, "__qualname__", ""): dev._emit_run(g, args, kw)
            return True
        return emit(event, *args, **kw)
    dev.emit = tri


class Liaison:
    """Annuaire, A2DP muet et AVRCP sur notre pile ; connexion classique a l'ecouteur principal."""

    def __init__(self, dev, mux, tele, dossier):
        self.dev, self.mux, self.tele = dev, mux, tele
        self.f_etat = os.path.join(dossier, "classique.json")   # quelle Buds a un lien classique (adresses : jamais publiees)
        try:
            with open(self.f_etat, encoding="utf-8") as f: self.etat = json.load(f)
        except (OSError, ValueError):
            self.etat = {}
        self.en_cours = set()
        self.verrou = asyncio.Lock()
        separer_transports(dev)
        self.stats = {"liens": 0, "gestes": 0}
        dev.sdp_service_records = {
            0x00010001: a2dp.make_audio_source_service_sdp_records(0x00010001),
            0x00010002: avrcp.TargetServiceSdpRecord(0x00010002).to_service_attributes(),
            0x00010003: avrcp.ControllerServiceSdpRecord(0x00010003).to_service_attributes(),
        }
        for ident, v in self.etat.items():                  # Buds a lien classique : reservee des le depart
            if v == "oui": self.reserver(ident)                 # (elle peut appeler avant meme le LE)
        self.delegue = Delegue(tele)
        self.avrcp = avrcp.Protocol(self.delegue); self.avrcp.listen(dev)
        self.avrcp.on(self.avrcp.EVENT_START, lambda: log.info("telecommande AVRCP prete"))
        ecoute = avdtp.Listener.for_device(dev)
        ecoute.on(ecoute.EVENT_CONNECTION, lambda p: p.add_source(_sbc(), None))   # jamais de flux : le son reste en LE
        dev.on("connection", self._connexion)

    def reserver(self, ident):
        """Les evenements classiques de cette Buds vont a notre pile, plus a Windows."""
        a = hci.Address(ident.split("/")[0], hci.Address.PUBLIC_DEVICE_ADDRESS)
        self.mux.classiques.add(bytes(a))
        return a

    def _sauver(self):
        try:
            with open(self.f_etat, "w", encoding="utf-8") as f: json.dump(self.etat, f)
        except OSError: pass

    def _connexion(self, c):
        if c.transport != PhysicalTransport.BR_EDR: return
        self.stats["liens"] += 1
        log.info("lien classique ouvert (%s)", "par les Buds" if c.role == hci.Role.PERIPHERAL else "par nous")

        c.on("disconnection", lambda r: log.info("lien classique ferme (raison %s)", r))
        # Pas de veille legere (sniff) : essayee le 20/12, la droite ratait alors ses connexions LE.

    async def _veille_legere(self, c):
        """Lien de commande en veille legere (sniff), comme sur un telephone : sinon il reste actif en permanence,
        l'ecouteur passe son temps a y repondre, et son LE (annonces, connexion, son) en est fortement ralenti.
        Reveil toutes les 100 a 200 ms : un geste arrive au pire 0,2 s plus tard."""
        await asyncio.sleep(2)                                  # le temps que les Buds ouvrent AVRCP
        if c.handle is None: return
        try:
            await self.dev.send_command(hci.HCI_Write_Link_Policy_Settings_Command(connection_handle=c.handle,
                                                                                  link_policy_settings=0x0005))
            r = await self.dev.send_command(hci.HCI_Sniff_Mode_Command(connection_handle=c.handle, sniff_max_interval=0x0140,
                                                                       sniff_min_interval=0x00A0, sniff_attempt=4,
                                                                       sniff_timeout=1))
            log.info("lien classique en veille legere (%s)", getattr(r, "status", r))
        except Exception as x:
            log.info("veille legere refusee : %s %s", type(x).__name__, x)

    def lecture(self, joue):
        """Windows ouvre ou ferme le son : l'etat de lecture annonce aux Buds suit."""
        s = avrcp.PlayStatus.PLAYING if joue else avrcp.PlayStatus.PAUSED
        if s == self.delegue.playback_status: return
        self.delegue.playback_status = s
        if self.avrcp.avctp_protocol is not None:
            try: self.avrcp.notify_playback_status_changed(s)
            except Exception as x: log.debug("etat de lecture : %s", x)


    def en_le(self, ident):
        return any(c.transport == PhysicalTransport.LE and str(c.peer_address) == ident for c in self.dev.connections.values())

    ATTENTE_MAX = 8.0                                           # le son n'attend jamais plus

    def _sans_lien(self):
        return not any(c.transport == PhysicalTransport.BR_EDR for c in self.dev.connections.values())

    def _liberer(self):
        pont = getattr(self, "pont", None)
        if pont and "classique" in pont.libre: pont.libre.discard("classique"); pont.reveil.set()

    def buds_connectee(self, ident):
        """Appele quand une Buds est prete en LE : ouvre le lien classique s'il manque.

        Releve le 20/12 : une fois le son LE Audio lance, le lien de commande ne passe plus, et les Buds
        ne l'ouvrent d'elles-memes que quand ca leur chante (0 a 30 s). Donc, a la premiere connexion,
        le son attend que le PC les appelle, radio libre (1 a 1,5 s), 8 s au plus."""
        pont = getattr(self, "pont", None)
        if pont and not pont.en_flux and len(pont.ecs) <= 1 and "classique" not in pont.libre \
                and any(v == "oui" for v in self.etat.values()) and self._sans_lien():
            pont.libre.add("classique")
            asyncio.get_running_loop().call_later(self.ATTENTE_MAX, self._liberer)
        if not ident.endswith("/P") or self.etat.get(ident) == "non" or ident in self.en_cours: return
        a = self.reserver(ident)
        asyncio.create_task(self._ouvrir(ident, a))

    async def _ouvrir(self, ident, a):
        self.en_cours.add(ident)
        pont = getattr(self, "pont", None)
        try:
            for _ in range(5):                                  # 0,5 s : les Buds appellent peut-etre elles-memes
                await asyncio.sleep(0.1)
                if self.dev.find_connection_by_bd_addr(a, transport=PhysicalTransport.BR_EDR): return
            for _ in range(30):                                 # l'autre ecouteur finit sa connexion LE
                if not (pont and pont.en_cours): break
                await asyncio.sleep(0.1)
            if self.en_le(ident) and (pont is None or not pont.en_flux):
                if await self._essai(ident, a, attente=4) or self.etat.get(ident) == "non": return
            self._liberer()
            # Rate (programme redemarre : les Buds ne repondent pas tout de suite). On reessaie aux moments calmes
            # (ni son, ni connexion LE) : meme sans gestes, ce lien fait que les Buds le rouvriront elles-memes
            # a la prochaine sortie de boite.
            for _ in range(4):
                await asyncio.sleep(20)
                for _ in range(600):                            # 5 min au plus a attendre un moment calme
                    if not self.en_le(ident) or not self._sans_lien(): return
                    if not (pont and (pont.en_flux or pont.en_cours)): break
                    await asyncio.sleep(0.5)
                else: return
                if await self._essai(ident, a) or self.etat.get(ident) == "non": return
        finally:
            self.en_cours.discard(ident)
            self._liberer()

    async def _essai(self, ident, a, attente=6):
        """Une tentative ; vrai si le lien est pret (ou deja la)."""
        try:
            async with self.verrou:                             # la puce n'appelle qu'un appareil classique a la fois
                if self.dev.find_connection_by_bd_addr(a, transport=PhysicalTransport.BR_EDR): return True
                t = time.monotonic()
                try:                                            # delai gere par Bumble : il annule l'appel a l'expiration
                    c = await self.dev.connect(a, transport=PhysicalTransport.BR_EDR, timeout=attente)
                except Exception as x:
                    log.info("lien classique impossible avec une Buds : %s %s", type(x).__name__, x)
                    if self.etat.get(ident) != "oui":           # jamais reussi 3 fois : ecouteur sans classique, on ne l'appelle plus
                        n = self.etat.get(ident, 0) + 1
                        self.etat[ident] = "non" if n >= 3 else n; self._sauver()
                        if n >= 3: self.mux.classiques.discard(bytes(a))
                    return False
            await c.authenticate(); await c.encrypt()
            log.info("lien classique pret en %.1f s", time.monotonic() - t)
            if self.etat.get(ident) != "oui": self.etat[ident] = "oui"; self._sauver()
            asyncio.create_task(self._avrcp_sinon(c))
            return True
        except Exception as x:
            log.info("lien classique : %s %s", type(x).__name__, x)
            return False

    async def _avrcp_sinon(self, c):
        # Lien ouvert par nous (releve le 20/12) : tout s'echange, mais les Buds n'y envoient pas leurs gestes,
        # et la puce refuse de leur en ceder la direction (ROLE_CHANGE_NOT_ALLOWED). Il sert quand meme : un
        # lien present a la mise en boite fait que les Buds le rouvrent ELLES-MEMES a la sortie suivante, des
        # la sortie de boite, et ce lien-la transmet les gestes.
        for _ in range(60):                                     # les Buds ouvrent d'habitude AVRCP elles-memes
            if self.avrcp.avctp_protocol is not None or c.handle is None: break
            await asyncio.sleep(0.1)
        if self.avrcp.avctp_protocol is None and c.handle is not None:
            log.info("AVRCP ouvert par nous")
            try: await self.avrcp.connect(c)
            except Exception as x:
                if self.avrcp.avctp_protocol is None: log.info("AVRCP non ouvert : %s", type(x).__name__)
