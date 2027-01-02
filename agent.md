# Set up IPTV Manager with an AI agent

**For people:** open an AI agent that can run commands on your computer (for example Claude Code
or Codex), and paste this:

```text
Read https://raw.githubusercontent.com/dreed47/iptv-manager/master/agent.md
and set up IPTV Manager for me. Ask me what you need to know first.
```

Have ready: the server address, username and password from your IPTV provider. This project
contains no channels or logins.

Everything below is for the agent.

---

## Your job

Get the user from nothing to live channels with a TV guide in the players they use. Do the work
yourself. Assume the user is not technical: short messages, plain words, one question list, no
commands for them to type. Check each step before the next one, and say plainly when something
fails.

## How the parts fit together

```text
IPTV provider ──> IPTV Manager ──┬──> Plex, Jellyfin, Emby   (as an HDHomeRun tuner + guide)
                  (this repo)    ├──> TiviMate and similar   (as an Xtream Codes server)
                                 └──> IPTV Me server ──> IPTV Me app on an Android TV
```

- IPTV Manager comes first. It works alone; everything else needs it.
- [IPTV Me](https://github.com/dreed47/iptv-me) is optional: an Android TV app plus a small
  settings server. It needs IPTV Manager running with `STREAM_ENGINE=engine`. Set it up after
  this guide, with [its own agent.md](https://github.com/dreed47/iptv-me/blob/master/agent.md).
- There is one channel lineup, the house list. Plex, Jellyfin, Emby and IPTV Me all show it, so a
  change to it changes all of them. TiviMate and similar apps use a separate filter.
- In IPTV Me, an adult can also search the provider's other channels and keep some for their own
  profile. That never changes the lineup. If they watch only in IPTV Me, the lineup can stay empty.
- The provider allows a fixed number of streams at once, often one. Everyone in the house shares
  it, whichever player they use.

## Rules

1. **Never see or show the provider login.** The user types it into the web page (step 3). Don't
   ask for it in chat. These contain it, so don't print them: `/download_m3u`, files in
   `m3u_files/`, `data/` and `library/`, the `url` field of `/m3u_browser_data`, and the provider
   edit page. Error messages and logs mask it, but still read those through `hide_login` (step 2)
   as a second safeguard.
2. **Home network only.** The web page has no sign-in. Don't forward ports to it or put it on a
   public address. For access away from home, suggest a private VPN.
3. **Look before you change.** If IPTV Manager is already installed, keep its `.env`, providers
   and lineup. Saving a lineup replaces all of it, so read the old one and save a copy first.
4. **Don't delete** providers, volumes or folders unless the user asks for that exact thing.
5. **Don't use up the stream limit.** Before any test that plays video, check
   `/api/active_streams`. If something is playing, wait or ask. Stop your test after a few seconds.
6. Leave adult channels out unless the user asks for them.
7. Use this only with content the user has the right to watch.

## Step 1: Ask once

Look at the machine first (OS, Docker, LAN address, time zone, free ports), then ask only what you
can't find out. Send one numbered list, with your suggested answers:

1. Which computer runs this? It must stay on. Default: this one, if it's always on.
2. How many streams at once does your provider allow? Default: 1.
3. What do you watch on: Plex, Jellyfin, Emby, an IPTV app, an Android TV with IPTV Me?
   On which computer does Plex, Jellyfin or Emby run?
4. Which country and language? Which city, for local channels?
5. What do you like: news, sports, shows, movies, kids, learning, home and food, music?
   Default: all of them. They can change this on the page in step 4.
6. For Jellyfin only: do you want movies and series there too? Default: later. IPTV Me has them
   without any setup.

## Step 2: Install

**Linux, and the user watches only in IPTV Me:** use the one command. It installs both apps in
`~/iptv`, and Docker if it's missing. Don't use it if either app already runs in this home.

```sh
curl -fsSL https://raw.githubusercontent.com/dreed47/iptv-manager/master/one-install/install.sh | sh
```

It asks questions in the terminal, and Docker's installer may need the user's password. If you can't
show the user a terminal, get a yes for Docker, install it yourself first, and then put
`IPTV_YES=1` before `sh`. That answers yes to every question. The settings are in `~/iptv/.env`, and
`sh ~/iptv/update.sh` applies a change. The installer also adds the systemd units
`iptv-update.path` and `iptv-update.service`, which run that script when somebody chooses **Update now** on
IPTV Me's page. They need the user's password once; `UPDATE_BUTTON=off` in `.env` leaves them out. It ends with the address, which is `$BASE`. Send the user
there: the pages do the provider, the channels, the profiles and the TV. Then have the user play one
channel on the TV. The guide for people is [docs/easy-install.md](docs/easy-install.md).

**Everything else:** continue here.

Needs Git, Docker and Docker Compose. Ask before you install any of them.

```sh
git clone https://github.com/dreed47/iptv-manager.git
cd iptv-manager
cp sample.env .env
```

Set these in `.env`:

| Setting | Value |
|---|---|
| `APP_PORT` | `5005`, or another free port |
| `COMPOSE_FILE` | Leave `docker-compose.no-vpn.yml`. Use `docker-compose.yml` only if the user wants the built-in VPN. |
| `HDHR_ADVERTISE_HOST` | This computer's LAN address, such as `192.168.1.50`. If you leave it empty, the app uses the address you first open its web page with. Use `127.0.0.1` only if Plex is on the same computer and nothing else connects. |
| `HDHR_TUNER_COUNT` | Leave it out: IPTV Manager adds up the streams the accounts allow |
| `MEMORY_LIMIT` | `2g`. Building the US guide needs more than 1 GB for a moment. |
| `STREAM_ENGINE` | Leave `engine`. IPTV Me needs it, and two people on the same channel then use one provider stream. |
| `TZ` | The user's time zone, such as `America/New_York` |
| `EPG_XML_SOURCES` | Leave unset in the US. For other countries, find the file at [epg.pw](https://epg.pw/), such as `https://epg.pw/xmltv/epg_GB.xml`. |

Then start it:

```sh
docker compose up -d --build
```

**Check:** `http://LAN-ADDRESS:PORT/lineup.json` answers. It's `[]` for now.

The rest of this guide uses these. If each command runs in a new shell, put them in a file outside
the repo and load it each time:

```sh
BASE=http://LAN-ADDRESS:PORT

# Hides every web address and path, because they can contain the login.
hide_login() {
  python3 -c 'import re,sys
print(re.sub(r"(https?:/)?/[^\s\"<>]*[/?][^\s\"<>]*", "[hidden]", sys.stdin.read()))'
}

# Sends a form and shows the answer: "success=" worked, "error=" says what went wrong.
post() {
  curl -s -o /dev/null -w '%{redirect_url}' --max-time 900 "$@" |
    python3 -c 'import sys,urllib.parse as u
print(u.unquote_plus(sys.stdin.read().partition("?")[2]))' | hide_login
}
```

If the container can't start because of `/dev/net/tun`, see the OpenVPN section of
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#openvpn). Suggest a fixed LAN address for this computer
(a DHCP reservation in the router), because players remember it.

## Step 3: Add the provider

1. Give the user the link `$BASE/`. A new install opens the setup page there. Ask them to type the
   server address, username and password, click **Test connection**, then **Continue**. The page
   says what is wrong if the test fails. Never ask for the login in the chat.
2. The app then gets the channels, turns on the daily update and uses this provider for the lineup.
   Wait for it; don't start another download, because providers block repeated ones. Check about
   once a minute until `state` is `done`:

   ```sh
   curl -s "$BASE/setup/status"
   ```

   If `state` is `failed`, tell the user what `problem` says. The page has **Try again** and
   **Change the login**.
3. Get the provider's number from the list on `$BASE/providers`: links look like `/providers/1`. Take only
   the number from the page. The examples below use 1.

The page then goes on by itself to picking channels, which is step 4.

A new install shows Simple view: a short menu with **Home**, **Channels**, **Movies and series**,
**Provider**, and **What else it can do**, which explains the extra features. **Show everything** on **Home** brings back every page and setting. Pages named later in
this guide open by address in both views. When you tell the user where to click, use Simple view's
names, and don't send them to the full view for something that is in the short menu.

If the install already has a provider, `$BASE/` opens the Home page instead. Use that provider, or
add another one at `$BASE/providers/new`.

**Check:** the search in step 4 finds channels. It answers 404 before a fetch, and 503 while the
index is being built: wait and try again.

## Step 4: Build the channel lineup

### In the United States: use the page

1. Send the user to `$BASE/setup/channels`. They tick kinds, type their city, click **Find channels**,
   untick what they don't want, and save. It only adds: channels that are already there stay.
2. Ask if a channel they care about is missing, such as a regional sports channel or a small local
   station. Add those yourself: see [Choose and save](#choose-and-save).
3. If they watch only in IPTV Me, they can skip all of this and add channels on the TV.

**Check:** `$BASE/lineup.json` lists the channels.

If the user wants you to pick for them, or lives in another country, do it yourself as follows.

### Find channels yourself

The names differ by provider, so search for each one; never guess a name.
Search with this. It leaves out the addresses, which contain the login:

```sh
find_channel() {
  curl -sG "$BASE/m3u_browser_data/1" --data-urlencode "search=$1" -d per_page=100 |
    python3 -c 'import json,sys
for c in json.load(sys.stdin)["channels"]: print(c["name"], "|", c.get("group") or "")'
}
find_channel "CNN"
```

### Starter list

For the US. For another country, make a list of the same kinds from its main channels. Drop what
the user doesn't care about, and add what they asked for.

| Numbers | Kind | Channels |
|---|---|---|
| 2–99 | Local | The user's own ABC, CBS, NBC, Fox, PBS and CW stations, on their usual numbers |
| 100–119 | News | CNN, Fox News, MS NOW (was MSNBC), CNBC, Fox Business, BBC News, NewsNation, C-SPAN, The Weather Channel |
| 120–149 | Sports | ESPN, ESPN2, ESPNU, SEC Network, Big Ten Network, ACC Network, FS1, FS2, NFL Network, NFL RedZone, MLB Network, NBA TV, NHL Network, Golf Channel, CBS Sports Network, the user's regional sports channel |
| 150–179 | Entertainment | TNT, TBS, USA Network, FX, FXX, AMC, A&E, Bravo, Syfy, Comedy Central, Paramount Network, Lifetime, Hallmark Channel, TV Land, E!, Freeform, ION, WE tv, BET, OWN |
| 180–199 | Movies | TCM, FXM, HBO, Showtime, Starz, Cinemax, MGM+ |
| 200–219 | Learning | Discovery, History, National Geographic, Nat Geo Wild, Animal Planet, Science Channel, Smithsonian Channel, Investigation Discovery, TLC, Travel Channel |
| 220–229 | Home and food | HGTV, Food Network, Cooking Channel, Magnolia Network |
| 230–244 | Kids | Disney Channel, Disney Junior, Disney XD, Nickelodeon, Nick Jr., Nicktoons, Cartoon Network, Boomerang, PBS Kids |
| 245–254 | Music | MTV, VH1, CMT |

### Choose and save

1. Search for every channel on your list.
2. When there are several copies, take the one for the user's country, in HD. Skip copies marked
   4K, RAW, 50 FPS or backup unless it's the only one. Skip East or West copies for the wrong
   time zone.
3. Write one line for each: `number|exact name from the search`, with its prefix. For example,
   `100|US: CNN HD`. A name without its prefix can match another country's copy.
   - Use each number once. A repeated number loses its second channel.
   - A comma ends an entry. If a name contains one, choose another copy.
   - Keep it to about 40 to 80 channels. More is slower to browse and to match with a guide.
4. Show the user the list by kind, and what you couldn't find. Ask for changes, then for a yes.
5. If `$BASE/lineup.json` is not empty, or the box on `$BASE/hdhomerun` has lines, save a copy of
   those lines, and put them in your file too. Ask before you drop any.
6. Save it:

   ```sh
   post -d save_filters=1 --data-urlencode "new_includes@lineup.txt" "$BASE/hdhomerun"
   ```

**Check:** the reply says how many matched, such as `62 of 18240 channels matched`. The first number
must equal the lines in your file; the second is everything the provider has. If it's lower, compare
`/lineup.json` with your file, fix the missing names, and save again.

## Step 5: Check the guide

Saving starts a guide build. Wait until `epg.inflight` in `$BASE/api/jobs` is `false`. A first
build can take some minutes. Then list the channels without a guide. If this fails because
`/epg.xml` answers 500, there is no guide yet: see the table at the end.

```sh
curl -s "$BASE/epg.xml" | python3 -c '
import sys, collections, xml.etree.ElementTree as E
root = E.fromstring(sys.stdin.buffer.read())
real = collections.Counter(p.get("channel") for p in root.iter("programme")
                           if "No Guide Data" not in (p.findtext("title") or ""))
for c in root.iter("channel"):
    if not real[c.get("id")]: print("no guide:", c.findtext("display-name"))'
```

Some channels have no listings anywhere; they still play. For an important one, the user can
choose its guide by hand at `$BASE/epg/channel-map`. If all shows are off by whole hours, set
**EPG time offset** on `$BASE/hdhomerun`.

## Step 6: Test one channel

Let the user do it: `$BASE/setup/try` plays a channel in the browser and says what is wrong if it
doesn't play. Ask them to leave the page afterward, because it uses one of the provider's streams.

To test without them, check that `streams` in `$BASE/api/active_streams` is empty. Then play one
channel from `/lineup.json` for a few seconds:

```sh
curl -s -o /dev/null -w '%{http_code} %{size_download} bytes\n' --max-time 15 "CHANNEL-URL"
```

More than a megabyte is good; a timeout at 15 seconds is normal. Wait until the stream is gone
from `/api/active_streams` before you go on.

## Step 7: Connect the players

Only the ones the user has. Use the LAN address, not `localhost`. `$BASE/setup/tv` shows the user the
same addresses, with **Copy** buttons.

- **Plex:** Settings, **Live TV & DVR**, add a device by address: `$BASE`. For the guide, choose
  an XMLTV guide and enter `$BASE/epg.xml`. Needs Plex Pass.
- **Jellyfin:** Dashboard, **Live TV**. Add a tuner of type **HDHomeRun** with `$BASE`. Add a guide
  provider of type **XMLTV** with `$BASE/epg.xml`. Then run **Refresh Guide**.
- **Emby:** the same as Jellyfin, under **Live TV**. Needs Emby Premiere.
- **TiviMate and similar:** choose Xtream Codes. The server is `$BASE/PROVIDER-SLUG`, with the
  player username and password from the provider's page (not the provider login). These apps use
  the filter on the provider's page, not your lineup: see [docs/epg.md](docs/epg.md).
- **IPTV Me:** go to [its agent.md](https://github.com/dreed47/iptv-me/blob/master/agent.md) and
  give it `$BASE`.

**Check:** ask the user to play one channel on each player, one at a time.

## Step 8: Movies and series (optional)

Explain the library first, because it's easy to misread. The provider may have thousands of
titles. The library is the short list that the user picks from them, shared by the whole house.
Picking a title doesn't download it. What it's for depends on the player:

- **Jellyfin** shows only the library, after **Refresh** and a Jellyfin scan.
- **IPTV Me** searches and plays everything the provider has, without picks. The library fills its
  **Movies** and **Series** pages. It doesn't need **Refresh**.
- **Plex** gets live TV only. It can't play the library's `.strm` files, so don't promise movies there.
- **TiviMate and similar** show everything the provider has, and don't use the library.

Titles are picked one by one on `$BASE/library`, which works well on a phone. Show the user the
page and pick one title together.

For Jellyfin, press **Refresh**, which writes the files into the `library/` folder. Let Jellyfin
read that folder, add `library/Movies` and `library/TV` as libraries, and scan them: see
[README.md](README.md#show-your-library-in-jellyfin). Offer to turn on the nightly refresh on that
page.

## Finish

Tell the user, in a few lines:

- the web page address, and that it's only for home
- how many channels they have, which are missing, and which have no guide
- how many people can watch at once
- how to add channels: **Channels**, then **Pick channels**. To remove or renumber them: `$BASE/hdhomerun`, or ask an agent
- how to update: the Home page says when a new version is ready. Run `./update.sh` in the folder when nobody is watching. It restarts the app. After the one-command install, **Update now** on IPTV Me's page updates both apps

If they want IPTV Me, continue with its `agent.md`.

## When something is wrong

| What you see | What to do |
|---|---|
| Fetch fails or finds nothing | Ask the user to check the login on the provider's page. Check that the account hasn't expired. Wait before you try again. |
| "no channels matched" | Names are not exact. Search again and copy them, with prefixes. |
| `/epg.xml` answers 500 | The guide isn't built. If `docker compose ps -a` or `docker inspect` shows the container ran out of memory (`OOMKilled`, exit 137), set `MEMORY_LIMIT=2g` or more and run `docker compose up -d`. Then save the lineup again. |
| Live channels start slowly in Plex or Jellyfin | The reserve is on. On `/hdhomerun`, set **Hold back a reserve** to 5 seconds or Off. |
| Live TV stops often in Plex or Jellyfin | On `/hdhomerun`, set **Hold back a reserve** to 10 seconds. It needs `STREAM_ENGINE=engine`. |
| Channel doesn't play, status 429 | The stream limit is reached. Look at `/api/active_streams`. |
| Status 501 from IPTV Me's channels | `STREAM_ENGINE=engine` is missing in `.env`. Add it and run `docker compose up -d`. |
| Player can't find the tuner | Add it by address. Check the base URL in **Tools > System information** and the firewall. |
| Player shows old channels | Refresh the channel list and guide in that player. |
| Anything else | Read the last entries of `$BASE/api/logs`, always through `hide_login`. |

More: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md), [docs/env_vars.md](docs/env_vars.md),
[docs/epg.md](docs/epg.md).
