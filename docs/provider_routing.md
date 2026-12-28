## Provider URL routing (Xtream proxy)

### Credential-based routing (primary)

Each provider has unique `proxy_username` / `proxy_password` set on its edit page. IPTV apps connect to the root server URL — **no slug in the path**:

- `player_api.php?username=<proxy_user>&password=<proxy_pass>&action=…`
- `get.php?username=<proxy_user>&password=<proxy_pass>&…`
- `series/<proxy_user>/<proxy_pass>/<stream_id>.ext`
- `movie/<proxy_user>/<proxy_pass>/<stream_id>.ext`
- `live/<proxy_user>/<proxy_pass>/<stream_id>.ext`

The server looks up the correct `Item` row by matching `(proxy_username, proxy_password)` against all providers. If credentials are shared across providers, list actions (`get_series`, `get_vod_streams`, etc.) route to the first match; stream and info actions (`get_series_info`, stream URLs) additionally use the **stream ID namespace** to identify the correct provider unambiguously.

### Stream ID namespacing

Stream IDs encode the provider `item_id` so routes always resolve the correct provider even with shared credentials:

| Type | Formula | Example (item_id=2) |
|------|---------|---------------------|
| Live / VOD / Series | `item_id × 100_000_000 + offset + upstream_id` | `220_039_401` |
| Episode | `item_id × 1_000_000_000 + upstream_ep_id` | `2_001_662_558` |

Extraction: `item_id = stream_id // 1_000_000_000` (episodes) or `stream_id // 100_000_000` (others).

### Automatic account choice

If you have two accounts at the same provider, add both and enable both. Each stream then plays on the first account with a free connection, so two screens can play different things at the same time. There is nothing to choose while watching.

- **Which accounts share:** enabled accounts with the same movies, series and channels. IPTV Manager compares a sample of their lists and checks again when a list changes. Accounts with different lists, and disabled accounts, are never used in place of another.
- **Which account goes first:** for live channels, the one under **HDHomeRun > Channel source > Account to try first**. For a movie or series, the account that the title was picked from.
- **Same channel twice:** viewers of one channel on the same account share one connection.
- **All accounts in use:** a new stream is refused. It never stops what another screen is watching.
- **Plex and Jellyfin:** their addresses don't change. Movies, series and live channels they play count toward the same connections.

This needs the default stream engine (`STREAM_ENGINE=engine`) for live channels. The code is in `provider_pool.py`.
