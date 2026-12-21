# LE Audio maison : programme principal.
# La puce Intel est pilotee ici (WinUSB) et partagee :
#  - Windows y garde son Bluetooth normal par une puce USB virtuelle (souris, enceintes, page Bluetooth) ;
#  - nos Buds y passent en LE Audio, et apparaissent dans Windows comme un casque USB « Buds3 Pro ».
import asyncio, logging, logging.handlers, os, signal, sys, time
ICI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ICI); sys.path.insert(0, os.path.join(ICI, "lc3"))
os.environ["BUMBLE_INTEL_FIRMWARE_DIR"] = os.path.join(ICI, "firmware")
DONNEES = os.environ.get("LEA_DONNEES", ICI)      # cles, identite et journal (installe : C:\\ProgramData\\LE Audio maison)

from bumble.transport import open_transport
from bumble.host import Host
from bumble.device import Device, DeviceConfiguration
from bumble.keys import JsonKeyStore
from bumble.pairing import PairingConfig, PairingDelegate
from bumble import hci
from lea.multiplexeur import Multiplexeur, TransportInterne
from lea.usbip import Serveur, PuceUSBIP, CasqueUSBIP
from lea.buds import Pont, SON_HZ, MIC_HZ
from lea.souris import Relais, appareils_hid, cles_windows, caler_intervalles
caler_intervalles()

JOURNAL = os.environ.get("LEA_JOURNAL", os.path.join(DONNEES, "lea.txt"))
log = logging.getLogger("lea")


def journal():
    h = logging.handlers.RotatingFileHandler(JOURNAL, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s", "%d/%m %H:%M:%S"))
    logging.basicConfig(level=logging.WARNING, handlers=[h])
    logging.getLogger("lea").setLevel(logging.INFO)
    logging.getLogger("bumble.gatt_client").setLevel(logging.ERROR)   # notifications de la souris avant l'abonnement : normal
    if os.environ.get("LEA_TRACE"): logging.getLogger("bumble.smp").setLevel(logging.DEBUG)


RELANCE_PS = r"""
$n = 0
Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'BTHLEDEVICE\*' -and $_.InstanceId -notlike 'BTHLEDEVICE\{00001812*' -and $_.Status -eq 'Error' } | ForEach-Object {
  $k = "HKLM:\SYSTEM\CurrentControlSet\Enum\$($_.InstanceId)\Device Parameters\WudfDiagnostics\Restart"
  Remove-Item $k -ErrorAction SilentlyContinue
  $r = pnputil /restart-device "$($_.InstanceId)" 2>&1 | Select-Object -Last 1
  $s = (Get-PnpDevice -InstanceId $_.InstanceId).Status
  "$($_.FriendlyName) : $s ($r)"; $n++ }
"relances : $n"
"""


async def relancer_ko():
    """Relance les pilotes LE de Windows en echec (pilote souris qui echoue a la connexion)."""
    p = await asyncio.create_subprocess_exec("powershell.exe", "-NoProfile", "-Command", RELANCE_PS,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                             creationflags=0x08000000)
    sortie, _ = await p.communicate()
    lignes = [l.strip() for l in sortie.decode("cp850", "replace").splitlines() if l.strip()]
    if lignes and lignes[-1] != "relances : 0":
        for l in lignes: log.info("pilotes LE : %s", l)


async def relancer_pilotes_le(attente=20):
    """Windows demarre les pilotes LE (souris HID...) avant que la puce virtuelle soit tout a fait prete ;
    ceux qui ont echoue sont relances une fois tout en place."""
    await asyncio.sleep(attente)
    p = await asyncio.create_subprocess_exec("powershell.exe", "-NoProfile", "-Command", RELANCE_PS,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                             creationflags=0x08000000)
    sortie, _ = await p.communicate()
    for l in sortie.decode("cp850", "replace").splitlines():
        if l.strip(): log.info("pilotes LE : %s", l.strip())
    if not os.environ.get("LEA_REPARER"): return       # plus necessaire depuis la traduction du "chiffrement change" (essai)
    await asyncio.sleep(5)
    # ceux qui retombent en echec n'ont jamais lu l'appareil par cette puce : connexion en boucle jusqu'au reveil
    p = await asyncio.create_subprocess_exec("powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                             os.path.join(ICI, "lea", "reparer_le.ps1"),
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                             creationflags=0x08000000)
    try:
        async for l in p.stdout:
            l = l.decode("cp850", "replace").strip()
            if l: log.info("pilotes LE : %s", l)
        await p.wait()
    finally:
        if p.returncode is None: p.kill()


def sentinelle(boucle):
    """Fil a part : si la boucle asyncio ne repond plus 8 s, note la pile de chaque fil et quitte (le lanceur relance)."""
    import threading, traceback
    vu = [time.monotonic()]
    def battre():
        vu[0] = time.monotonic(); boucle.call_later(1, battre)
    boucle.call_soon_threadsafe(battre)
    f_pile = os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "LE Audio maison", "pile")
    def taches():                                         # diagnostic a la demande : ou attend chaque tache
        for t in asyncio.all_tasks(boucle):
            c, ch = t.get_coro(), []
            while c is not None and len(ch) < 12:        # suit la chaine des await jusqu'au point d'attente reel
                fr = getattr(c, "cr_frame", None) or getattr(c, "gi_frame", None)
                if fr is None: break
                ch.append("%s:%d" % (fr.f_code.co_name, fr.f_lineno))
                c = getattr(c, "cr_await", None) or getattr(c, "gi_yieldfrom", None)
            log.warning("tache %s : %s", t.get_name(), " -> ".join(ch))
    def guetter():
        while True:
            time.sleep(2)
            if os.path.exists(f_pile):
                try: os.remove(f_pile)
                except OSError: pass
                boucle.call_soon_threadsafe(taches)
            if time.monotonic() - vu[0] > 8:
                for tid, f in sys._current_frames().items():
                    log.error("boucle figee, fil %s :\n%s", tid, "".join(traceback.format_stack(f)[-12:]))
                for h in logging.getLogger().handlers: h.flush()
                os._exit(3)
    threading.Thread(target=guetter, daemon=True).start()


