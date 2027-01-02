# From nothing to a channel on your TV

This guide installs IPTV Manager and IPTV Me together, with one command. You don't need to know anything about servers. Allow about 30 minutes.

IPTV Manager gets the channels, movies and series from your provider. IPTV Me is the app you watch in, on your TV.

## Before you start

You need four things:

- **An IPTV provider.** Find the message with your server address, username and password. These apps contain no channels.
- **A Linux computer that stays on**, such as an old PC. It must be 64-bit, with 4 GB of free space. Windows and Mac can't use this command yet.
- **A Google TV or Android TV**, with Android 9 or later. Fire TV, Apple TV, Roku, Samsung and LG can't run IPTV Me.
- **One home network.** The computer and the TV must both be on it.

**The computer must stay awake.** When it sleeps or is off, the TV has nothing to play. In the computer's power settings, turn off automatic sleep now. The screen can still turn off.

Already have IPTV Manager on this computer? Don't use this command, because it makes a second one. Add IPTV Me [on its own](https://github.com/dreed47/iptv-me#set-up-with-an-ai-agent) instead.

## Part 1: On the computer

1. Open the **Terminal** app.

2. Copy this line, paste it in the terminal, and press Enter. In most terminals, paste is Ctrl+Shift+V.

   ```sh
   curl -fsSL https://raw.githubusercontent.com/dreed47/iptv-manager/master/one-install/install.sh | sh
   ```

   If it says that `curl` isn't found, install `curl` from your computer's software app, and try again.

3. If it asks to install Docker, type `y` and press Enter. Docker is the free program that the apps run in.

4. If it asks for a password, type the one you use to sign in to this computer. Nothing shows while you type. Press Enter.

5. Wait. The first time takes 2 to 10 minutes. It ends with **Ready** and an address, such as `http://192.168.1.50:5005`.

6. Open that address in a web browser. A phone on your home Wi-Fi works too.

## Part 2: In the browser

A bar at the top shows all steps, and a ✓ on the ones you finished. On a phone, tap **Step 1 of 7** to open it. **Next** saves the page and goes on, **Skip** leaves it for later, and **Back** goes one step back. You can choose any step in the bar to change it.

1. **Your provider.** Type the server address, username and password.
2. **Getting your channels.** This usually takes 1 to 5 minutes. You can close the page. The work goes on.
3. **What do you watch?** Tick what you like, and type your city for local channels. You can add any channel later, on the TV.
4. **Try a channel.** If one plays here, your provider works. If one doesn't, try another.
5. **Who watches TV?** Add a name for each person. Tick **Kids** for children.
6. **Show what's popular on Netflix and others?** This adds rows of popular titles to the TV. The page helps you get the free key they need. You can skip it and do it later.
7. **Which teams do you follow?** Their games come first on the TV's **Games** page. You can skip this too, and choose teams later on the TV.
8. **Put IPTV Me on your TV.** Leave this page open. It shows the address you need for part 3.
9. **You're finished.** This page lists every step and what you chose. To see it again, open IPTV Manager and choose **Home** > **Open Setup**. Nothing you have goes away when you do a step again.

## Part 3: On the TV

You use a free app called Downloader to get IPTV Me. Use the TV's remote for all of this.

1. Open the **Google Play Store**. Search for **Downloader**, by AFTVnews, and install it.

2. Open it from its page in the store. If it asks to use your files, choose **Allow**.

3. Downloader looks like a web browser and shows news and ads. Ignore them. In the white box at the top, type the address that ends in `/tv` from the page in your browser. Then choose **Go**.

4. The TV asks about unknown apps. Open the settings it offers, turn on **Downloader**, and press Back.

5. Choose **Install**, and then **Open**. If the question is gone, type the address in Downloader again.

6. IPTV Me looks for your computer by itself. Press OK on the one it finds. If it finds nothing, choose **Type the address**, and type the second address from the page in your browser.

7. Choose a channel. You're done.

