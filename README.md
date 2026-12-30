# factorio-zone-sync

A Python 3.11+ CLI to prepare and synchronize local Factorio mods with
[Factorio Zone](https://factorio.zone/), and to upload and back up saves.

This is an unofficial tool, not affiliated with Factorio Zone or Wube Software. It
uses the same undocumented interface as the website, which may change at any time.

## Features

- **Mod sync:** uploads missing mods and enables or disables remote mods to match your
  local Factorio installation. Shows a preview unless you add `--apply`.
- **Startup settings:** uploads `mod-settings.dat` when it has changed.
- **Smaller uploads:** strips graphics and sounds from the uploaded copies; your local
  mods stay untouched.
- **Cleanup:** optionally deletes remote mods that you no longer use.
- **Save upload:** pick a slot and a recent save from lists, or name them directly.
  Asks before replacing a save and can back it up first.
- **Save backup:** downloads a slot to a file with a timestamp in its name.
- **Token storage:** on Windows, optionally stores your login token encrypted.

## Install

The tool is installed with [uv](https://docs.astral.sh/uv/). You do not need to install
Python yourself: uv downloads a suitable version if none is found. Git is not needed either.

On Windows, install uv, then open a new terminal so that `uv` is found:

```powershell
winget install --id astral-sh.uv -e
```

On macOS and Linux, use `curl -LsSf https://astral.sh/uv/install.sh | sh` instead.

Then install the tool from the current source on GitHub:

```powershell
uv tool install https://github.com/leonard84/factorio-zone-sync/archive/refs/heads/master.zip
uv tool update-shell
```

`update-shell` adds uv's tool directory to your `PATH`. Open a new terminal afterwards.

If you do not want to change your `PATH`, skip `update-shell` and run the tool by its full
path. `uv tool dir --bin` prints the directory, by default `%USERPROFILE%\.local\bin`:

```powershell
& "$(uv tool dir --bin)\factorio-zone-sync" sync
```

Or run it without installing it, which only needs uv:

```powershell
uvx --from https://github.com/leonard84/factorio-zone-sync/archive/refs/heads/master.zip factorio-zone-sync sync
```

To update, install again with `--reinstall`:

```powershell
uv tool install --reinstall https://github.com/leonard84/factorio-zone-sync/archive/refs/heads/master.zip
```

To remove it, run `factorio-zone-sync logout` to delete a stored token, then
`uv tool uninstall factorio-zone-sync`.

## Synchronize mods

```powershell
# Preview the changes
factorio-zone-sync sync

# Apply them
factorio-zone-sync sync --apply
```

`sync` previews changes by default. `--apply` uploads missing mods, enables the
local enabled set, and disables other remote mods. Stop the server before applying.
Previews read local mod metadata without preparing ZIPs. With `--apply`, each
archive is prepared only when its upload is needed; matching mods are skipped
unless `--refresh` is set. Startup settings are uploaded only when they changed.
The CLI never starts or stops your server. Use `--prune --apply` to delete other
remote mods instead of disabling them. Uploads happen before disabling/deleting
older mods. Old copies of the startup settings are always deleted, after any new
ones are uploaded. Operations are sequential and stop at the first error; changes already
completed are not rolled back. Rerun the preview after a failure.

Output uses 📦 for uploads, ✅ for enabled mods, ⏸️ for disabled mods, and 🗑️
for deletions. The bottom summary shows remote mods and active (remote enabled)
mods, uploads, enable/disable changes, and separate deletions. Preview counts
describe planned actions against the current remote state; applied counts describe
completed operations and the resulting state. Settings count as one remote mod
and one upload. An incomplete run reports confirmed operations and the last
received remote state. Uploads that automatically enable a mod do not count as
an additional enable operation; any explicit enable request does.

## Authentication

The CLI needs the `userToken` that the website keeps in your browser. To copy it with a
bookmarklet, create a bookmark with this text as its URL:

```text
javascript:(()=>{const t=location.origin==='https://factorio.zone'&&localStorage.getItem('userToken');if(!t){alert('No userToken found. Open https://factorio.zone first.');return}navigator.clipboard.writeText(t).then(()=>alert('userToken copied. Treat it like a password.'),()=>prompt('Copy the userToken:',t))})()
```

Then open Factorio Zone in the browser profile holding your server and click the bookmark.
It only reads the token and copies it to the clipboard; nothing is sent anywhere. If the
browser blocks clipboard access, it shows the token so that you can copy it yourself. Copy
something else afterwards, and note that a clipboard history (Windows: `Win+V`) may keep it.

To do it by hand instead, open developer tools and find `userToken` under
Application/Storage → Local Storage → `https://factorio.zone`.

Paste the token at the CLI's hidden prompt. Alternatively, supply the
`FACTORIO_ZONE_USER_TOKEN` environment variable.
The CLI does not accept the token as a command-line argument.
Treat the token as a password: it grants access to your Factorio Zone account.

On Windows, you can store the token instead of entering it each time:

```powershell
# Prompt for the token and store it (rerun to replace it)
factorio-zone-sync login

# Remove the stored token
factorio-zone-sync logout
```

The token is encrypted with the Windows Data Protection API (DPAPI) and saved to
`%LOCALAPPDATA%\factorio-zone-sync\token.dpapi`. Only your Windows account can
normally decrypt it, but any program running as you can do so too. `login` does not check
the token with Factorio Zone. The token is stored only when you run `login`.
Lookup order is the environment variable, the stored token, then the prompt.

## Commands

```powershell
# List remote mods (no local mods required)
factorio-zone-sync list

# Choose another Factorio mods directory
factorio-zone-sync sync --mods-dir 'D:\Games\Factorio\mods'

# Re-upload even when the remote title/version matches
factorio-zone-sync sync --refresh --apply

# Prepare ZIPs for manual upload without logging in
factorio-zone-sync prepare --output .\out

# Retain graphics/audio instead of stripping them
factorio-zone-sync prepare --keep-assets --output .\full-mods
```

### Saves

```powershell
# List the save slots
factorio-zone-sync saves

# Choose a slot and a local save from lists, then upload
factorio-zone-sync upload-save

# Upload a save by name (or path) to slot 4
factorio-zone-sync upload-save 'My Save' 4

# Choose a slot from a list and back it up
factorio-zone-sync backup-save

# Back up slot 4 to a local file with a timestamp in its name
factorio-zone-sync backup-save 4
```

Without arguments, `upload-save` asks for a slot, then lists local saves with the most
recently modified first. With only a save, it asks for the slot. Enter `q` to cancel.
It uploads immediately after the last choice; there is no preview.

If the slot is occupied, it asks before replacing the save: `y` deletes the old save
permanently and uploads the new one, `b` backs up the old save first (like
`backup-save`, into the saves directory), and anything else cancels. The site cannot
overwrite a save directly, so if the upload fails after the deletion, the slot stays
empty until you upload again. Without a terminal, occupied slots are refused.

Stop the server before uploading. Saves must be under
96 MiB, or 256 MiB for accounts that donated. The result is verified through a fresh
login. Names are looked up in the `saves` directory next to the default mods
directory; use `--saves-dir` to choose another.

`backup-save` downloads the slot to `<name>_<YYYYMMDD-HHMMSS>.zip`, using the name
shown by the site and the local time of the download. Files go to the same `saves`
directory, so Factorio can load them; use `--output` to choose another. The slot is
left unchanged, existing files are never overwritten, and the size and content are
checked before the file gets its final name. Stop the server before downloading.

The default mods directory is `%APPDATA%\Factorio\mods` on Windows,
`~/Library/Application Support/factorio/mods` on macOS, and `~/.factorio/mods`
on Linux. `--timeout` sets how long to wait for the network or the site without progress,
in seconds (default 60). Uploads may take longer in total while data keeps flowing.

## Preparation and matching

- Reads enabled entries from `mod-list.json`, honors explicit version pins,
  and otherwise picks the highest numeric installed version. Disabled mods are omitted.
- Supports ZIP mods; an enabled unpacked mod without a matching ZIP is reported
  as missing. Base and bundled DLC mods are excluded from uploads. Select DLC
  options on the website: the frontend sends those separately when starting a server.
- Uploads each mod as `<name>_<version>.zip`, the only filename Factorio accepts. Earlier
  versions of this tool sent `mod.zip`, so servers failed to start with "Filename of mod
  … doesn't match the expected …". To repair such uploads, run `sync --refresh --apply` once.
- Strips PNG/JPG/JPEG/WAV/OGG files and `.git` entries to reduce the upload size.
  Original files remain untouched. `--keep-assets` preserves all archive entries.
- Packages `mod-settings.dat`, if present, as a mod with generated metadata. Its version
  is a fingerprint of the file's content. The site shows the version, so sync can skip
  unchanged settings. Changes made to the settings on the server are not detected;
  use `--refresh` to upload the local settings anyway.
- Rejects prepared files at or above the site's 256 MiB upload limit. Preview
  does not calculate stripped sizes; this check happens during preparation.
- Matches the remote `text` field against `info.json` title + version. The site
  exposes no content hashes or internal mod names. Same-version content
  changes require `--refresh`. If several remote copies match, the newest is kept.
- Uploading an existing title + version adds a second copy on the site. After a
  successful upload, sync disables the older copies, or deletes them with `--prune`.
  Startup settings are the exception: all copies except the current one are
  permanently deleted, even without `--prune`.
- Sync prepares one upload at a time in a temporary directory, removed after that
  upload (including on failure). Preparation runs in a worker thread so the
  WebSocket session can keep receiving events. `prepare` still prepares all
  selected mods and refuses to overwrite
  output archives; use a fresh output directory for each run.

## Development

To run from a clone or an extracted source ZIP, prefix the commands with `uv run` in the
project directory, for example `uv run factorio-zone-sync sync`. uv creates the `.venv`
environment with the versions recorded in `uv.lock`; there is no need to activate it.

Run the tests with:

```powershell
uv run --locked python -m unittest discover -s tests -v
```

After changing dependencies in `pyproject.toml`, run `uv lock` and commit
`uv.lock` alongside it. Use `uv lock --upgrade` to intentionally update locked
versions. Build distribution archives with `uv build`.

## Validation and limitations

Tests cover ZIP preparation, selection, plans, and a simulated WebSocket session.
Login, listing, mod and save uploads, save downloads and replacement, disabling, and deleting have
been used against the live service. Whether a server still loads startup settings uploaded with a fingerprint
version has not been verified. If a mod upload is rejected, sync stops
without disabling or deleting existing copies.
The API is inferred from the website (frontend revision 4) and may change. Keep other browser
sessions from modifying mods during a sync. Each upload waits until
the new mod appears in the site's mod list. The service sends none after toggles, so toggles and deletions rely
on its success response. After applying changes, the final enabled set is read through
a fresh login and checked against the local selection.

Archives are rewritten and uploaded in small blocks, so large mods and saves do not
need much memory.

## License

[MIT](LICENSE)
