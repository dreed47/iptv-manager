# Changelog

The newest version comes first. The notes of each version appear on the dashboard, so they are written for the people who run it.

## 0.14

- Fixed: a show could seem to rewind. When a channel is down, some providers send a short recorded clip in its place, again and again. The server now skips that clip and moves to a backup feed.

## 0.13

- Live TV in Plex and Jellyfin now stops less. The server holds back 10 seconds of the channel, so when your provider's stream stops for a moment, the picture keeps playing. Channels start a few seconds later than before.
- Do you want channels to start faster? Open the HDHomeRun page and set the reserve to 5 seconds or Off. Movies, series and the IPTV Me app don't change.
- Fixed: "Try a channel" on the setup page always failed.
- The reserve is tested in Jellyfin. It isn't tested in Plex yet. If Plex has trouble starting a channel, set the reserve to Off.

## 0.12

- Do you have two subscriptions from the same provider? The second TV could say that the stream is in use while one subscription was free. The server mistook the two for different providers when event channels got new names. It now goes by the channel numbers, so both subscriptions stay available.

## 0.11

- Do you have two subscriptions from the same provider? When one of them runs out, or the provider refuses its login, channels, movies and series now play on the other one. Before, they could fail.
- The Home page tells you which subscription has the problem and what to do about it. The notice goes away by itself when the subscription works again.
- A provider that is only down or busy for a while doesn't count as a refused subscription.

## 0.10

- Plex and Jellyfin are now told how many channels your accounts can play at once. With one account, they no longer try a second channel that can't start. Did you set HDHR_TUNER_COUNT yourself? Your number still counts.
- Gets ready for the next IPTV Me, which can start a channel on a backup feed when its own feed keeps stopping.

## 0.9

- Many searches at once in IPTV Me no longer stop live TV or make IPTV Manager hang. Searches now wait their turn.
- Playing on many screens for a long time no longer keeps IPTV Manager from answering.

## 0.8

- Do you use IPTV Me? Its settings page has a new switch, Get beta versions. With the one-command install, Update now then gets beta versions of both apps.
- An update never puts back a version older than the one you have.

## 0.7

- Small changes behind the scenes. Nothing looks or works differently.

## 0.6

- Live TV no longer freezes for a moment while IPTV Manager reads your provider's list or builds the guide.
- Leaving a channel that has stopped sending no longer holds up the other TVs. The next channel starts sooner.

## 0.5

- Installed with the one command? IPTV Me's main page can now update both apps. To get the button, run the install command one more time. It can ask for that computer's password.
- If a new version can't be built or doesn't answer, the old one comes back by itself.
- Don't want the button? Set UPDATE_BUTTON=off in the .env file, and run the update command.

## 0.4

- The one-command install now shows that it is working, with a clock and a progress bar. Updates show it too, starting with the one after this.
- New installs and updates now use the exact versions of Python and its packages that were tested.

## 0.3

- Easier start: one command installs IPTV Manager and IPTV Me together on a Linux computer, and one command updates both. If you already run them separately, nothing changes for you.
- Step-by-step setup: test your provider, pick channels by kind and city, try one in the browser, and connect your TV.
- Simple view: a short menu for one provider. New installs start with it. Yours stays as it is until you switch.
- Two accounts with the same provider: each stream uses the first free one.
- New provider password, username or server address: change it, and live TV keeps working. The saved channel lists follow by themselves.
- Provider sends an empty list: your channels, movies and series stay.
- Search forgives misspellings and small words.
- What else it can do: one page explains the extra features.
- For the IPTV Me TV app: it can find any channel your provider has, with listings and logos.

## 0.2

- The dashboard tells you when a new version is ready and shows what changed.
- Update with one command: `./update.sh`. If the new version can't be built, the running one stays up.
- Movies and series: search in your language, posters, undo, and a nightly refresh.
- Channel logos: replace a channel picture from the Logos page.
- All pages work on a phone.
- Works with the IPTV Me TV app.

## 0.1

- First release.