To put IPTV Me on another TV, do part 3 there. To see the addresses again, open IPTV Manager and choose **Home** > **Connect a TV**.

## Get new versions

Nothing updates by itself. Both apps tell you when a new version is ready. When nobody is watching:

1. On a phone or a computer at home, open IPTV Me's page, the one with the big buttons.

2. Choose **Update now**. It updates both apps, and takes 2 to 10 minutes. The page tells you when it's done.

It keeps your settings, channels and favorites. If the new version doesn't work on your computer, the old one comes back.

No button? Open **Terminal** on the computer and run this. It also adds the button when your computer supports it:

```sh
curl -fsSL https://raw.githubusercontent.com/dreed47/iptv-manager/master/one-install/install.sh | sh
```

Anyone on your home network can press the button. All it can do is install the newest published version. To remove it, add the line `UPDATE_BUTTON=off` to `~/iptv/.env`, and run `sh ~/iptv/update.sh`.

On the TV, IPTV Me offers its own update on Home.

## If something doesn't work

| What you see | What to do |
| --- | --- |
| The TV worked before, and now nothing plays | Check that the computer is on and awake. The apps start again by themselves after a restart. |
| The TV can't find the server | Check that the TV and the computer are on the same network. A guest Wi-Fi is a different network. If the computer's address changed, choose **Home** > **Connect a TV** in IPTV Manager for the new one. |
| The provider's login fails | Check for typing mistakes, and that your account hasn't expired. |
| All streams are in use | Your provider allows a fixed number of TVs at once, often one. Stop the other one, or wait a few minutes. |
| One channel doesn't play | It's down at your provider. Try another one. |
| The command stopped with an error | Run it again. It continues where it can, and keeps your settings. |

To ask for help, [open an issue](https://github.com/dreed47/iptv-manager/issues). Never include your provider's address, username or password.

## For later

- **Rows of what's popular on Netflix and others:** if you skipped that page, choose **Home** > **Open Setup** > **Streaming**.
- **An antenna, a second provider, Plex or Jellyfin:** choose **What else it can do** in IPTV Manager's menu. It explains each one and who it's for. You don't need any of them to watch TV.
- **A VPN:** the apps are ready for one when your computer supports it. See [VPN](#vpn).
- **More settings:** everything in the [list of settings](env_vars.md) works here too, except the first table's ports and names. Add a line to `~/iptv/.env`, such as `HDHR_FRIENDLY_NAME=Family TV`, and run `sh ~/iptv/update.sh`. Updates keep that file.
- **Movies and series in Jellyfin:** the files for Jellyfin are in `~/iptv/data/iptv-manager/library`.
- **Your data:** settings are in `~/iptv/.env`, and everything else is in `~/iptv/data`. The provider's login is in there, so keep both private.
- **Keep it at home:** these pages have no sign-in. Don't open them to the internet.
- **Remove it:** in Terminal, run `sudo systemctl disable --now iptv-update.path` and `sudo rm /etc/systemd/system/iptv-update.*`, which remove the update button. If they say that it doesn't exist, go on. Then run `cd ~/iptv && sudo docker compose down`. Then delete the `iptv` folder. This also deletes your settings and favorites.

### VPN

Most homes don't need a VPN. It helps when your internet company slows down or blocks your provider. You need an account with a VPN service that gives you an OpenVPN file.

To turn it on, choose **What else it can do** > **VPN** in IPTV Manager's menu. Only the traffic from IPTV Manager goes through the VPN, not the rest of your home.

If the page says this computer isn't ready:

1. In Terminal, run `sudo modprobe tun`.
2. Open `~/iptv/.env` in a text editor, and delete the line that starts with `VPN_DEVICE=`, if there is one.
3. Run `sh ~/iptv/update.sh`.

If the apps run in a Proxmox container, the container needs the device first. See [Proxmox VE / LXC](DEPLOYMENT.md#proxmox-ve--lxc).

To leave the VPN's device out, set `VPN_DEVICE=/dev/null` in `~/iptv/.env`, and run `sh ~/iptv/update.sh`.
