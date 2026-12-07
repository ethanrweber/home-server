# Summary

This server manages multiple responsibilities, such as:

- hosting game servers
- hosting media servers

Regarding the media servers, I used this guide to get started:
https://perfectmediaserver.com/

Media storage is combined into a single pool with `mergerfs` and protected against single-drive failure and bit-rot by `snapraid` parity, with an automated nightly sync (via the SnapRAID Daemon) and uptime monitoring through Healthchecks.io. See the **SnapRAID** section for details.

This server node also uses [PVE-mods](https://github.com/Meliox/PVE-mods) to show CPU temperatures, GPU stats and drive health in the Summary tab. See the **PVE-mods** section.

An Intel Arc A310 GPU does the video work of Plex transcodes. See the **GPU (Intel Arc A310)** section.

## IP Addresses

you can view the ip addresses on your local network via the following ways:

- inside the container/vm shell: `ip addr show`
- inside the proxmox host shell: `lxc-ls -f`
- from your router's admin control panel

## Drive Management

This system has a few drive setups:

- Intel SSD (DC S3520 800GB) - Proxmox and all guest disks
- Samsung SSD (850 Evo 1TB) - the downloads disk of the Docker VM, and the guest backups (see the Datacenter notes)
- Hard Drives - media storage

For the media storage drives, this system uses `snapraid` — managed by the **SnapRAID Daemon** (`snapraidd`), not `snapraid-runner` — to maintain parity-based redundancy on a dedicated parity drive, and `mergerfs` to present the data drives as a single data source to applications. See the **SnapRAID** section for full details.

### Set Up a New Drive

This procedure adds a data drive to the pool and to SnapRAID. Run all commands in the pve-1 shell as root. Replace `diskN` and `dN` with the next free number (for example `disk4` and `d4`).

#### Identify the drive

> **Warning:** Do not use a `/dev/sdX` name for a drive. The letters change between reboots, and two drives of the same model are easy to confuse. Before each step that erases data, compare the serial number with the `lsblk` output.

1. Show all disks:
   `lsblk -o NAME,SIZE,MODEL,SERIAL,FSTYPE,MOUNTPOINTS`
   The new drive has no partitions and no mountpoint.
2. Show the persistent paths. Each path contains the model and the serial number:
   `ls -l /dev/disk/by-id/ | grep ata- | grep -v -- -part`
3. Put the path of the new drive in a variable:
   `NEW=/dev/disk/by-id/ata-<model>_<serial>`
   The commands below use `$NEW`. If you open a new shell or a tmux session, set `NEW` again.

#### Check the drive

1. Read the SMART data: `smartctl -i -H -A "$NEW"`
   - `Power_On_Hours` shows the age of the drive. A used drive shows a high value.
   - Attributes 5, 196, 197, 198 and 199 must be 0.
2. Read the write cache setting: `hdparm -W "$NEW"`. The value must be `1` (see **Disk Write Cache**).
3. Compare the size with the parity drive:
   `blockdev --getsize64 "$NEW" /dev/disk/by-id/ata-WDC_WD101EFBX-68B0AN0_VH1XNUVM`
   A data drive must not be larger than the parity drive.
4. Save the SMART values for a comparison after the burn-in:
   `smartctl -A "$NEW" > /root/smart-<serial>-before.txt`

#### Burn in the drive

A burn-in writes and reads every sector before the drive holds data. It finds a weak drive while a return to the seller is still possible.

> **Warning:** `badblocks -w` erases the whole drive. Use it only on a new, empty drive.

1. Start a tmux session: `tmux new -s badblocks`
2. In the session, set `NEW` again.
3. Start the test:
   `time badblocks -b 4096 -wsv -o /root/badblocks-<serial>.txt "$NEW"`
   - The test writes four patterns and reads each pattern back. On a 10TB drive, it took 113 hours (disk3, 2026-11).
   - badblocks counts blocks with a 32-bit number. Thus `-b 4096` is necessary above 4 TiB. Above 16 TiB, use `-b 8192`.
4. Detach from the session (`Ctrl+B`, then `D`).
5. When the test completes, make sure that it shows `0 bad blocks found` and `(0/0/0 errors)`.
6. Start the long SMART self-test: `smartctl -t long "$NEW"`
   The drive runs the test internally. On a 10TB drive, it took 1,116 minutes (about 19 hours).
7. When the self-test completes, read the result: `smartctl -l selftest "$NEW"`
   The first line must show `Completed without error`.
8. Compare the SMART values with the saved values:
   `smartctl -A "$NEW" | diff /root/smart-<serial>-before.txt -`
   Attributes 5, 196, 197, 198 and 199 must not change. Power-on hours, temperature and load cycles change normally.

If one of these checks fails, return the drive.

#### Partition and format the drive

1. Partition the drive with `gdisk "$NEW"`:
   - `o` - create a new empty `GPT` partition table (confirm with `y`)
   - `n` - create a new partition (use defaults - partition 1, full disk, hex code 8300)
   - `p` - sanity check; validate changes before committing to disk
   - `w` - write changes to disk (confirm with `y`)
2. Make sure that the partition path exists: `ls -l "${NEW}-part1"`
3. Format the partition:
   - For a **data** drive, use `mkfs.ext4 "${NEW}-part1"`. Keep the default 5% reserve. The reserve keeps the data on a full 10TB data drive smaller than the 10TB parity drive.
   - For a **parity** drive, use `mkfs.ext4 -m 0 "${NEW}-part1"`. `-m 0` reserves no space for root, so the full capacity is usable.

#### Mount the drive

1. Make the mountpoint: `mkdir /mnt/diskN`
2. Make the empty mountpoint immutable: `chattr +i /mnt/diskN`
   If the drive does not mount, the empty folder is on the root filesystem (96G). A program that writes to `/mnt/diskN` then fills the root filesystem, for example `snapraid fix` during a recovery. The immutable flag makes these writes fail. The flag has no effect on the mounted drive. To remove the folder later, run `chattr -i /mnt/diskN` first.
   mergerfs does not create files in the empty folder while the root filesystem has less free space than `minfreespace` (200G).
3. Make sure that the flag is set: `lsattr -d /mnt/diskN` shows an `i`.
4. Add a line to `/etc/fstab`, under `# media storage - data disks`:
   `/dev/disk/by-id/ata-<model>_<serial>-part1 /mnt/diskN ext4 defaults 0 0`
5. Check `/etc/fstab` without mounting: `findmnt --verify`
   Warnings for the `/mnt/storage` line are normal, because findmnt cannot check a glob source or a FUSE type. Fix every error (`[E]`) and every warning on the other lines.
6. Load the changed `/etc/fstab`: `systemctl daemon-reload`

> **Warning:** Do not use `mount -a` while the pool is mounted. fstab names the pool source `/mnt/disk*`, but the mounted pool shows the source `mergerfs`. Thus `mount -a` mounts a second copy of the pool on top of `/mnt/storage`. The VM and Plex stay on the first copy. If `findmnt /mnt/storage` shows two lines, run `umount /mnt/storage` one time. This command removes only the newer copy.

7. Mount the drive: `mount /mnt/diskN`
8. Make sure that the drive has the expected size: `df -h /mnt/diskN`

#### Add the drive to the pool

mergerfs expands the `/mnt/disk*` glob only when it mounts the pool. Do not remount the pool to add a drive: a remount breaks the virtiofs share of the VM and the bind mount of the Plex LXC. Their recovery needs a cold restart of the VM and a reboot of the LXC. Use the runtime interface of mergerfs instead. The `attr` package supplies the commands.

1. Add the drive to the running pool:
   `setfattr -n user.mergerfs.branches -v '+>/mnt/diskN' /mnt/storage/.mergerfs`
2. Make sure that the list of branches includes the drive:
   `getfattr -n user.mergerfs.branches /mnt/storage/.mergerfs`
3. In the VM, make sure that `df -h /mnt/storage` shows the larger size.

The change stays in memory only. At the next boot, the glob adds the drive.

The create policy is `pfrd` (the default): mergerfs selects a drive at random, weighted by its free space. Thus an empty drive receives most new files. To read the policy: `getfattr -n user.mergerfs.category.create /mnt/storage/.mergerfs`

#### Add the drive to SnapRAID

1. Add two lines to `/etc/snapraid.conf`:
   - next to the other `content` lines: `content /mnt/diskN/.snapraid.content`
   - after the last `data` line: `data dN /mnt/diskN`
2. Apply the change to the daemon: `systemctl reload snapraidd`
3. Preview the next sync: `snapraid diff`
   If it shows a `removed` file that you did not delete, stop and find the cause.
4. Update the parity: `snapraid sync`
5. Make sure that `snapraid status` shows the new `dN` row and `No error detected`.

Scrutiny finds new drives automatically at the next 02:00 collector run.

## SnapRAID

SnapRAID provides parity-based protection for the media data disks. It computes parity across the disks on a schedule (it is **not** real-time) and stores it on a dedicated parity drive, so any single failed data disk can be fully rebuilt. It can also detect and repair silent corruption (bit-rot).

What it protects against: a single data drive failing, or bit-rot. What it does **not** do: it is **not a backup** (it won't save you from accidental deletion, ransomware, fire, or theft), and it is **not real-time** — anything added since the last nightly sync is unprotected until the next run. Keep separate backups of anything irreplaceable.

### Layout

- **Parity:** `/mnt/parity1` — 10TB WD Red Plus. Must be **≥ the largest data disk**, and is kept _outside_ the mergerfs pool (the pool's `/mnt/disk*` glob deliberately does not match `/mnt/parity1`).
- **Data:** `/mnt/disk1` (4TB Seagate IronWolf), `/mnt/disk2` (10TB WD Gold) and `/mnt/disk3` (10TB WD Gold, added 2026-11-16) — the same disks that mergerfs combines into `/mnt/storage`.
- **Config files:**
  - `/etc/snapraid.conf` — the array definition: the `parity` line, four `content` file copies (`/var/snapraid.content` plus one on each data disk), the `data` lines, and `exclude` rules. Only the `/media` (and `/snippets`) folder on each disk is protected; `lost+found`, OS noise, the unused Proxmox content dirs (`images`, `private`, `dump`, `import`, `template`), and transient SQLite sidecar files (`*.db-shm`/`*.db-wal`/`*.db-journal`) are excluded.
  - `/etc/snapraidd.conf` — the daemon's config (schedule, thresholds, notifications). A backup is kept at `/etc/snapraidd.conf.bak`.

### Automation — the SnapRAID Daemon (`snapraidd`)

Automation is handled by the official **SnapRAID Daemon** (`snapraidd`), a systemd service — _not_ `snapraid-runner` or a cron job (the daemon is what Perfect Media Server now recommends).

- Every night at **02:00** it runs the full maintenance sequence: `touch` → `sync` → `scrub` → `report` → heartbeat.
- Key settings in `/etc/snapraidd.conf`:
  - `maintenance_schedule = 02:00`
  - `sync_threshold_deletes = 50`, `sync_threshold_updates = 100` — the sync **aborts** if more files than this are deleted/changed in a single run. This prevents a disaster (e.g. an unmounted data disk that looks "empty") from wiping parity. An abort means no heartbeat is sent, so Healthchecks alerts you.
  - `scrub_percentage = 5`, `scrub_older_than = 10` — each night scrubs a small slice of the array, but only blocks older than 10 days (so freshly-synced data isn't re-read immediately).
  - `sync_prehash = 1` — hashes data before syncing to catch silent read/RAM errors before they reach parity.
  - `sync_prevent_truncations = 1` — refuses to overwrite good parity with a file that has been truncated to zero (a crash / power-loss safety net).
  - `touch_zero_subseconds = 1` — normalizes sub-second timestamps before each sync.
  - `notify_heartbeat = curl … hc-ping.com/…` — the Healthchecks.io ping (see Monitoring).
- Installed via the Perfect Media Server helper script, which pulls the latest `snapraid` (CLI) and `snapraid-daemon` `.deb`s from GitHub and installs both:
  - `curl -fsSL https://perfectmediaserver.com/scripts/install_snapraid.sh | sh`
  - Note: this is **not** apt-managed — to update SnapRAID, re-run that script.
- Manage the service:
  - `systemctl status snapraidd` — confirm it's running.
  - `systemctl reload snapraidd` — apply config edits (sends SIGHUP). Always reload after manually editing `/etc/snapraidd.conf`.

### Monitoring (Healthchecks.io)

The daemon pings a Healthchecks.io check (`pve-1-snapraid`) **only after a fully successful** nightly run; the ping URL is the `notify_heartbeat` line in `/etc/snapraidd.conf`. This acts as a dead-man's switch: if a run fails, aborts, or never happens, no ping arrives and Healthchecks emails an alert. Because the ping is outbound, it works fine behind CGNAT — no port forwarding or Tailscale Funnel required.

### Everyday commands

(read-only commands are safe to run anytime, but will refuse with a lock error if a sync is currently in progress)

- `snapraid status` — array health: sync/scrub coverage, fragmentation, errors.
- `snapraid diff` — preview what would change on the next sync.
- `snapraid sync` — manually update parity (run long jobs in `tmux`).
- `snapraid scrub` — verify the integrity of already-synced data. It reads back data blocks and their parity, recomputes checksums, and compares them to the hashes stored at sync time, catching **silent corruption / bit-rot** (bits that flip on disk with no drive error). It is read-only; a flagged block is repaired with `snapraid fix`.
  - Sync vs scrub: `sync` only makes parity match _changed_ files and never re-checks old data — `scrub` is what verifies that old data is still intact.
  - The daemon scrubs automatically in rolling slices: `scrub_percentage` of the array per night, skipping blocks newer than `scrub_older_than` days, so the whole array gets re-verified over time. (This is also why scrubbing does nothing for the first ~10 days after a fresh sync — every block is still "too new.")
- Logs: `journalctl -u snapraidd` (daemon activity) and `/var/log/snapraid/` (per-command output the daemon uses to remember past runs).
- A manual run is simplest via `snapraid sync` on the CLI. (The daemon also exposes a local REST API on `127.0.0.1:7627`, but the maintenance-trigger path is version-specific, so the CLI is easier.)

### Deleting large amounts of data

The nightly daemon run aborts if more than `sync_threshold_deletes` (50) files are removed — a safety brake that stops a disaster (e.g. an unmounted disk that looks "empty") from silently wiping parity. When you intentionally delete a lot (say a show with >50 episodes), that abort is _expected_, and because no heartbeat is sent, Healthchecks will alert you.

To confirm the deletion is intended and resume protection, run a sync **from the CLI** — the bare `snapraid` command has no delete threshold (that brake is a daemon-only feature):

1. `snapraid diff` — confirm that **only** the files you meant to delete show as `removed`. This is your chance to catch the bad case: a disk that silently unmounted would show thousands of bogus removals here.
2. `snapraid sync` — commit it; parity is updated for the deletions.

After that, the next nightly daemon run finds a clean state. (You could instead temporarily raise `sync_threshold_deletes` and reload the daemon, but the CLI sync is cleaner and leaves the safety threshold intact.)

### Recovery — rebuilding a failed disk

SnapRAID can recover **one** failed disk at a time (one parity drive = single-disk protection). If a disk dies, the nightly maintenance will see its files as mass-deleted, trip the delete threshold, **abort, and alert you via Healthchecks** — so it won't quietly destroy parity. Do _not_ run a manual `snapraid sync` until the disk has been replaced and recovered.

**If a DATA disk dies:**

1. Replace the physical disk. Partition + format it (`mkfs.ext4`) and mount it at the **same** mountpoint (e.g. `/mnt/disk1`) via `/etc/fstab` using a `by-id` path — see _Set Up a New Drive_.
2. Rebuild its contents from parity + the surviving data disks (use the disk's label: `d1`, `d2` or `d3`):
   - `snapraid -d d1 -l /var/log/snapraid/fix.log fix`
3. Verify, then bring everything back in sync:
   - `snapraid check` then `snapraid sync`

**If the PARITY disk dies:**

1. Replace it, format with `mkfs.ext4 -m 0`, and mount at `/mnt/parity1` via `by-id`. No data is lost — parity is derived from the data disks.
2. Rebuild parity:
   - `snapraid sync`

### Key rules

- The parity drive must be **≥ the largest data disk**. The parity drive, disk2 and disk3 are all 10TB (exactly 10,000,831,348,736 bytes each). Equal sizes are allowed. Keep the default 5% ext4 reserve on 10TB data disks (see _Set Up a New Drive_).
- **Never** add the parity disk to the mergerfs `/mnt/disk*` glob — it must stay a standalone mount.
- The empty mountpoint folders of all HDDs (`disk1`, `disk2`, `disk3`, `parity1`) have the immutable flag (set 2026-11-16, see _Set Up a New Drive_). A mounted disk hides its folder. To read the flags without an unmount:
  `unshare -m sh -c 'mount --bind / /mnt && lsattr -d /mnt/mnt/disk* /mnt/mnt/parity1'`
- Exclude high-churn / re-creatable data from `/etc/snapraid.conf` (VM images, downloads, live databases) — SnapRAID is poorly suited to constantly-changing files.

## Disk Write Cache

All of this host's SATA drives shipped with their **write cache disabled** (`hdparm -W` returned `0`). This severely throttles writes — the HDDs managed only ~26 MB/s sequential, versus ~178 MB/s with the cache on (~7× faster). It was the bottleneck during the initial SnapRAID parity build, and was quietly slowing _every_ write on the host (VM disks, downloads, the media array).

These drives sit on a plain Intel C610/X99 **AHCI** controller — there is **no** hardware RAID controller and **no** battery-backed cache (BBU). In that situation, disk write cache **should be on**; disabling it is only the correct choice when a BBU is protecting writes instead. So enabling it is the right, standard configuration here.

**Is it safe?** Yes. ext4 enables write barriers by default, which keep the filesystem consistent even with a volatile write cache — on a sudden power loss you'd lose at most the last few seconds of un-flushed writes, **not** suffer filesystem corruption. (`sda`, the Intel DC SSD, even has built-in power-loss protection.) A **UPS** is the proper way to close that last-few-seconds window, and is the recommended next upgrade for this host.

### Commands

- `hdparm -W /dev/sdX` — check write cache (`1` = on, `0` = off).
- `hdparm -W1 /dev/sdX` — enable it immediately (safe to run live; takes effect at once).

### Persistence

The write-cache setting is **volatile** — it resets to the drive's default on every power cycle. A udev rule re-applies it on every boot so it sticks. The setting itself isn't saved; the rule simply replays the `hdparm` command each time a disk appears.

`/etc/udev/rules.d/99-disk-write-cache.rules`:

```
ACTION=="add|change", SUBSYSTEM=="block", KERNEL=="sd[a-z]", ENV{ID_BUS}=="ata", RUN+="/usr/sbin/hdparm -W1 /dev/%k"
```

This enables the cache on every internal SATA disk (HDD + SSD) at boot/hotplug, while ignoring USB drives (`ID_BUS=="ata"`). After editing udev rules, run `udevadm control --reload`. After any reboot, sanity-check with `hdparm -W /dev/sdb` (should read `1`).

## Drive Health (Scrutiny)

[Scrutiny](https://github.com/AnalogJ/scrutiny) tracks the SMART data of all six drives and flags drives that are likely to fail. Its web UI runs in the Docker VM, at `https://scrutiny.<tailnet>.ts.net` or `http://192.168.1.98:8081`. Only the **collector** runs on this host. It reads the drives each night and sends the data to the web UI. The full reference is `services/scrutiny/collector/README.md` in the home-server repo.

### What is installed on this host

- `scrutiny-svc` — the service account of the collector. It runs with group `disk` and only the `CAP_SYS_RAWIO` capability, and it can only connect to the Docker VM.
- `/opt/scrutiny/bin/scrutiny-collector-metrics` — the collector (a Scrutiny release binary).
- `/opt/scrutiny/bin/scrutiny-healthcheck.sh` — the script that pings Healthchecks.io after each collector run.
- `/opt/scrutiny/config/collector.yaml` — the collector settings: the web UI address and the `smartctl` options.
- `/etc/systemd/system/scrutiny-collector.service`, `scrutiny-collector.timer` and `scrutiny-healthcheck.service` — the systemd units.
- `/etc/scrutiny/healthcheck.env` — the Healthchecks.io ping URL (`HC_URL=…`). Only root can read it.
- `jq` — installed from apt for the healthcheck script.

### Schedule and alerts

- The timer starts the collector every night at **02:00**, at the same time as the SnapRAID maintenance, so the HDDs are usually awake. If the host was off at 02:00, the collector runs after the next boot.
- After each good run, the healthcheck script reads the status of each drive from Scrutiny and pings the `scrutiny-drive-health` check.
- The check goes **down**, and Healthchecks.io emails you, if:
  - Scrutiny marks a drive as failed,
  - a drive sent no data in the last 12 hours, or Scrutiny lists no drives,
  - or the collector or the script fails, so no ping arrives in the 1-day period plus the 6-hour grace time.
- The email lists the problem drives. The repo README explains the `device_status` codes.
- To stop the alerts for a drive that you removed, archive it in the Scrutiny UI.

### Everyday commands

- `systemctl list-timers 'scrutiny*'` — show the last and the next run.
- `journalctl -u scrutiny-collector -u scrutiny-healthcheck -n 50` — read the log of the last runs.
- `systemctl start scrutiny-collector` — run the collector now. The healthcheck follows automatically. This wakes HDDs that have spun down.
- Install or update: run the install script again. It installs the files and the collector version from `main`, and it keeps the ping URL:
  ```
  curl -fsSL https://raw.githubusercontent.com/ethanrweber/home-server/main/services/scrutiny/collector/install.sh | bash
  ```
  For a new Scrutiny version, change the version in the repo first: the image tag in `scrutiny.yml`, and `VERSION` and `SHA256` in `install.sh`.
- To change the ping URL, edit `/etc/scrutiny/healthcheck.env`.

### Known quirks

- **Seagate IronWolf, attribute 188 (Command_Timeout):** the drive packs three counters into one raw value, so Scrutiny reads about 4.3 billion timeouts and marks the drive failed. `collector.yaml` adds `-v 188,raw16`, so Scrutiny reads the real count (1).
- **Samsung 850 EVO, attribute 183 (Runtime_Bad_Block):** the raw value is 4, which means four retired flash blocks. Scrutiny's thresholds come from Backblaze's statistics for hard drives, so Scrutiny marks this SSD as failed. Checked on 2026-11-10: the value has been 4 since at least 2025-09-01, the error log is empty, and a long self-test passed. So the healthcheck script ignores Scrutiny's own thresholds for SSDs, and only a SMART failure or missing data alerts. The Homepage tile still counts the drive as failed. **If attributes 5, 179 or 183 rise, treat it as a real problem.**

### Other useful tools

- `smartd` (part of smartmontools) keeps a history of every SMART value, every 30 minutes since 2025-09-01, in `/var/lib/smartmontools/attrlog.<model>-<serial>.ata.csv`. To show each change of one attribute (here 183) with its date:
  ```
  f=/var/lib/smartmontools/attrlog.Samsung_SSD_850_EVO_1TB-S21CNXAG611014F.ata.csv
  awk -F';' '{for(i=2;i<=NF;i+=3) if($i+0==183) print substr($1,1,10), $(i+2)+0}' "$f" | uniq -f1
  ```
  Use attribute 4 (Start_Stop_Count) in a hard drive's file to see how often it spins up.
- `smartctl -l error /dev/disk/by-id/<drive>` — show the drive's error log.
- `smartctl -t long /dev/disk/by-id/<drive>` — start a long self-test. It reads the whole drive and changes no data. After the time that `smartctl -t` shows (about 9 hours on the Samsung), get the result with `smartctl -l selftest /dev/disk/by-id/<drive>`.

## Tmux

You can run commands that take a long time in the background using `tmux`.

Relevant Commands:

- `tmux new -s <session-name>` - Create a new session
- (when in a running session) `Ctrl+B, D` to detach and leave it running. To clarify - press `Ctrl+B`, release both, then press `D`.
- `tmux ls` - List sessions
- `tmux attach-session -t <session-name>` - Attach to session
- `tmux kill-session -t <session-name>` - Kill session

## iDRAC Fan Response (IPMI)

iDRAC raises the fan speed when it detects a non-Dell PCIe card, even at idle. On 2026-11-28, this response was turned off to prepare for an Intel Arc A310, a third-party card with its own fans. The change only removes the extra fan speed for third-party cards. The normal temperature-based fan control still works.

`ipmitool` talks to iDRAC (iDRAC8, firmware 2.86.86.86) through the local IPMI driver. Run these commands in the pve-1 shell as root. Dell's article: https://www.dell.com/support/kbdoc/en-us/000135682

### Commands

- Check the setting (read-only):
  `ipmitool raw 0x30 0xce 0x01 0x16 0x05 0x00 0x00 0x00`
  - `16 05 00 00 00 05 00 01 00 00` - off (current setting)
  - `16 05 00 00 00 05 00 00 00 00` - on (Dell default)
- Turn the response off:
  `ipmitool raw 0x30 0xce 0x00 0x16 0x05 0x00 0x00 0x00 0x05 0x00 0x01 0x00 0x00`
  The reply `16 05 00 00 00` confirms the write.
- Turn the response on again (Dell default):
  `ipmitool raw 0x30 0xce 0x00 0x16 0x05 0x00 0x00 0x00 0x05 0x00 0x00 0x00 0x00`

> **Warning:** `raw` sends the bytes without a check. A wrong byte can change a different iDRAC setting. Copy the commands, and run the check command after each change.

### How the bytes work

Dell does not document these bytes. A comparison of the three commands shows the layout:

- `0x30` - the command category for vendor (OEM) commands.
- `0xce` - the Dell command number.
- The next byte - `0x01` reads the setting, `0x00` writes it.
- `0x16 0x05 0x00 0x00 0x00` - identifies the setting.
- The last five bytes - the value. The middle byte is `0x01` for off and `0x00` for on.

### Persistence

The setting is stored in iDRAC, not on the host. A Proxmox reinstall does not change it. Check it again after an iDRAC firmware update or a reset of iDRAC to its defaults.

### Baseline readings

Read on 2026-11-28 at idle, before the GPU was installed:

- `ipmitool sdr type fan` - all six fans at about 3,000 RPM.
- `ipmitool sdr type temperature` - inlet 21 °C, exhaust 29 °C, CPU 1 41 °C, CPU 2 42 °C.

Read on 2026-12-06 at idle, with the GPU installed:

- `ipmitool sdr type fan` - all six fans at 2,880–3,120 RPM.
- `ipmitool sdr type temperature` - inlet 21 °C, exhaust 30 °C, CPU 1 39 °C, CPU 2 37 °C.

The GPU did not increase the idle fan speed. If the fans run much faster than 3,000 RPM at idle, run the read-only check command above.

## GPU (Intel Arc A310)

An Intel Arc A310 (ASRock, PCI address `06:00.0`, ID `8086:56a6`) does the video work of Plex transcodes: decode, scale, HDR-to-SDR tone mapping and encode. It was installed on 2026-12-06. The iDRAC fan response for third-party cards is off. See **iDRAC Fan Response (IPMI)**.

The host's `i915` driver owns the card. The Plex container (CT 101) gets only the render device, `/dev/dri/renderD128`. This is not PCI passthrough, so other containers can use the card too. A VM can use the card only with PCI passthrough, and then the host and all containers lose it.

### Configuration

- Host driver: `i915`. The kernel also has the newer `xe` driver, but `xe` is not the default for this card and lacks some media support. Keep `i915`.
- Firmware: GuC 70.53.0 and HuC 7.10.16. The GPU encoder needs the HuC.
- CT 101 device line (in `pct config 101`): `dev0: /dev/dri/renderD128,gid=993`. `993` is the GID of the `render` group inside the container, not on the host.
- The `plex` user in CT 101 is a member of the `render` group.
- Plex: Settings → Transcoder → Hardware transcoding device = `Intel DG2 [Arc A310]`. Plex needs Plex Pass for hardware transcodes.

### Checks

Run these commands in the pve-1 shell as root.

- `lspci -nnk -s 06:00.0` - must show `Kernel driver in use: i915`.
- `dmesg | grep -i huc` - must show `HuC: authenticated for all workloads`.
- `ls -l /dev/dri/by-path/` - `pci-0000:06:00.0-render` must point to `renderD128`. If the name is different, change `dev0` to the new name.
- `pct exec 101 -- ls -l /dev/dri` - `renderD128` must show the group `render`.

During a hardware transcode, the Plex dashboard shows `(hw)` next to the transcode, and the **Video** load in the GPU Details row of the pve-1 Summary rises above 0% (see **PVE-mods**).

### Set up the container again

Use this procedure after a rebuild or a restore of CT 101. Run all commands in the pve-1 shell as root.

1. `pct exec 101 -- getent group render` - read the GID, the third field (for example `render:x:993:`).
2. `pct set 101 -dev0 /dev/dri/renderD128,gid=<GID>`
3. `pct exec 101 -- usermod -aG render plex`
4. `pct reboot 101` - Plex stops for about one minute.
5. `pct exec 101 -- ls -l /dev/dri` - if `renderD128` shows `nogroup` or a number, the GID in step 2 is wrong.
6. In Plex, select the GPU in Settings → Transcoder → Hardware transcoding device.

### Test results (2026-12-06)

Each test ran on the GPU, with no fallback to the CPU:

- SDR: HEVC 1080p to 720p.
- HDR to HDR: a 4K HDR10 film to a browser that can show HDR.
- HDR to SDR: a 4K HDR10 film to a client that can play only H.264. Plex uses `tonemap_opencl` with the Hable curve. The output frame matched a CPU-tone-mapped frame in brightness and color.
- AV1 decode: AV1 1080p to 720p.

### Known limits

- Burned-in subtitles use the CPU. Plex prepares the subtitle image on the CPU for each frame, and the GPU lays it over the video. PGS subtitles cost the most. With PGS subtitles, an AV1 transcode ran at 1.2–3× real time. Without subtitles, it ran at about 6×.
- Plex does not officially support Arc GPUs (Plex staff, forum post of June 2024). The card works through VAAPI. HDR tone mapping on Arc broke in some 2024 Plex versions.
- After a Plex update, test tone mapping again. Play an HDR film on a client that cannot show HDR. The dashboard must show `(hw)`, and the picture must not be too dark.

## PVE-mods

[PVE-mods](https://github.com/Meliox/PVE-mods) patches the Proxmox web UI. Its `node_info` module adds these rows to the pve-1 Summary tab:

- CPU temperatures, from `lm-sensors`.
- GPU Details: the engine load, clock, power, temperature and fan of the Arc A310, from `intel_gpu_top` and the `i915` sensors. The info icon on the row opens a live window.
- Storage health (SMART). A separate service, `pve-mods-storage-smart.service`, reads the HDDs every 30 minutes. It does not wake HDDs that have spun down.

The sensor and GPU collectors run only while a Summary page is open. They read new values every second, and they stop 10 seconds after the last request.

Version 2.3.2 was installed on 2026-12-07 from the PVE-mods APT repository (`/etc/apt/sources.list.d/pve-mods.sources`, key `/etc/apt/keyrings/pve-mods.gpg`). `apt full-upgrade` updates it with the other packages. The old v1 script (`pve-mod-gui-sensors.sh`) is not used any more.

### Settings

- `pve-mods-configure` - the wizard. It turns modules on and off, and it applies the patches. Run it in the pve-1 shell as root.
- On: `node_info` and "Auto re-patch on PVE upgrade". All other modules are off.
- Configuration files: `/etc/pve-mods/pve-mods.conf` (the modules that are on) and `/etc/pve-mods/conf.d/node_info.conf`.
- After a change, reload the Proxmox page with Ctrl+F5.

### Proxmox updates

A `pve-manager` update replaces the patched files. "Auto re-patch on PVE upgrade" adds a dpkg trigger that applies the patches again at the end of the update.

If a patch does not fit the new Proxmox version, PVE-mods reverts the module and marks it `incompatible`. It tests the module again after the next pve-mods or Proxmox update. On 2026-12-07, `node_info` did not fit pve-manager 9.2.11. It applied after the update to 9.3.1.

To check that the patches are in place, run `dpkg -V pve-manager`. The list must include `pvemanagerlib.js` and `Nodes.pm`, because the patches change these files.

An apt hook from a different source removes the subscription nag after each update (`Removing subscription nag from UI...`). Keep the PVE-mods Nag Screen module off, so that two tools do not change the same file.

### Intel GPU permission

The Proxmox web service runs as `www-data`, not root. To read the GPU counters, `intel_gpu_top` needs the `CAP_PERFMON` capability. PVE-mods sets it, and sets it again after an `intel-gpu-tools` update. This is a privilege increase for `www-data`, a network-facing account. It was accepted on 2026-12-07.

- `getcap /usr/bin/intel_gpu_top` - must show `cap_perfmon=ep` while Intel GPU monitoring is on.
- To remove the capability, turn off Intel GPU monitoring in `pve-mods-configure`.

### Uninstall

1. `apt-get remove pve-mods` - reverts all patches and keeps the configuration.
2. To also delete the configuration, run `apt-get purge pve-mods`.
3. Remove the repository: `rm /etc/apt/sources.list.d/pve-mods.sources /etc/apt/keyrings/pve-mods.gpg`
4. `apt update`