# Arret propre (mise a jour) : sans lui, le programme etait tue net, les Buds perdaient leurs liens sans
# deconnexion, et la droite ne se re-annoncait plus pendant une minute ou plus.
DEMANDE_ARRET = os.path.join(DONNEES, "arreter")
ARRET = asyncio.Event()


async def vigie(pont):
    """Diagnostic de blocage, sans cout au repos : un pouls par seconde (une ligne de calcul) ; si la boucle se fige
    plus de 15 s, un fil a part ecrit la pile de tous les fils ; si la recherche des Buds ne tourne plus depuis 60 s,
    on ecrit ou chaque tache attend."""
    import faulthandler, threading, io
    pouls = [time.monotonic()]
    def guetteur():
        signale = False
        while True:
            time.sleep(5)
            fige = time.monotonic() - pouls[0] > 15
            if fige and not signale:
                f = io.StringIO()
                try:
                    import sys, traceback
                    for tid, cadre in sys._current_frames().items():
                        f.write("fil %s :\n%s" % (tid, "".join(traceback.format_stack(cadre))))
                except Exception as x: f.write(repr(x))
                log.warning("boucle figee depuis %.0f s :\n%s", time.monotonic() - pouls[0], f.getvalue())
            signale = fige
    threading.Thread(target=guetteur, daemon=True, name="vigie").start()
    dernier_signal = 0
    while True:
        await asyncio.sleep(1); pouls[0] = time.monotonic()
        if os.path.exists(DEMANDE_ARRET):                       # mise a jour : arret propre demande par l'installeur
            try: os.remove(DEMANDE_ARRET)
            except OSError: pass
            log.info("arret propre demande"); ARRET.set(); return
        t = getattr(pont, "t_recherche", None)
        if t and len(pont.ecs) < 2 and time.monotonic() - t > 60 and time.monotonic() - dernier_signal > 300:
            dernier_signal = time.monotonic()
            import io as _io
            f = _io.StringIO()
            for tache in asyncio.all_tasks():
                f.write("- %s\n" % tache.get_name()); tache.print_stack(limit=6, file=f)
            log.warning("recherche des Buds arretee depuis %.0f s ; taches :\n%s", time.monotonic() - t, f.getvalue())


