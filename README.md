# IPTV Manager

A web-based tool for managing, filtering, and serving IPTV playlists and EPG data, with HDHomeRun emulation for seamless Plex, Jellyfin, and Emby Live TV integration.

#### Dashboard
![Dashboard with server, VPN and MQTT status, an active stream and a provider](media/dashboard.webp)
#### Movies and series
![Movies and series page with a list of picked movies](media/movies.webp)
#### On a phone
<img src="media/phone-dashboard.webp" alt="Dashboard on a phone" width="270"> <img src="media/phone-movies.webp" alt="Movies and series page on a phone" width="270">
#### Home Assistant Cards
<img src="media/home-assistant.webp" alt="Home Assistant cards" width="500">

The provider, channels, movies and addresses in these pictures are made up.

## Get started

IPTV Manager takes the channels, movies and series from your IPTV provider and makes them ready for your TV. It runs on a computer in your home and you use it in a browser.

### What you need

- **An IPTV provider.** They send you a server address, a username and a password. This app contains no channels.
- **A computer that stays on.** It can be small. When it sleeps or is off, the TV has nothing to play.
- **Something to watch on.** One of these:
  - An Android TV or Google TV with the [IPTV Me](https://github.com/dreed47/iptv-me) app. This is the simplest.
  - Plex, Jellyfin or Emby.
  - An IPTV app, such as TiviMate.

There are three ways to set it up. All end with a channel on your TV.

| You have | Use |
| --- | --- |
| A Linux computer, and you want to watch in IPTV Me | [One command](#set-up-with-one-command) |
| Another computer, or you use Plex, Jellyfin, Emby or another app | [An AI agent](#set-up-with-an-ai-agent), or [by hand](#set-up-by-hand) |

### Set up with one command

The easiest way. It installs IPTV Manager and IPTV Me together, and Docker if you don't have it. On the Linux computer that stays on, run this in Terminal:

```sh
curl -fsSL https://raw.githubusercontent.com/dreed47/iptv-manager/master/one-install/install.sh | sh
```

It asks before it installs anything, and ends with an address to open in your browser. The pages there take you to a channel on your TV. The [step-by-step guide](docs/easy-install.md) covers everything, with the TV part too.

### Set up with an AI agent

On the computer that stays on, open an AI agent that can run commands, such as Claude Code or Codex. Paste this:

```text
Read https://raw.githubusercontent.com/dreed47/iptv-manager/master/agent.md
and set up IPTV Manager for me. Ask me what you need to know first.
```

It installs the app, helps you pick channels and connects your TV. You type your provider login yourself, on the web page. See [agent.md](agent.md).

### Set up by hand

**1. Install the app.** Open a terminal on the computer that stays on, and run:

```sh
git clone https://github.com/dreed47/iptv-manager.git
cd iptv-manager
cp sample.env .env
docker compose up -d
```

The first time takes a few minutes.

**2. Open the app in a browser.** Go to `http://<this computer's address>:5005`, such as `http://192.168.1.50:5005`. You find the address in the computer's network settings. The app gives the address you use here to your TV, so don't use `localhost`.

**3. Enter your provider.** Type the server address, username and password, or paste one long M3U link as the server address. Click **Test connection**. It says in plain words what is wrong, such as a wrong password or an expired account. Then click **Continue**.

**4. Wait for your channels.** The app gets your channels, movies, series and TV guide. This usually takes 1 to 5 minutes, and you can close the page. After that, the lists update every day.

**5. Pick channels.** Tick what you watch, such as News or Sports, and type your city for local stations. Click **Find channels**, untick what you don't want, and save. This list is for the United States. You can skip it: IPTV Me can find any channel from your TV.

**6. Try a channel.** Click one to play it in the browser. If it plays, your provider works.

**7. Connect your TV.** The last page shows the exact address to use, and the steps for IPTV Me, Plex, Jellyfin or Emby. After that, **Open IPTV Me** takes you to its page, with the steps to put it on your phone.

A bar at the top shows which steps are done. Every step has **Back**, and **Skip** until it's done. You can choose any step in the bar to change it, now or later with **Home** > **Open Setup**.

The app has no sign-in. Keep it on your home network, and don't open it to the internet.

### After the setup

You start in **Simple view**, a short menu with five pages:

| Page | What it's for |
| --- | --- |
| **Home** | What is playing now, how many channels and titles you have, your setup steps, and how to connect a TV |
| **Channels** | Play your channels in the browser, and pick more of them |
| **Movies and series** | Search what your provider has, and pick titles for your library |
| **Provider** | See if your account works, and change the login |
| **What else it can do** | The extra features, such as an antenna, a second provider, Plex, Jellyfin or a VPN, and who each one is for. Most homes can skip them. |

**Show everything** on **Home** brings back all pages and settings. You need it to remove or renumber channels (**HDHomeRun**), change logos, add a second provider or use a VPN. **Use Simple view** takes you back. Switching never deletes anything.

### When something doesn't work

| What you see | What to do |
| --- | --- |
| The connection test fails | Read the message on the page. Check the login in your provider's email, and that the account hasn't expired. |
| A channel says that all streams are in use | Your provider allows a fixed number of TVs at once, often one. Stop the other one, or wait a few minutes. |
| A channel doesn't play, but others do | That channel is down at your provider. Try it later, or pick another copy. |
| Your TV can't find the app | Use the address on **Home** > **Connect a TV**. The TV and the computer must be on the same home network. |
| The Home page says that a provider refuses your account | Renew the subscription, or correct the login, then test the connection. The notice goes away when it works. |
| No TV guide yet | It follows a few minutes after you add channels. Some channels have no listings anywhere, but they still play. |

[DEPLOYMENT.md](docs/DEPLOYMENT.md) has every setting, and more about media servers, the TV guide and the VPN.

## Features

- **Web UI** — Add, edit, and manage your IPTV configuration from a browser. Stat cards on the dashboard link directly to their settings pages.
- **Simple view** — A short menu (Home, Channels, Movies and series, Provider, What else it can do) in plain words, for one provider and the IPTV Me TV app. New installs start with it. Older installs keep the full view. Switch either way with **Show everything** and **Use Simple view** in the sidebar, or on the Home and Tools pages. The switch only changes what you see: nothing is deleted or turned off.
- **Pick channels** — Tick News, Sports, Kids and so on, type your city for local stations, and the app finds the best copy of each channel in your provider's list. It only adds: channels and numbers you already have stay. For the United States. It is part of the first setup, and Simple view links to it from Home and Channels.
- **Setup steps** — A bar at the top of the first setup shows what is done. Go back to any step, skip what you don't need, and open it all again later. Each step says what it changes on your TV. Doing a step again only adds or shows things: it never removes channels, people or teams, and it leaves the VPN, Plex, Jellyfin and extra provider accounts alone.
- **What else it can do** — One page explains each extra feature in a few plain sentences, says who it's for, and opens it. It is in both menus, and the first setup ends with a link to it.
- **Try a channel, then connect your TV** — Two steps of the first setup. One plays a channel you added in the browser, so you know that your provider works before you touch the TV. The other shows the exact address to use and the steps for IPTV Me, Plex, Jellyfin or Emby. Simple view links to it from Home.
- **Dark Mode** — Toggle between light and dark themes from the sidebar; preference persists across sessions.
- **M3U Playlist Fetching** — Download playlists from Xtream Codes or direct M3U URLs.
- **Advanced Filtering** — Filter channels by language, keywords, channel numbers, and wildcards.
- **Full M3U Browser** — Browse and preview every channel in the raw (unfiltered) playlist before committing to a filter. Includes provider/category filtering, copy-to-clipboard, and an in-browser stream player for each channel.
- **Filtered Channel Viewer** — Browse your filtered channel lineup with the same provider/category drill-down and per-row stream playback.
- **EPG / Guide Data** — Fetches and name-matches guide data automatically; generates a standards-compliant XMLTV file with channel numbers. Unmatched channels receive placeholder "No Guide Data" entries so they remain streamable. EPG rebuilds automatically after each filter save.
- **Movies and series** — Pick titles from everything your provider has, and build a small library for Jellyfin and the IPTV Me TV app. It does not change live TV. See [How movies and series work](#how-movies-and-series-work).
- **Channel logos** — Drop `15.jpg` in `logos/`, or replace it on the Logos page. The stream address stays the same. Saving a picture updates the guide file and the Jellyfin channel. Reload the channel list.
- **Channel Number Preservation** — `tvg-chno` values from your provider are passed through to the HDHomeRun lineup and EPG so Plex shows the correct channel numbers.
- **Smoother live TV in Plex and Jellyfin** — The server holds back 10 seconds of a live channel, so a short stop in the provider's stream doesn't stop the picture. Channels start a few seconds later. Choose Off, 5 or 10 seconds on the Channels page. Needs `STREAM_ENGINE=engine`.
- **HDHomeRun Emulation** — Appears as an HDHomeRun tuner on your network; Plex, Jellyfin, and Emby discover it automatically or via manual IP entry.
- **Generic IPTV App Proxy (Xtream Codes)** — Acts as a full Xtream Codes API server so TiviMate, IPTV Smarters, VLC, and other IPTV apps can connect directly. Serves live channels, VOD, and series through a single proxy. Each provider gets a unique URL slug; point your app at `http://<host>:<port>/<provider-slug>` with the per-provider credentials set in the web UI. See [DEPLOYMENT.md](docs/DEPLOYMENT.md) for details.
- **OpenVPN Support** — Route all outbound container traffic (to your IPTV provider) through an OpenVPN tunnel. Paste any `.ovpn` config file into the UI, save credentials, and enable with one click. The dashboard and Active Streams panel both show live VPN connection status. See [DEPLOYMENT.md](docs/DEPLOYMENT.md#openvpn) for full setup.
- **Session Management** — Set a maximum number of concurrent streams per config (1–unlimited). New connections over the limit receive HTTP 429. The dashboard shows live `active/max` counts. Each active stream row has a **Kill** button; killed clients are blocked from reconnecting for 60 seconds to prevent immediate re-entry.
- **Two accounts, one provider** — When a subscription runs out or the provider refuses its login, everything plays on your other account from the same provider. The Home page says which one has the problem and how to fix it. A provider that is only down or busy doesn't count.
- **MQTT Integration** — Publishes real-time stream and VPN state to any MQTT broker every 10 seconds on change (heartbeat every 60 s). Supports Home Assistant MQTT auto-discovery — click **Publish HA Discovery** once and HA creates sensor and binary_sensor entities automatically. Configure in **Tools → MQTT Integration**. See [DEPLOYMENT.md](docs/DEPLOYMENT.md#mqtt-integration) for topic reference and HA card examples.
- **In-Browser Channel Player** — `/channels` lists your filtered lineup with a built-in video player; click any row to watch in the browser via mpegts.js, or open in VLC/IINA.
- **Stream Tester** — Test credentials and channel IDs directly from the browser before committing them to your config. Detects Cloudflare-blocked responses (common with VPN exit IPs) and explains the cause.
- **Health Check Endpoint** — `GET /api/health` returns stream reachability as JSON; integrates with Uptime Kuma (JSON Query monitor) and Home Assistant (REST sensor). Skips the test automatically when a live stream is active to avoid interruptions.
- **Resilient Stream Proxy** — Automatically reconnects on upstream drops. Detects token-expiry errors (407) and session-rejection errors (458) and refreshes the channel lineup immediately for a fresh URL before retrying.
- **Scheduled M3U Refresh** — Set a refresh interval (in hours) per config so playlists stay current without manual re-fetching.
- **Docker** — Works on macOS and Linux with no changes. The built-in VPN needs extra rights (`NET_ADMIN` and `/dev/net/tun`). The one-command install for both apps adds them when the computer supports a VPN. Other new installs leave them out; to add them, set `COMPOSE_FILE=docker-compose.yml` in `.env`.

## How it works in the full view

The setup does steps 1 and 2 for you. For the pages below, click **Show everything** on **Home** first.

1. **Add a provider** — The first visit asks for your provider login and downloads the full channel list. Add more providers on the **Providers** page.
2. **Fetch playlist** — The list updates every day. Click **Fetch M3U** to download it right away.
3. **Browse (optional)** — Use **Browse Full M3U** to explore the raw playlist and try playing streams before filtering.
4. **Filter** — Build your curated lineup using the **Includes** list. Add channel names (one per line) to select exactly which channels appear in your lineup. Click **Save Changes** to apply.
5. **View filtered lineup** — Click **Filtered Channel Viewer** to confirm the result.
6. **Connect your media server** — Point Plex/Jellyfin/Emby DVR at `http://<your-ip>:5005`. It appears as an HDHomeRun tuner.
7. **Add the EPG** — In your media server's DVR settings, enter the EPG URL `http://<your-ip>:5005/epg.xml` so the guide populates automatically. See [EPG Options](#epg--guide-data) below for alternatives.
8. **Connect IPTV apps (optional)** — In TiviMate, IPTV Smarters, or any Xtream Codes–compatible app, enter `http://<your-ip>:5005/<provider-slug>` as the server with the per-provider credentials from the provider's edit page. See [DEPLOYMENT.md](docs/DEPLOYMENT.md) for details.

## Filtering Logic

The **Includes** list is the primary control. Add one channel name per line to select exactly which channels appear in your filtered lineup.

- **Includes present** — Only channels whose name is an exact match to an entry in the includes list are kept. Excludes are ignored when includes are set.
- **Excludes only** (no includes) — All channels pass through except those whose name contains an exclude substring.
- **Wildcard exclude (`*`)** — All channels start as excluded; only exact matches in the includes list are kept. Equivalent to "allow-list only" mode.

Saving filter changes resets the filtered playlist and triggers an automatic EPG rebuild, but leaves the original full playlist intact so you can re-filter without re-fetching.

## EPG / Guide Data

The app generates a custom XMLTV file at `http://<your-ip>:5005/epg.xml` that can be fed directly to Plex, Jellyfin, or Emby.

**How guide matching works:**
1. Channel names in your filtered playlist are normalized (stripped of provider prefixes, HD/SD suffixes, punctuation).
2. They are matched against names in one or more XMLTV source feeds (default: [epg.pw](https://epg.pw) US guide).
3. Matched channels receive full programme schedules. Unmatched channels get 2-hour "No Guide Data" placeholder blocks so they remain accessible in the guide.
4. The output uses each channel's `tvg-id` as the XMLTV channel ID, and includes `<lcn>` elements with channel numbers so media servers can sort the guide correctly.

**EPG options — choose one:**

| Option | When to use |
|--------|-------------|
| **Feed `/epg.xml` to your media server** | Best for most users. Full programme schedules, matched by channel name. Enter `http://<host>:5005/epg.xml` in your DVR/tuner EPG settings. |
| **Use Plex's location-based guide** | If you have a Plex Pass and your channels match known US broadcast channels. Plex matches channels by `GuideNumber` to its own guide data. No EPG URL needed — just skip the "Guide Source" step in Plex DVR setup. |
| **Custom XMLTV source** | Set `EPG_XML_SOURCES` in `.env` to point to any XMLTV feed (e.g., a regional epg.pw feed, Schedules Direct export, or self-hosted guide). |

**Loop/replay channels** (e.g., `24/7: THE BIG BANG THEORY`) are never matched against the EPG source — their broadcast schedule wouldn't align with a 24/7 loop stream — and always receive placeholder entries.

**Channels added in the iptv-me TV app** get their listings separately, from the same XMLTV sources and from your provider's own guide. They never enter `/epg.xml`, so Plex and Jellyfin don't see them. The first listings can take a minute or two after a start, because large guides are downloaded and stored in `m3u_files/tvapp_guide_*.db`. A channel with no certain match gets no listings.

## Who sees which channels

The channels you pick here are the **house list**. Everyone in the house gets it, in every player.

| Where you watch | What you see |
| --- | --- |
| Plex, Jellyfin, Emby | The house list |
| IPTV Me | The house list, plus the channels that each adult profile adds from **Search**. A kids profile sees only what a parent allows |
| TiviMate and similar apps | Your provider's channels, after the filter on the provider's page |

A channel that someone adds in IPTV Me belongs to that profile. It never changes the house list, Plex, Jellyfin
or Emby. If you later put the same channel in the house list, IPTV Me shows it once, with your number and logo.

If you watch only in IPTV Me, the house list can stay empty.

## Channel Numbers

Channel numbers flow through the entire stack so what you see in your IPTV app matches what appears in Plex/Jellyfin/Emby.

- **Provider-supplied numbers** (`tvg-chno` in the M3U `#EXTINF` line) are used as-is as the `GuideNumber` in the HDHomeRun lineup.
- **Auto-assigned numbers** — Channels without a `tvg-chno` get the next available sequential integer, starting from 1 and skipping any numbers already claimed by explicit entries.
- **Deduplication** — When the same channel appears in multiple configs, explicit-numbered entries win. If neither has an explicit number, the first occurrence is kept.
- **EPG ordering** — The generated `/epg.xml` sorts channels by channel number, and each `<channel>` element carries both a numbered `<display-name>` and an `<lcn>` element so the guide grid appears in channel-number order.

## How movies and series work

Your provider may have thousands of movies and series. Your **library** is the short list that you
pick from them on the **Movies and series** page (`/library`). Everyone in the house shares it.

Picking a title doesn't download it. It still plays from your provider, and uses one of your
streams while you watch.

| Where you watch | What you see | What you need to do |
| --- | --- | --- |
| Jellyfin | Only your library | Pick a title, press **Refresh**, and let Jellyfin scan its folders |
| IPTV Me | Your library on its **Movies** and **Series** pages. Its search also finds and plays everything else your provider has in your language, channels included, except adult titles | Nothing to search and play. Pick a title to list it on those pages, no **Refresh** needed |
| Plex | Live TV only. Plex can't play the `.strm` files that the library uses | Nothing |
| TiviMate and similar apps | Everything your provider has | Nothing. These apps don't use the library |

So if you watch only in IPTV Me, the library is optional: a shared shelf of titles you want to
find quickly. If you use Jellyfin, the library is how titles get there.

You can also add or remove a library title in IPTV Me, on the page of the title. That changes the
same list. A **watchlist** in IPTV Me is something else: it belongs to one profile, and never
changes the library or Jellyfin.

### Show your library in Jellyfin

**Refresh** writes a small `.strm` file for each movie and episode, which holds the address to play.

1. Let Jellyfin read the `library/` folder of IPTV Manager. If Jellyfin runs on another computer,
   share or copy the folder.
2. In Jellyfin, add `library/Movies` as a movie library and `library/TV` as a show library.
3. Pick titles in IPTV Manager and press **Refresh**.
4. Scan the libraries in Jellyfin, or wait for its scheduled scan.

New episodes and removed titles reach Jellyfin at the next **Refresh**. Turn on the nightly
schedule to do that by itself. Each `.strm` file contains the player login of IPTV Manager, so don't
share the files outside your home.

### The Movies and series page

- **Selected list first** — The page opens on your selected Movies or Series list.
- **Search + language filter** — Search is fuzzy (typo-tolerant) and covers the language chosen on the page, which is remembered. English is the default and includes copies tagged with a streaming service, such as `NF`. Adult titles (`XXX`) are never found.
- **Search results visibility** — Results render directly under the search controls and use a highlighted results card for quick scanning.
- **Add / Remove** — Saves picks immediately; no files are written yet.
- **Refresh feedback** — Pressing Refresh shows an in-progress status message and disables the button to prevent duplicate submits.
- **Refresh** — Rebuilds `.strm` files only for the selected list, removes stale `.strm` files for titles no longer selected, and writes a `.refresh` stamp. It doesn't tell Jellyfin to scan. IPTV Me reads the stamp and looks for new episodes too.
- **Nightly schedule** — Optional nightly refresh with configurable time (24-hour clock). The schedule is in a collapsible section on `/library`; when enabled it refreshes movies and series picks for all enabled providers.
- **Per-provider picks** — The selected list is stored separately for each provider ID.

## Channel logos

Replace a channel picture without changing the stream address.

- Name the file with the channel number: `15.jpg`, `15.png`, or `15.webp`. One file per number.
- No file keeps the playlist `tvg-logo`.
- The same file is served as the HDHomeRun `ImageURL` and as the XMLTV `<icon>`.
- Put files in the `logos/` folder, or use the **Logos** page in the web UI to replace or remove one.
- Saving a picture updates the guide icon and, if Jellyfin is configured, replaces the channel picture. Reload the channel list. A guide refresh does not replace a picture already on the channel.
- `logos/` is bind-mounted, so a container rebuild does not wipe the pictures. The folder is not in git.

## Updates

The dashboard shows **Update available** when a new version is published, with what changed. Update when nobody is watching.

If you installed with one command, choose **Update now** on IPTV Me's page, the one with the big buttons. It updates both apps. This command does the same:

```sh
sh ~/iptv/update.sh
```

If you set it up another way, run this in the `iptv-manager` folder:

```sh
./update.sh
```

Your settings stay. If the new version can't be built, the running one stays up. The one-command install also goes back to the old version when the new one doesn't answer. Nothing updates by itself.

To try new versions before everybody else, use a beta version. A beta can have problems. With the one-command install, turn on **Get beta versions** on IPTV Me's settings page, under **System** (**Playback** before IPTV Me 0.59; the switch needs 0.48 or newer). Another setup uses `./update.sh --beta`; set `UPDATE_BETA=on` in `.env` to see beta versions on the dashboard.

The app asks GitHub for the newest version at most every few hours, only when the dashboard is opened. The request says nothing about you. To turn it off, set `UPDATE_CHECK=off` in `.env` and run the update command. See [CHANGELOG.md](CHANGELOG.md) for all versions.

GitHub counts how often each file of a release is downloaded, and shows only totals. [This page](https://dreed47.github.io/iptv-me/) has the numbers. The apps themselves send no statistics.

## File Structure

| File/Dir | Purpose |
|---|---|
| `one-install/` | One command that installs and updates IPTV Manager and IPTV Me together |
| `main.py` | FastAPI app entry point, logging, startup tasks (VPN auto-start, MQTT auto-start, cache warm) |
| `routes.py` | Web UI, M3U fetch/filter, VPN, MQTT settings/status/test endpoints |
| `hdhomerun_routes.py` | HDHomeRun emulation, resilient stream proxy, session management, channel browser |
| `xtream_server_routes.py` | Xtream Codes API proxy for TiviMate, IPTV Smarters, VLC, etc. |
| `health_routes.py` | Stream tester UI and `/api/health` endpoint |
| `vpn_manager.py` | OpenVPN subprocess lifecycle (start, stop, status, IP check) |
| `mqtt_manager.py` | MQTT singleton manager, polling thread, HA auto-discovery publisher |
| `models.py` | SQLite database models |
| `services.py` | Business logic / CRUD |
| `apart.py` | Runs heavy work (provider lists, guides, catalogs) in a process of its own, so live TV never waits for it |
| `epg_manager.py` | EPG fetching, name-matching, and XMLTV generation |
| `logos.py` | Numbered logo overrides for the lineup and the EPG |
| `library_routes.py` | Movies/series picker routes (`/library`) |
| `tvapp_routes.py` | Channel search and playback, and picked movies and series, for the iptv-me TV app, including channels outside the lineup (`/api/tv/channels`, `/api/tv/movies`, `/api/tv/series`). Searches run one at a time, so they never stop live TV |
| `tvapp_channels.py` | Finds channels anywhere in the provider's list, with their logos, for the iptv-me TV app, and finds one again after the provider renumbers it |
| `tvapp_guide.py` | TV listings for the channels added in the iptv-me TV app, kept apart from `/epg.xml` |
| `account_health.py`, `account_routes.py` | Notices when a provider refuses an account or its subscription has ended, so another one plays instead, and says so on the Home page and in IPTV Me (`/api/accounts/problems`) |
| `updates.py`, `update_routes.py` | Check for a newer release on GitHub (`/api/update`) |
| `library_picks.py` | Picker storage, fuzzy search, language filtering, and `.strm` file writer |
| `config.py` | Centralised environment variable parsing and validation |
| `setup_steps.py` | The steps of the first setup: their order, which ones are done, and where Back, Skip and Next go |
| `provider_setup.py`, `setup_routes.py` | First-time setup: checks the provider login, saves the provider, and reports download progress (`/setup`) |
| `channel_picker.py`, `templates/setup_channels.html` | Pick channels: finds well-known US channels and local stations by kind (`/setup/channels`) |
| `streaming/browser_ts.py`, `templates/setup_try.html` | Try a channel: plays an added channel in the browser, with the sound converted for it (`/setup/try`) |
| `templates/setup_tv.html` | Connect your TV: the address and the steps for IPTV Me, Plex, Jellyfin and Emby (`/setup/tv`) |
| `simple_view.py`, `provider_page.py` | Simple view: the switch, its menu, its Home and Provider pages, and What else it can do |
| `templates/simple_home.html`, `templates/provider.html`, `templates/more.html` | Simple view pages |
| `templates/setup_provider.html`, `templates/setup_progress.html` | First-time setup pages |
| `templates/dashboard.html` | Dashboard with stat cards, active streams, quick actions |
| `templates/providers.html` | Provider list page |
| `templates/provider_edit.html` | Provider add/edit form (credentials, filters, Xtream proxy settings, session limit) |
| `templates/base.html` | Shared layout, sidebar nav, dark mode toggle |
| `templates/channels.html` | Filtered channel browser (click to play in browser) |
| `templates/logos.html` | Channel logo review and replace page |
| `templates/library.html` | Movies/series picker page |
| `templates/m3u_browser.html` | Full raw M3U browser UI |
| `templates/player.html` | In-browser mpegts.js stream player |
| `templates/stream_test.html` | Stream connection tester and health check config |
| `m3u_files/` | Downloaded playlists, filtered playlists, and cached EPG |
| `data/` | SQLite database |
| `logos/` | Optional numbered channel pictures (`15.jpg`). Not in git. |
| `library/` | Generated `.strm` files (bind-mounted). Not in git. |
| `docker-compose.no-vpn.yml` | Container definition that runs anywhere (new installs use it) |
| `docker-compose.yml` | The same, with NET_ADMIN and /dev/net/tun for the VPN |
| `restart_container.sh` | Rebuild and restart via docker compose |
| `update.sh` | Git pull + rebuild + restart |
| `release.sh` | Publishes a version on GitHub (project owner only) |
| `VERSION`, `CHANGELOG.md` | This version's number, and what changed in each version |

## Media Server Setup

- 📺 [Plex Live TV & DVR](https://support.plex.tv/articles/225877347-live-tv-dvr/)
- 🪼 [Jellyfin Live TV Setup](https://jellyfin.org/docs/general/server/live-tv/setup-guide)
- 🎬 [Emby Live TV Setup](https://support.emby.media/support/solutions/articles/44001160415-live-tv-setup)

## About this project

This is a personal project for my own house, family and friends. You're welcome to use it. I may merge a small pull request now and then, but I don't take feature requests or promise support. If you want more, please fork it and make it yours.

## License

MIT. See [LICENSE](LICENSE).

---

> **Content disclaimer:** This tool is a playlist manager and stream proxy — it does not provide or host any content. Always use IPTV services that have obtained the appropriate licenses for the content they distribute.
