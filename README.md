# ROV PCIe USB Hub

Raspberry Pi 5 PCIe → USB hub for the Purdue ROV (Renesas µPD720201).

| Folder | Contents |
|---|---|
| `board/` | **Production board**: X19 USB Hub Board (submodule, [purduerov/X19-USB-Hub-Board](https://github.com/purduerov/X19-USB-Hub-Board)) |
| `dev_board/` | Dev board (`ROV_PCIe_USB_HUB_USB2514`) and the PC PCIe x1 → FFC test adapter (`ROV_PCIe_Adapter`) |
| `firmware/` | [fw.md](firmware/fw.md): flashing the µPD720201 firmware. [sw.md](firmware/sw.md): Pi software and SD-card image |
| `datasheets/` | Datasheets for parts used on these boards |
| `lib/` | KiCad symbols/footprints for the dev board |

Clone with `git clone --recurse-submodules`.
