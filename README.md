# ROV PCIe USB Hub

Raspberry Pi 5 PCIe → USB hub for the Purdue ROV (Renesas µPD720201).

| Folder | Contents |
|---|---|
| `board/` | **Production board**: X19 USB Hub Board (subtree of [purduerov/X19-USB-Hub-Board](https://github.com/purduerov/X19-USB-Hub-Board)) |
| `dev_board/` | `usb2514_hub/`: dev board (USB2514 hub, with its KiCad `lib/`). `pc_adapter/`: PC PCIe x1 → FFC test adapter |
| `firmware/` | [fw.md](firmware/fw.md): flashing the µPD720201 firmware. [sw.md](firmware/sw.md): Pi software and SD-card image |
| `datasheets/` | Datasheets for parts used on these boards |

`board/` is a git subtree: its files are committed here, so `git clone` and
`git pull` get them. New purduerov commits are merged in daily by the
[Sync board/ from X19](.github/workflows/sync-board.yml) action (or run it
from the Actions tab). To sync by hand instead:

```sh
git remote add x19 https://github.com/purduerov/X19-USB-Hub-Board   # once per clone
git subtree pull --prefix=board x19 master
git push
```
