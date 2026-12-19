"""Gestes sur la tige des Buds (pincer : lecture/pause, deux fois : suivant, trois fois : precedent).

En LE Audio, les ecouteurs envoient ces commandes au service « commande media » (GMCS) du PC.
On le propose, et chaque commande devient une touche multimedia d'un petit clavier USB virtuel,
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


class Service(mcp.GenericMediaControlService):
    """Lecteur unique « Windows » : l'etat lecture/pause suit nos propres commandes."""
    def __init__(self, telecommande):
        self.tele, self.joue = telecommande, True
        super().__init__(media_player_name="Windows")
        S = mcp.MediaControlPointOpcodeSupported
        self.media_state_characteristic.value = bytes([mcp.MediaState.PLAYING])
        self.media_control_point_opcodes_supported_characteristic.value = struct.pack(
            "<I", S.PLAY | S.PAUSE | S.STOP | S.NEXT_TRACK | S.PREVIOUS_TRACK)
        self.content_control_id_characteristic.value = bytes([CCID])
        self.track_title_characteristic.value = b"Windows"
        self.track_duration_characteristic.value = struct.pack("<i", -1)
        self.track_position_characteristic.value = struct.pack("<i", -1)

    async def on_media_control_point(self, connection, data):
        op = mcp.MediaControlPointOpcode(data[0]); bit = TOUCHES.get(op)
        ok = mcp.MediaControlPointResultCode.SUCCESS if bit else mcp.MediaControlPointResultCode.OPCODE_NOT_SUPPORTED
        if bit:
            self.tele.appuyer(bit); log.info("geste des Buds : %s", NOMS[bit])
            if bit == 0x01: self.joue = not self.joue
            elif bit == 0x08: self.joue = False
            self.media_state_characteristic.value = bytes([mcp.MediaState.PLAYING if self.joue else mcp.MediaState.PAUSED])
        dev = connection.device
        await dev.notify_subscriber(connection, self.media_control_point_characteristic, value=bytes([op, ok]))
        if bit:
            for c in list(dev.connections.values()):      # les deux ecouteurs voient le nouvel etat
                try: await dev.notify_subscriber(c, self.media_state_characteristic)
                except Exception: pass

