"""Gestes sur la tige des Buds (pincer : lecture/pause, deux fois : suivant, trois fois : precedent).

Les Buds3 Pro envoient ces commandes par leur lien classique (AVRCP, voir classique.py), pas par le
service « commande media » LE (GMCS) : on le propose quand meme (les Buds le lisent), et toute commande,
d'ou qu'elle vienne, devient une touche multimedia d'un petit clavier USB virtuel,
comme les boutons d'un casque USB : Windows la traite nativement (YouTube, Spotify, lecteurs...).
"""
import asyncio, logging, struct
from bumble import gatt
from bumble.profiles import mcp
from lea.usbip import HidUSBIP

log = logging.getLogger("lea.commandes")
CCID = 1

# Clavier multimedia : un octet, un bit par touche (lecture/pause, suivant, precedent, stop)
CARTE = bytes.fromhex("050C0901A1018501150025017501950409CD09B509B609B7810295048103C0")
TOUCHES = {mcp.MediaControlPointOpcode.PLAY: 0x01, mcp.MediaControlPointOpcode.PAUSE: 0x01,
           mcp.MediaControlPointOpcode.NEXT_TRACK: 0x02, mcp.MediaControlPointOpcode.PREVIOUS_TRACK: 0x04,
           mcp.MediaControlPointOpcode.STOP: 0x08}
NOMS = {0x01: "lecture/pause", 0x02: "suivant", 0x04: "precedent", 0x08: "stop"}


class Telecommande(HidUSBIP):
    busid = b"1-9"

    def __init__(self):
        async def lire(*a): return b""
        super().__init__(self.busid, 0x1209, 0xB0D6, "Samsung", "Buds3 Pro (commandes)", CARTE, lambda *a: None, lire)

    def appuyer(self, bit):
        self.envoyer(bytes([1, bit])); self.envoyer(bytes([1, 0]))


P, A = gatt.Characteristic.Properties, gatt.Characteristic.Permissions
LIB = A.READABLE | A.WRITEABLE
CCID_APPELS = 2


def _car(uuid, valeur, props):
    return gatt.Characteristic(uuid=uuid, properties=props, permissions=LIB, value=valeur)


class Service(gatt.TemplateService):
    """Service media complet (GMCS) : obligatoires + vitesse, avance rapide et ordre de lecture.

    Sans ces quatre caracteristiques facultatives, les Buds lisent le service mais n'y envoient
    jamais leurs gestes (constate aussi sur une pile LE Audio ESP32 qui les fait marcher)."""
    UUID = gatt.GATT_GENERIC_MEDIA_CONTROL_SERVICE

    def __init__(self, telecommande):
        self.tele, self.joue = telecommande, False
        RN, RWN = P.READ | P.NOTIFY, P.READ | P.WRITE | P.WRITE_WITHOUT_RESPONSE | P.NOTIFY
        inconnu = struct.pack("<i", -1)
        self.etat = _car(gatt.GATT_MEDIA_STATE_CHARACTERISTIC, bytes([mcp.MediaState.PAUSED]), RN)
        self.pc = gatt.Characteristic(uuid=gatt.GATT_MEDIA_CONTROL_POINT_CHARACTERISTIC,
                                      properties=P.WRITE | P.WRITE_WITHOUT_RESPONSE | P.NOTIFY, permissions=LIB,
                                      value=gatt.CharacteristicValue(write=self.commande))
        def fixe(uuid, valeur):      # ecrivable mais sans effet (position, vitesse, ordre)
            return gatt.Characteristic(uuid=uuid, properties=RWN, permissions=LIB,
                                       value=gatt.CharacteristicValue(read=lambda c, v=valeur: v, write=lambda c, d: None))
        super().__init__([
            _car(gatt.GATT_MEDIA_PLAYER_NAME_CHARACTERISTIC, b"Windows", RN),
            _car(gatt.GATT_TRACK_CHANGED_CHARACTERISTIC, b"", P.NOTIFY),
            _car(gatt.GATT_TRACK_TITLE_CHARACTERISTIC, b"Windows", RN),
            _car(gatt.GATT_TRACK_DURATION_CHARACTERISTIC, inconnu, RN),
            fixe(gatt.GATT_TRACK_POSITION_CHARACTERISTIC, inconnu),
            fixe(gatt.GATT_PLAYBACK_SPEED_CHARACTERISTIC, b"\x00"),
            _car(gatt.GATT_SEEKING_SPEED_CHARACTERISTIC, b"\x00", RN),
            fixe(gatt.GATT_PLAYING_ORDER_CHARACTERISTIC, b"\x03"),
            _car(gatt.GATT_PLAYING_ORDERS_SUPPORTED_CHARACTERISTIC, struct.pack("<H", 0x0004), P.READ),
            self.etat,
            self.pc,
            _car(gatt.GATT_MEDIA_CONTROL_POINT_OPCODES_SUPPORTED_CHARACTERISTIC, struct.pack("<I", 0x1813), RN),
            _car(gatt.GATT_CONTENT_CONTROL_ID_CHARACTERISTIC, bytes([CCID]), P.READ),
        ])

    async def commande(self, connection, data):
        op = data[0] if data else 0; bit = TOUCHES.get(op)
        if bit:
            self.tele.appuyer(bit); log.info("geste des Buds : %s", NOMS[bit])
            self.joue = (not self.joue) if bit == 0x01 else (False if bit == 0x08 else self.joue)
            self.etat.value = bytes([mcp.MediaState.PLAYING if self.joue else mcp.MediaState.PAUSED])
        else:
            log.info("commande media non geree : %s", bytes(data).hex())
        dev = connection.device
        try: await dev.notify_subscriber(connection, self.pc, value=bytes([op, 0x01 if bit else 0x02]), force=True)
        except Exception: pass
        if bit:
            for c in list(dev.connections.values()):      # les deux ecouteurs voient le nouvel etat
                try: await dev.notify_subscriber(c, self.etat, force=True)
                except Exception: pass


class ServiceAppels(gatt.TemplateService):
    """Service d'appels minimal (GTBS), sans appel : les Buds le cherchent a cote du service media."""
    UUID = gatt.GATT_GENERIC_TELEPHONE_BEARER_SERVICE

    def __init__(self, telecommande):
        self.tele = telecommande
        self.pc = gatt.Characteristic(uuid=gatt.GATT_CALL_CONTROL_POINT_CHARACTERISTIC,
                                      properties=P.WRITE | P.WRITE_WITHOUT_RESPONSE | P.NOTIFY, permissions=LIB,
                                      value=gatt.CharacteristicValue(write=self.commande))
        super().__init__([
            _car(gatt.GATT_CALL_STATE_CHARACTERISTIC, b"", P.READ | P.NOTIFY),
            self.pc,
            _car(gatt.GATT_CALL_CONTROL_POINT_OPTIONAL_OPCODES_CHARACTERISTIC, struct.pack("<H", 3), P.READ),
            _car(gatt.GATT_CONTENT_CONTROL_ID_CHARACTERISTIC, bytes([CCID_APPELS]), P.READ),
        ])

    async def commande(self, connection, data):
        log.info("commande d'appel des Buds : %s", bytes(data).hex())
        op = data[0] if data else 0; idx = data[1] if len(data) > 1 else 0
        try: await connection.device.notify_subscriber(connection, self.pc, value=bytes([op, idx, 0x05]), force=True)
        except Exception: pass