async def principal(duree=None):
    sentinelle(asyncio.get_running_loop())
    async with await open_transport("usb:8087:0032") as (source, sink):
        host = Host(source, sink); await host.reset()                  # micrologiciel Intel + remise a zero
        await host.send_sync_command(hci.HCI_Reset_Command())          # efface le mode "etendu" pose par l'init de Bumble
        adr = await host.send_sync_command(hci.HCI_Read_BD_ADDR_Command())
        log.info("puce prete, adresse %s", getattr(adr, "bd_addr", adr))

        boucle = asyncio.get_running_loop()               # usbip-win2 ferme parfois ses sondes brutalement : sans importance
        boucle.set_exception_handler(lambda l, c: None if isinstance(c.get("exception"), ConnectionResetError) else l.default_exception_handler(c))
        mux = Multiplexeur(sink)
        class Recepteur:
            def on_packet(self, pkt): mux.depuis_puce(pkt)
        source.set_packet_sink(Recepteur())

        ti = TransportInterne(mux)
        cfg = DeviceConfiguration(name="LEA", address=hci.Address("F0:F1:F2:F3:F4:F5"), cis_enabled=True,
                                  classic_enabled=True)       # lien classique des Buds : leurs gestes (classique.py)
        f_irk = os.path.join(DONNEES, "identite.bin")          # cle d'identite propre a ce PC, gardee pour que les Buds nous reconnaissent
        if not os.path.exists(f_irk):
            with open(f_irk, "wb") as f: f.write(os.urandom(16))
        with open(f_irk, "rb") as f: cfg.irk = f.read(16)
        dev = Device.from_config_with_hci(cfg, ti, ti)
        reset = dev.host.reset
        dev.host.reset = lambda *a, **k: reset(driver_factory=None)     # la puce est deja prete : pas de 2e micrologiciel
        dev.keystore = JsonKeyStore("LEA", os.path.join(DONNEES, "cles.json"))
        dev.pairing_config_factory = lambda c: PairingConfig(sc=True, mitm=False, bonding=True, delegate=PairingDelegate(local_initiator_key_distribution=PairingDelegate.KeyDistribution.DISTRIBUTE_ENCRYPTION_KEY),
                                                          identity_address_type=PairingConfig.AddressType.RANDOM)   # pas l'adresse de Windows
        from lea.commandes import Telecommande, Service as ServiceMedia
        from lea.classique import Liaison
        tele = Telecommande(); dev.add_service(ServiceMedia(tele))          # gestes de la tige -> touches multimedia
        liaison = Liaison(dev, mux, tele, DONNEES)                          # ... qui arrivent par le lien classique
        await dev.power_on()
        from lea.multiplexeur import PAGE_SCAN_RAPIDE
        for op, v in PAGE_SCAN_RAPIDE.items(): await mux.commande(op, v)   # Windows peut les redonner : reecrites au passage
        log.info("pile LE Audio prete")

        srv = None
        def presence(oui, rangees=False):
            if oui:
                for b in (b"1-2", tele.busid):
                    if b not in srv.actifs: srv.brancher(b)
            if not oui: asyncio.get_running_loop().call_later(0.2 if rangees else 3, lambda: pont.ecs or [srv.debrancher(b) for b in (b"1-2", tele.busid)])    # comme le Bluetooth natif (3 s : une micro-coupure radio ne fait pas disparaitre le casque)
        pont = Pont(dev, mux, os.path.join(ICI, "lc3", "lc3.dll"), presence)
        pont.verrou_creation.prioritaire, pont.verrou_creation.attente = asyncio.Event(), 0   # les Buds passent avant la souris
        pont.sur_connexion = liaison.buds_connectee; liaison.pont = pont
        puce = PuceUSBIP(mux)
        def etat_windows(son, mic):
            pont.etat_windows(son, mic); liaison.lecture(son)        # les Buds savent si ca joue (lecture/pause)
        casque = CasqueUSBIP("Buds3 Pro", pont.son_recu, pont.lire_micro, etat_windows)
        srv = Serveur([puce, casque, tele]); await srv.demarrer()
        srv.brancher(b"1-1")
        log.info("Bluetooth rendu a Windows")

        verif = {}
        async def apres_connexion():                              # le pilote souris echoue parfois a la connexion : le relancer
            for d in (4, 10):
                await asyncio.sleep(d); await relancer_ko()
        def windows_connecte():
            t = verif.get("t")
            if not t or t.done(): verif["t"] = asyncio.create_task(apres_connexion())
        if os.environ.get("LEA_REPARER"): mux.sur_connexion_windows = windows_connecte
        taches = [] if os.path.exists(os.path.join(DONNEES, "sans_recherche")) else [asyncio.create_task(pont.veiller())]   # essai
        taches += [asyncio.create_task(pont.piloter()), asyncio.create_task(relancer_pilotes_le())]
        radio = str(getattr(adr, "bd_addr", "")).split("/")[0].replace(":", "").lower()
        relais = []
        for a, vid, pid in appareils_hid():                   # souris/claviers LE : relayes en HID USB (voir souris.py)
            try: cles_windows(radio, a)
            except OSError: continue                          # pas appaire sur cette puce
            r = Relais(dev, mux, srv, pont.verrou_creation, radio, a, vid, pid, b"1-%d" % (3 + len(relais)), DONNEES)
            relais.append(r); taches.append(asyncio.create_task(r.demarrer()))
        async def bilan():
            avant = None
            while True:                                          # toutes les 10 min, seulement si quelque chose a bouge
                await asyncio.sleep(600)
                etat = (dict(mux.stats), dict(pont.stats), {r.nom: dict(r.stats) for r in relais})
                if etat != avant: log.info("bilan : aiguilleur %s, pont %s, relais %s", *etat); avant = etat
        taches.append(asyncio.create_task(bilan()))
        taches.append(asyncio.create_task(vigie(pont)))
        try:
            if duree: await asyncio.sleep(duree)
            else:                                                # jusqu'a l'arret, ou la perte de la puce (le lanceur relance alors)
                fin = getattr(source, "terminated", None)
                arret = asyncio.ensure_future(ARRET.wait())
                attentes = {arret} | ({asyncio.ensure_future(asyncio.shield(fin))} if fin is not None else set())
                await asyncio.wait(attentes, return_when=asyncio.FIRST_COMPLETED)
                if not arret.done(): raise RuntimeError("puce Bluetooth perdue")
        finally:
            for t in taches: t.cancel()
            try: await asyncio.wait_for(pont.arreter(), 3)
            except Exception: pass
            for c in list(dev.connections.values()):          # ecouteurs, lien de commande (classique) et souris
                try: await asyncio.wait_for(c.disconnect(), 2)
                except Exception: pass
            for b in list(srv.actifs): srv.debrancher(b)
            log.info("arret")


if __name__ == "__main__":
    journal()
    duree = float(sys.argv[1]) if len(sys.argv) > 1 else None
    try:
        asyncio.run(principal(duree))
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("erreur fatale")
        raise
