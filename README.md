# LE Audio maison — LE Audio sur Windows 10, sans adaptateur

*English summary: Windows 10 has no Bluetooth LE Audio, so using an earbud microphone switches to the old
"hands-free" profile and audio drops to phone quality. This project adds LE Audio to Windows 10 on a stock
Intel AX210, with no dongle, no test mode and no Windows 11: a user-space Bluetooth stack (Bumble) drives
the chip, shares it with Windows through a virtual USB Bluetooth adapter, and exposes the earbuds as a
regular USB headset (48 kHz output and 32 kHz microphone at the same time, no audio drop).*

## Le problème

Sous Windows 10, ouvrir le micro d'écouteurs Bluetooth fait passer le son en profil « mains libres » :
le son devient mono, étouffé (16 kHz), et coupe à chaque ouverture du micro. LE Audio (Bluetooth 5.2,
codec LC3) règle ça, mais Microsoft ne le propose que sur Windows 11.

## Ce que fait le programme

- **La puce Bluetooth** (Intel AX210, `8087:0032`) est confiée à `winusb.sys`, le pilote USB générique
  de Windows, par un petit INF signé localement. [Bumble](https://github.com/google/bumble) la pilote
  depuis Python.
- **`lea/multiplexeur.py` partage la puce** entre notre pile LE Audio et Windows :
  - une seule commande HCI à la fois, chaque réponse va à qui l'a demandée ;
  - chaque connexion appartient à un hôte ;
  - les tampons LE sont répartis entre les deux ;
  - les masques d'événements sont fusionnés ;
  - la remise à zéro de chaque hôte est simulée.
- **Windows garde son Bluetooth.** `lea/usbip.py` lui présente, par
  [usbip-win2](https://github.com/vadimgrn/usbip-win2), une fausse puce USB aux identifiants Intel.
  Windows y charge son pilote Intel habituel : la page Bluetooth et les enceintes marchent comme avant.
- **Les souris et claviers Bluetooth LE sont relayés.** Sous la fausse puce, le pilote HID LE de
  Windows 10 refuse de démarrer (`0xC00000E5`, cause non trouvée). `lea/souris.py` se connecte donc
  lui-même à chaque appareil HID LE déjà appairé, avec la clé que Windows a gardée (pas de nouvel
  appairage). Windows reçoit à la place une souris USB virtuelle qui reprend la carte de rapports de
  l'appareil, et le multiplexeur lui cache l'appareil Bluetooth.
- **Les écouteurs deviennent un casque USB.** `lea/usbip.py` présente aussi un casque USB audio classe 1
  (« Casque / Microphone (Buds3 Pro) »). Windows utilise son propre pilote audio : aucun pilote audio à
  signer.
- **`lea/buds.py` diffuse le son en continu.** Le flux LE Audio est ouvert d'emblée en mode
  conversation : son 48 kHz vers chaque écouteur, micro 32 kHz, codec LC3. L'ouverture du micro ne
  coupe donc jamais le son. Le débit est le plus haut que les écouteurs acceptent : 155 octets par
  trame de 10 ms (LC3 48_6, 124 kbit/s par oreille), en contexte « média », puis « jeu » : en
  contexte « conversation », les écouteurs appliquent leur traitement d'appel et la musique devient
  terne. Repli automatique (conversation, puis 96 et 80 kbit/s) si le lien radio est refusé ou sature.
- **Reconnexion rapide.** La recherche s'arrête dès que l'écouteur manquant est vu, et la souris
  cède sa tentative aux écouteurs. Le son part dès le premier écouteur : le groupe de flux est
  préparé d'emblée pour les deux oreilles, comme sur un téléphone, et le second écouteur s'y ajoute
  (ou s'en retire) sans couper l'autre. La mise en
  place se fait à 10 ms d'intervalle (environ 0,9 s), puis les écouteurs renégocient le leur.
  Mesuré : environ 1 s entre « vu » et « connecté », et 3 à 7 s entre l'apparition des écouteurs et le son dans les deux oreilles.
- **`lea/classique.py` récupère les gestes de la tige.** Même en LE Audio, l'écouteur principal
  ouvre un lien Bluetooth classique et y envoie chaque pincement en commande AVRCP (lecture/pause,
  suivant, précédent). Notre pile sert ce lien (annuaire SDP, A2DP muet, AVRCP) et renvoie les gestes
  vers une télécommande USB virtuelle (`lea/commandes.py`). Seul un lien ouvert par les Buds
  transmet les gestes ; elles le rouvrent dès la sortie de boîte s'il existait quand elles ont été
  rangées.
- **Il est installé en tâche au démarrage** (compte SYSTEM, `installation/`). S'il plante trois fois
  en dix minutes, la puce est rendue au pilote Intel : on ne reste jamais sans Bluetooth.

Mesuré sur un portable :

| Situation | Processeur | Mémoire |
|---|---|---|
| Au repos | 0,05 % d'un cœur | 33 Mo |
| Son + micro à 124 kbit/s par oreille | 10 % d'un cœur | 49 Mo |

Les écouteurs sont prêts 5 s après leur sortie du boîtier.

## Installer

Il faut :
- Windows 10 x64 et une puce Intel AX210 ;
- Python 3.13 ;
- le SDK Windows (pour `makecat` et `signtool`) ;
- MSVC (pour compiler `pilote.c` et liblc3) ;
- usbip-win2 0.9.8.1.

1. Créer `.venv` avec Python 3.13, puis `pip install bumble==0.0.236`.
2. Compiler [liblc3](https://github.com/google/liblc3) en `lc3/lc3.dll` avec
   `/DLC3_EXPORT=__declspec(dllexport)`. `lc3/lc3.py` est sa liaison Python.
3. Compiler `pilote/pilote.c` en `pilote/pilote.exe`.
4. Copier le micrologiciel Intel `ibt-0041-0041.sfi` et `.ddc` (dépôt linux-firmware) dans `firmware/`.
5. En administrateur, lancer `pilote/signer.ps1` une fois. Il crée un certificat local, signe le
   catalogue, puis efface la clé secrète.
6. En administrateur, lancer `installation/installer.ps1`.

Le programme s'installe dans `C:\Program Files\LE Audio maison`. Les clés d'appairage vont dans
`C:\ProgramData\LE Audio maison`, accessibles seulement à SYSTEM et aux administrateurs. Les journaux
vont dans `C:\ProgramData\LE Audio maison\journaux`, lisibles par tous.

Pour désinstaller : lancer `desinstaller.ps1`, en administrateur, depuis le dossier d'installation.
Il rend la puce au pilote Intel.

## Pièges trouvés en chemin

- **Commandes classiques et étendues.** La puce refuse de mélanger commandes LE classiques et
  étendues tant qu'elle n'a pas été remise à zéro. Si notre pile scanne en mode classique avant
  Windows, Windows retombe en mode classique et son pilote HID de souris échoue (`0xC00000E5`). On
  passe donc tout en commandes étendues, avec un vrai `HCI_Reset` juste après le chargement du
  micrologiciel.
- **Windows 10 ignore l'événement 0x59** (« chiffrement changé » v2, activé par Bumble). Sans
  traduction en ancien événement 0x08, Windows n'envoie plus rien à l'appareil après le chiffrement.
- **IRK et adresse statique.** Si Bumble connaît l'IRK d'un appareil, il cherche une adresse privée
  avant chaque connexion. Une souris à adresse statique n'est alors jamais trouvée : ne pas lui donner
  d'IRK. `JsonKeyStore.update` fusionne avec l'ancienne entrée : l'effacer d'abord.
- **Horloge du casque virtuel.** Rendre chaque lot isochrone « maintenant + sa durée » cumule les
  retards : Windows fournissait le son 3 % trop lentement, d'où des micro-coupures. Il faut une
  horloge continue (1 ms par paquet depuis le début du flux). Côté radio, une réserve de 40 ms et un
  rattrapage d'un échantillon à la fois, piloté par le point bas de chaque seconde.
- **Souris et son sur la même radio.** Une souris à 7,5 ms percute sans cesse le son à 10 ms :
  la souris rame et la puce refuse d'ouvrir son + micro (0x3E). On cale la souris sur 10 ms, et
  toute demande d'intervalle sur un multiple de 10 ms, mais seulement s'il est dans la plage
  demandée : les écouteurs raccrochent toutes les 30 s si on leur impose autre chose.
- **Appairage classique en double.** Si les écouteurs sont aussi appairés en Bluetooth classique,
  l'un part en classique et l'autre en LE Audio : son d'un seul côté, réduction de bruit cassée.
- **Rattrapage de vitesse.** Retirer un échantillon brut à chaque bloc fait grésiller : on étire le
  bloc par interpolation, avec une marge pour ne pas corriger en permanence.
- **Envois annulés à oublier au débranchement.** Quand le casque virtuel disparaît, Windows annule
  ses envois de son en attente. Leurs numéros reviennent au branchement suivant : si on les garde
  comme « annulés », les nouveaux envois restent sans réponse et l'audio des navigateurs se fige.
- **Pilotage du son increvable.** Une déconnexion pendant un échange GATT annule l'attente en cours
  (CancelledError, qui n'est pas une Exception) : la tâche de pilotage mourait en silence.
- **Gauche et droite ensemble.** Les deux trames d'un même intervalle sont écrites l'une après
  l'autre, une fois qu'il y a de la place pour les deux, sinon une oreille peut prendre 10 ms de
  retard.
- **Boucle qui ne rend pas la main.** Une coroutine qui boucle sans jamais suspendre fige toute la
  pile, souris comprise. Une sentinelle (fil à part) note la pile et quitte après 8 s figées ; le
  lanceur relance.
- **Ordre des paquets.** Événements et données arrivent par deux tuyaux USB différents. Les clés
  d'appairage peuvent donc arriver une milliseconde avant l'événement « chiffrement activé ». Il
  faut retenir ces données jusqu'à l'événement.
- **Clés oubliées par les écouteurs.** Les Galaxy Buds3 Pro oubliaient l'appairage dès qu'on leur
  envoyait notre identité (IRK) : n'envoyer aucune clé côté initiateur.
- **Annulation de connexion.** Quand Windows annule une connexion que le multiplexeur a mise de côté,
  il faut répondre à sa place, sinon il annule la nôtre.
- **Délai de connexion.** Il passe par `connect(timeout=…)` de Bumble. Un simple `asyncio.wait_for`
  laisse une connexion orpheline : l'écouteur reste connecté à personne.
- **Changement de pilote.** Les services audio et Bluetooth (Audiosrv, AudioEndpointBuilder,
  BTAGService, BthAvctpSvc) tiennent la puce. Il faut les mettre en pause pendant le changement de
  pilote, sinon Windows exige un redémarrage.
- **Sortie de boîte rapide, comme un téléphone.** Relevé sur un téléphone Samsung : la Buds principale
  appelle d'abord en classique, puis les deux écouteurs lancent un appel LE ciblé d'environ 1 s. Le
  téléphone ne cherche pas : sa puce connaît les clés des Buds (liste de résolution) et se connecte à
  leur adresse fixe. Le programme fait pareil : connexion directe aux deux oreilles dès l'appel classique
  (1,4 à 1,8 s puis 2,8 à 5 s après), son lancé une fois les deux là (4 s d'attente au plus).
- **Une oreille muette pendant que l'autre joue.** Tant que le son ne va qu'à un écouteur, l'autre ne
  s'annonce plus (vu 20 à 46 s) ; il réapparaît ~2,8 s après l'arrêt du son. D'où l'attente des deux.
- **Les Buds rappellent leur dernier appareil classique.** Après un essai sur un autre appareil, elles
  ne rappellent plus le PC (donc plus de gestes). Si rien ne vient 12 s après la connexion LE, le PC ouvre
  le lien lui-même : il redevient le dernier appareil, et les gestes reviennent à la sortie suivante.
- **Écouteur rangé qui garde sa liaison.** Quand une oreille est rangée, l'autre est interrogée 0,8 s plus
  tard ; si elle ne répond pas en 1,5 s, elle est rangée aussi et lâchée : le son revient au PC en 0,2 s.
- **Erreur `TimeoutError` de Bumble.** Bumble lève son propre `bumble.core.TimeoutError`, qui n'hérite
  pas de celui de Python : le tester par son nom.

## Limites

- Testé seulement avec des Galaxy Buds3 Pro et une AX210.
- Après un redémarrage du programme ou du PC, les gestes n'arrivent qu'après un passage par la boîte,
  20 à 35 s après la connexion ; ensuite, dès chaque sortie de boîte. Le PC n'ouvre pas ce lien
  lui-même : ouvert par lui, il ne transmet pas les gestes (la puce refuse d'en céder la direction).
- Un écouteur rangé peut encore garder sa liaison radio un moment (la puce refuse parfois de la couper) ;
  le son, lui, revient au PC.
- La gauche arrive 1 à 3 s après la droite (le téléphone : 0,4 s), les deux connexions se faisant l'une
  après l'autre.
- Le délai d'un geste (environ 1 s) vient des Buds, qui attendent un éventuel deuxième pincement.
- Non testé : sortie de veille réelle, redémarrage du PC, plusieurs paires d'écouteurs, logiciels
  propres aux souris (Logi Options+…) à travers le relais.

## Licence

MIT (voir `LICENSE`). `lc3/lc3.py` vient de liblc3 (Google, Apache 2.0, voir `lc3/LICENSE`).
