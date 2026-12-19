/* pilote.exe : change le pilote d'un appareil (comme Gestionnaire de peripheriques > Mettre a jour > Choisir dans la liste).
   pilote.exe liste  <id appareil> <fichier .inf>
   pilote.exe poser  <id appareil> <fichier .inf> <morceau du nom du pilote>
   Sert a donner la puce Bluetooth au pilote USB generique de Windows (winusb.inf), puis a remettre le pilote Intel. */
#include <windows.h>
#include <setupapi.h>
#include <newdev.h>
#include <stdio.h>
#include <wchar.h>

static GUID USBDEVICE = {0x88BAE032,0x5A81,0x49f0,{0xBC,0x3D,0xA4,0xFF,0x13,0x82,0x16,0xD6}};

static int construire(HDEVINFO h, SP_DEVINFO_DATA *d, const wchar_t *inf, DWORD type) {
    SP_DEVINSTALL_PARAMS_W p = {sizeof p};
    SetupDiDestroyDriverInfoList(h, d, type);
    SetupDiGetDeviceInstallParamsW(h, d, &p);
    p.Flags |= DI_ENUMSINGLEINF;
    p.FlagsEx |= DI_FLAGSEX_ALLOWEXCLUDEDDRVS;
    wcsncpy(p.DriverPath, inf, MAX_PATH - 1);
    if (!SetupDiSetDeviceInstallParamsW(h, d, &p)) return 0;
    return SetupDiBuildDriverInfoList(h, d, type);
}

int wmain(int argc, wchar_t **argv) {
    if (argc < 4) { wprintf(L"usage : pilote liste|poser <id> <inf> [nom]\n"); return 2; }
    int poser = !wcscmp(argv[1], L"poser");
    HDEVINFO h = SetupDiCreateDeviceInfoList(NULL, NULL);
    SP_DEVINFO_DATA d = {sizeof d};
    if (!SetupDiOpenDeviceInfoW(h, argv[2], NULL, 0, &d)) { wprintf(L"appareil introuvable (%lu)\n", GetLastError()); return 1; }
    DWORD types[2] = {SPDIT_COMPATDRIVER, SPDIT_CLASSDRIVER};
    for (int essai = 0; essai < 3; essai++) {
        DWORD type = types[essai ? 1 : 0];
        if (essai == 2) d.ClassGuid = USBDEVICE;        /* liste des pilotes de la classe USB, comme le Gestionnaire */
        if (!construire(h, &d, argv[3], type)) { wprintf(L"essai %d : liste impossible (%lu)\n", essai, GetLastError()); continue; }
        SP_DRVINFO_DATA_W v = {sizeof v};
        for (DWORD i = 0; SetupDiEnumDriverInfoW(h, &d, type, i, &v); i++) {
            wprintf(L"essai %d : [%lu] %ls  (%ls)\n", essai, i, v.Description, v.ProviderName);
            if (poser && argc > 4 && wcsstr(v.Description, argv[4])) {
                BOOL reb = FALSE;
                if (!SetupDiSetSelectedDriverW(h, &d, &v)) { wprintf(L"selection refusee (%lu)\n", GetLastError()); return 1; }
                if (!DiInstallDevice(NULL, h, &d, &v, 0, &reb)) { wprintf(L"installation refusee (0x%08lx)\n", GetLastError()); return 1; }
                wprintf(L"pose : %ls%ls\n", v.Description, reb ? L" (Windows demande un redemarrage)" : L"");
                return 0;
            }
        }
    }
    return poser ? 1 : 0;
}