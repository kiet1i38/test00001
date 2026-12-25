# m-tui

A Textual terminal UI for Facebook Messenger with a native Go protocol helper. It does not scrape the DOM. A browser is used only for the explicit interactive sign-in flow.

## Windows x64

**[Download Windows x64 (portable ZIP)](https://github.com/ng-th-prj/m-tui/releases/download/windows-v0.1.0/m-tui-windows-x64.zip)** — includes the launcher and runtime. If you cloned the **m-tui-window** branch or used **Code → Download ZIP** on that branch, open [Windows](Windows/) and run [m-tui.exe](Windows/m-tui.exe) with the entire [\_internal](Windows/_internal/) folder beside it. Downloading the EXE alone will not work.

Extract the entire `m-tui-windows-x64.zip` to a writable local NTFS folder. Double-click **m-tui.exe**. Keep the _internal directory beside it. The portable app includes Python and the Go helper.

- Press **1** to sign in. Windows tries installed Google Chrome first, then Microsoft Edge, using a temporary profile separate from your normal browser. If neither is found, it reuses a compatible Chromium or downloads it once. Complete Facebook sign-in and any verification in the visible browser. Type **y** in the terminal to save the session.
- Press **2** or Enter to open Messenger with the saved session via `www.facebook.com`. Ctrl+Q returns to the menu.
- Press **3** to try the offline demo.
- With a saved session, **4** starts encrypted history restore and **5** tries the alternate `web.facebook.com` host. Enter the PIN only at the prompt.
- Press **0** to exit. Enter selects the displayed default.

The packaged app keeps its files beside the executable. The session is in `data\m-tui\cookies.json`, account databases and media are under the same directory, and optional fallback Chromium is in `data\chromium`. Message history is stored in plaintext. Keep this folder private and distribute only the clean release ZIP. Close the app before removing its folder to delete portable data. Separately saved attachments and older installations' AppData and home-directory caches remain in place. The portable version does not import them.

For command-line use, pass --chat, --demo, login or restore to m-tui.exe. Windows Terminal is recommended. Install optional ffmpeg, ffprobe and mpv on PATH for media playback.

### Windows development

From a source checkout, install `uv` and Go with toolchain downloads enabled. The build script uses an existing cgo compiler or downloads Zig into the local virtual environment when GCC and CC are absent. The initial build may take several minutes. The demo runs without a Go build. Source runs still use %LOCALAPPDATA%\m-tui and %USERPROFILE%\.cache\m-tui unless XDG overrides are set.

```powershell
.\tools\windows.ps1 demo
.\tools\windows.ps1 build
.\tools\windows.ps1 test
.\tools\windows.ps1 package
```

The package command rebuilds the Windows distribution in `dist\m-tui` and creates `dist\m-tui-windows-x64.zip`. Keep personal files outside the build output. Use `.\tools\windows.ps1 login` and `.\tools\windows.ps1 run` to use the source version. Run login only when you want to connect your own account.

## Build

Requirements: `uv`, Python 3.11 or newer, Go 1.27.5, and a cgo C compiler.

```sh
uv sync
go build -o bin/m-tui-protocol ./native
uv run m-tui --demo
```

The demo is offline and uses seeded conversations. Live use requires the native binary built above.

## Messenger setup

### Personal Facebook login (one time)

On Windows, run the login command directly. On other systems install Chromium first:

```sh
uv run playwright install --no-shell chromium
uv run m-tui login
```

The login command opens a **visible** browser window so you can sign in to your own personal Facebook account and complete any verification. The browser is used only for this explicit sign-in step, not for normal startup, message retrieval, or DOM scraping. m-tui does not read or enter your password. A regional sign-in may redirect to `https://web.facebook.com/`; leave that logged-in home page open for detection. After detection, the browser closes and the terminal asks for explicit confirmation before saving the fresh session or replacing existing credentials. Declining makes no changes.

After login succeeds, start the client directly each time:

```sh
uv run m-tui
```

The session cookies are saved locally as `${XDG_CONFIG_HOME:-~/.config}/m-tui/cookies.json` (directory `0700`, file `0600`) and reused on later runs. Quitting `m-tui` does not log out or remove the session. Meta can revoke or expire it; if that happens, repeat the login command. Keep this file private and never commit it.

Public Page OAuth does not provide access to a personal Messenger inbox; a Page token is not a substitute for personal Facebook login.

### Optional manual credentials

Instead of browser login, you can manually provide your **own** `facebook.com` cookies:

```sh
uv run python -m m_tui.setup
```

The setup command uses a hidden terminal prompt for a cookie header or JSON object and accepts no credential arguments. It requires a digit-only `c_user` identifying a positive signed 64-bit user ID, plus non-blank `xs` and `datr` values. All cookie names and values must be non-empty strings. Matching the native Go validator, names reject `=`, `;`, `,`, spaces, tabs, and CR/LF; values reject `;`, CR/LF, and NUL. The default hidden prompt requires an interactive TTY and refuses non-TTY input instead of using getpass's echoing fallback. The command asks before replacing existing credentials.

Cookies are private credentials. They are saved atomically as `${XDG_CONFIG_HOME:-~/.config}/m-tui/cookies.json`, with the `m-tui` directory set to `0700` and the file to `0600`. Never commit or share this file.

### Optional encrypted-history restore (one time)

Scroll up in an encrypted chat for older history; if registration is needed, the app shows a PIN box. To register separately, run:

```sh
uv run m-tui restore
```

Both routes use Messenger secure storage. The `restore` command prompts for your private PIN in the terminal and accepts no PIN argument or environment variable. Never put the PIN in command-line arguments, environment variables, scripts, logs, or source code, and never share it.

Restore is optional and normally needed once. Then start `uv run m-tui` normally. Opening a supported encrypted chat fetches up to the latest 50 supported items; scrolling up requests older pages. This is not a complete archive: older, unsupported, or unavailable items may be missing.

## Controls

Available keys:

| Key | Action |
| --- | --- |
| `/` | Search |
| Enter | Open a search result, send the composed message or reply, or leave message selection |
| Up | From the composer, select the latest message; move up within the message selection. When the message area or nothing has focus, selects the newest message |
| Down | Move down within the message selection; on the newest message, returns to the composer. When nothing is selected and the message area or nothing has focus, returns to the composer (draft kept) |
| Left/Right | Move between tiles in a group or photos in the popup; seek the selected audio or playing video by 5 seconds (or click/drag its seek bar) |
| `c` | Copy the selected message, or only the text selected with the mouse |
| `r` | Reply to the selected message; the reply bar shows the captured target |
| `g` or click on a reply quote | Go to the original message of the selected reply |
| `e` | React to the selected message with the emoji picker; Backspace removes your existing reaction |
| `u` | Unsend the selected own message after an explicit confirmation (Cancel is the default) |
| `o` or double-click | `o` enlarges a photo, opens a received view-once photo once after confirming, plays/pauses a video/GIF or audio inline, or retries a failed media download; double-click enlarges a photo, video or GIF, and a click outside closes it |
| `f` | Open the selected video in full-screen mpv at the current inline position |
| Esc | Stop inline playback first (keeping the message selected), then leave message selection, cancel the reply bar, or go back; the composer draft is preserved |
| Ctrl+r | Refresh |
| Ctrl+q | Quit |
| F2 | Open the emoji picker and insert an emoji at the cursor |
| F3 | Choose a JPEG or PNG image to send |
| F4 | Choose a document or other file to send |
| `Ctrl+v` / paste | Stage a copied image or file (or drop files onto the terminal) above the composer; Enter sends staged items in order, Backspace on an empty box removes the last, Esc clears |
| F5 | Save an attachment, suggesting a free name in your Downloads folder; nothing is overwritten |
| F6 | Cycle staged JPEG/PNG/WebP/MP4 items through view-once modes (normal, once, replay); clicking a chip's `view:` label cycles that item |

View once opens the photo or video once (replay: twice) and works in encrypted chats only, so the staged `view:` label is offered only in an encrypted chat (a mode already set stays visible). The recipient can still screenshot or photograph it.

Clicking a message selects it. Typing a printable character while the message area or nothing has focus (and no message is selected) focuses the composer and inserts that character; `/` still opens search.

Message selection is tied to the message ID, so refreshes do not move it to a newer message. While the composer is focused, letters including `r`, `e`, and `u` remain ordinary text. Replies show a quoted preview, reactions appear below their message, and encrypted unsent messages remain as dimmed `Message unsent` tombstones. A reply to a photo, video or GIF shows a small still picture under its quote. Regular-chat unsend removes the message from the local cache.

### Shared links

Supported Messenger share cards show the caption or title and a web address in the message. Select the message and press `c` to copy it, or highlight just the address with the mouse before pressing `c`. When Messenger supplies a usable preview image, it appears alongside the link using the normal image viewer. For messages without attachments, the viewer can request a YouTube video thumbnail or GitHub repository card directly from i.ytimg.com or opengraph.githubassets.com. This exposes your IP and the video ID or repository name to that provider, including in encrypted chats. Set M_TUI_DISABLE_LINK_PREVIEWS=1 before launch to disable these external requests. Previously omitted shares appear when Messenger returns them again during sync or history loading.

### Loading older messages

Older messages load only on explicit user action, never automatically when a chat opens. Scroll the mouse wheel up, press PageUp or Home while the message view is already at the top, or press Up when the oldest message is selected (or in an empty chat with the message view focused). One request runs at a time per chat; after each request finishes, a new scroll or key press is needed before another starts.

A status row above the message list shows `Loading older messages…` while a request runs, `Start of conversation` when no older messages remain, or a short error with `scroll up to retry`. An empty chat shows `Scroll up to load messages`. When older messages are prepended, the message that was at the top stays at the same screen row, and the current selection and composer draft are preserved.

For encrypted chats, the first older-history request may ask for your 6-digit Messenger PIN. This is needed once on this computer to register the device for encrypted history. The PIN dialog masks the input, accepts digits only, and never logs, stores, or displays the PIN. One Enter sends exactly one restore attempt; the PIN is never resent automatically. If the PIN is wrong, the dialog shows the attempts remaining. If no attempts remain, the account must be fixed in Messenger before history can load here.

### Inline media

Photos and videos appear directly in the message list. Photos sent together appear side by side in wrapping tiles: parts of one message always group; consecutive messages from one sender can group within 60 seconds with known timestamps and no real caption or reply. Images are rendered with the best available terminal graphics protocol (kitty/TGP on Ghostty, sixel where supported, coloured half-blocks otherwise). Videos and animated GIFs show a poster frame with a `▶ video m:ss, press o to play` hint.

- `o` on a photo opens a larger modal view; Esc closes it and frees its terminal image.
- `o` on a video plays inline in the poster's exact cell box, with sound when an audio track and mpv are available. The chat remains visible and usable. `o` again pauses/resumes; the first Esc stops and restores the poster without clearing selection. Playback ends back at the poster.
- GIFs loop inline and silently until stopped. Only one inline video plays at a time; starting another stops the first. Active hints show position/duration and update twice per second without rebuilding the message.
- A video, GIF or audio that scrolls fully off screen is stopped; partial overlap keeps playing.
- Inline frames are decoded by ffmpeg at a target 15 fps into a bounded queue. Ghostty/kitty uses two alternating image ids, raw zlib-compressed RGB, and atomic transmit/switch/delete writes through Textual's driver. Other terminals use coloured half-blocks at about 8 fps.
- `f` on a selected video opens the full-screen mpv view at the current position. Full-screen mpv uses `--vo=kitty` when kitty graphics are available and `--vo=tct` otherwise; `q` or Esc returns to the same chat position.
- Downloads and decodes run only near the viewport, visible first, then by distance. Images, videos and audio up to 16 MiB auto-download one at a time, including your own messages; documents never do. Idle audio rows show `▶ name  m:ss   o plays, F5 saves`, playing rows show a progress bar; document rows `▤ name   TYPE, size   F5 saves`.
- Press `o` to retry failed downloads. `unknown attachment for this conversation` errors retry after a later refresh, up to 3 attempts; other errors never retry automatically.
- Encrypted photo/video links expire after 30 days and refresh through the restored history device. If that fails, the app shows `photo or video link expired; restore history with your PIN to load it`, `no longer available on Messenger`, or `could not refresh the expired photo or video link; press o to retry`.
- A received view-once photo stays a label until you confirm with `o` (or double-click); the sender is told the moment it is requested, it is shown once full screen with no save, copy, zoom or external viewer, and it is never cached, thumbnailed or written to a temporary file. While the helper holds the picture the row reads `[View-once photo: press o to open]` (replay: `[Replay photo: press o to open]`); when it cannot open it, the helper's own label stays. Replay photos can be opened twice, and the confirmation says `This photo allows a replay.` when this session never saw how many openings are left. Terminal screenshots cannot be detected, so that part stays your responsibility.
- Refreshes, reactions, new messages, typing, scrolling, and sending do not restart the player. Modal dialogs pause it. Chat changes, unsend, resize, errors, and quit clean up decoder/audio children, IPC sockets, and terminal image ids; resize restarts at the same position and new cell size.

Media is cached in `${XDG_CACHE_HOME:-~/.cache}/m-tui/media` (directory `0700`, files `0600`, atomic writes). File names are SHA-256 hashes of the thread and attachment IDs — never raw IDs or sender-supplied names. The disk cache is capped at 200 MiB, oldest files first; decoded photos and posters share a 96 MiB budget, retaining wanted images above it. Cached media is deleted when its message is unsent.

Media is treated as untrusted: types are detected from content (magic bytes), image decoding is capped at 40 MP with DecompressionBomb warnings treated as errors, and ffmpeg/ffprobe run with a timeout, `-nostdin`, and `-protocol_whitelist file,pipe`. Inline children use argument lists and absolute cache paths; audio mpv has a private `0700` IPC directory, and Linux children receive a parent-death signal through an exec wrapper rather than `preexec_fn`.

**Optional tools:** `mpv` (for audio and full-screen playback) and `ffmpeg`/`ffprobe` (for posters, metadata, and inline frames) are optional. Without mpv, inline video plays silently with a monotonic clock and says so once; F5 save still works. Without ffmpeg, `o` uses the existing full-screen mpv path and videos show a generic hint instead of a poster frame. If both are missing, the app shows a clear error. `wl-clipboard` (`wl-paste` on Wayland, or `xclip` on X11) is optional for pasting clipboard images and copied files with `Ctrl+v`; without it, pasting and file drops still work for paths the terminal provides directly.

Text messages support Unicode, including emoji. Image attachments must be JPEG or PNG; file attachments can be documents. Attachments are limited to 16 MiB per file.

## Protocol, storage, and limitations

The native helper uses `go.mau.fi/mautrix-meta` `v0.2612.0`: `messagix` `LoadMessagesPage` bootstraps the session, then LightSpeed sockets and whatsmeow handle encrypted chats.

Login session data is saved locally. Encrypted device state is persisted in SQLite at `${XDG_CONFIG_HOME:-~/.config}/m-tui/encrypted/<user-id>/whatsmeow.db`. The local message cache is a separate **plaintext SQLite** database at `${XDG_CONFIG_HOME:-~/.config}/m-tui/encrypted/<user-id>/messages.db`, beside the encrypted device state. Their directory is set to `0700`, and the databases plus any `-wal`/`-shm` files are set to `0600`.

The message cache uses schema version 3, migrating versions 1 and 2 in place without dropping rows; older builds cannot open it. It persists contacts, thread metadata and aliases, participant nicknames, messages, reply targets, per-sender reactions, unsent tombstones, and encrypted media download references. It keeps the existing bounds of 200 messages per thread, 500 threads, 256 regular attachment references, 1,024 participant nicknames, and 128 encrypted media references, and prunes persisted rows to the applicable bounds. Regular attachment CDN URLs, cookies, and tokens are not written to `messages.db`; regular attachments whose URLs are unavailable after a restart render as generic attachment messages. With the app closed, deleting `messages.db` clears the local message cache without deleting the encrypted device state. Treat session, cookie, encrypted device, and message cache files as private, and never commit or share them.

`M_TUI_DEBUG_LOG` names an optional file for timestamped encrypted-event diagnostics. The logger writes only fixed event kinds/reasons and a sanitized resign-refusal enum, never message text, IDs, JIDs, or emoji.

### Regional hosts and known group links

`M_TUI_FACEBOOK_HOST` accepts exactly two case-sensitive host overrides:

- `web.facebook.com` (default for source builds)
- `www.facebook.com` (default for Windows portable)

For example, `M_TUI_FACEBOOK_HOST=www.facebook.com uv run m-tui` selects the `www` host. Values other than those two exact hostnames, including URLs with a scheme or path, fall back to `web.facebook.com`.

For a known encrypted group link, `M_TUI_GROUP_ID` selects the group by its canonical positive signed 64-bit decimal ID: digits only, with no leading zeros, sign, or whitespace. Replace the placeholder below with the digits from the known group link; do not use a group name, invite URL, or arbitrary conversation ID:

```sh
M_TUI_GROUP_ID='<positive-decimal-group-id>' uv run m-tui
```

At startup, m-tui asks Messenger to confirm the group identity and title before adding it to the inbox. Invalid, unconfirmed, or conflicting identities prevent startup rather than guessing which group to use. These settings contain configuration only; do not add personal data to documentation or command examples.

For an encrypted direct `/e2ee/t/` link, `M_TUI_DIRECT_ID` accepts the positive decimal number from that link:

```sh
M_TUI_DIRECT_ID='<positive-decimal-direct-id>' uv run m-tui
```

This is only needed the first time the link-opened chat is added. Later starts keep that chat in the inbox through the local cache without the environment variable. Using the variable again still performs the same identity and conflict validation.

History combines fresh sync and live events with the local cache, so earlier messages can reopen after a restart; each thread is still refreshed once per session. Encrypted history may be incomplete when older messages are not returned or the encrypted transport is unavailable. Regional login through `web.facebook.com` and inbox startup have been verified. There is no guarantee of message delivery; a send, reply, reaction, or unsend may fail or remain unconfirmed. The client never retries these actions automatically, so check the conversation before retrying. This is unofficial software and may break or carry account and terms-of-service risk.

## Testing

Run the offline checks from the project root:

```sh
uv run python -m pytest
go test ./...
uv run m-tui --demo
```

For an opt-in check against one exact encrypted test conversation, replace the generic placeholders below with its numeric thread ID and exact NFC-normalized title:

```sh
uv run python tools/live_check.py --thread '<digits>' --expect-title '<exact-title>'
uv run python tools/live_check.py --thread '<digits>' --expect-title '<exact-title>' --send
```

The default is a dry-run: it performs only the conversation lookup and sends nothing. `--send` explicitly sends two short text messages (a greeting and an emoji), a generated PNG, and a generated text document after the exact encrypted-thread match; temporary fixtures are removed afterward. The tool prints no conversation data and does not retry failed sends automatically. Use only a test conversation: `--send` delivers real content.
